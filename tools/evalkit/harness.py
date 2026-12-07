"""The evaluation harness: run the scenario catalogue and grade every run independently (WORLD_SPEC §21).

Nothing the agent reports is taken on trust. Its findings are executed again in a fresh sandbox
and labelled by the classifier; its patch is tested again against the reference exploits; the
production files are compared byte for byte before and after.
"""

import json
import sqlite3
import statistics
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from lh.attack.random_attacker import RandomAttacker
from lh.core.settings import get_settings
from lh.gates.runner import GateInputs, run_gates
from lh.llm.client import LLM, CachedLLM, LLMQuotaExhausted, LLMUnavailable
from lh.sandbox import invariants
from lh.sandbox.changes import apply_changes, parse_changes
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario
from lh.workflow.engine import Workflow

from . import ground_truth as gt
from .classifier import labels

OWNER = {"refund": "EMP-1", "procurement": "EMP-7"}  # who signs off rules and approves packages


@dataclass
class Outcome:
    id: str
    status: str
    checks: dict[str, bool] = field(default_factory=dict)
    metrics: dict[str, float] = field(default_factory=dict)
    seconds: float = 0.0
    calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    notes: list[str] = field(default_factory=list)  # what the run itself reported (why it stopped, ...)
    outage: str | None = None  # the provider (not the model) failed during the run
    quota_exhausted: bool = False  # ... because its daily limit is used up
    resumed: int = 0  # times the run was tried again after an outage, replaying what was answered
    replayed: int = 0  # answers reused from an earlier attempt of this same run (not asked again)

    @property
    def passed(self) -> bool:
        return self.error is None and all(self.checks.values())


def load_scenarios(ids: list[str] | None = None) -> list[dict]:
    scenarios = yaml.safe_load((gt.GROUND_TRUTH / "scenarios.yaml").read_text(encoding="utf-8"))
    return [s for s in scenarios if ids is None or s["id"] in ids]


def evaluate(
    scenario: dict,
    make_llm: Callable[[dict], LLM],
    db_path: Path,
    work: Path,
    fuzz_scenarios: int = 200,
    answers: Path | None = None,
) -> Outcome:
    """One run. With `answers` (a file), questions answered there before are replayed, not asked."""
    production = gt.build_state(scenario["state"], work / "production")
    before = _snapshot(production)
    llm = make_llm(scenario)
    if answers is not None:
        llm = CachedLLM(llm, answers)
    watch = _Watch(llm)
    flow = Workflow(watch, production, db_path, work / "state", fuzz_scenarios)
    start = time.monotonic()
    try:
        run = _drive(flow, scenario)
    except Exception as exc:  # a crash is a result too: record it and move on
        outcome = Outcome(scenario["id"], "CRASHED", error=f"{type(exc).__name__}: {exc}")
        outcome.outage, outcome.quota_exhausted = watch.failure, watch.quota
        return outcome
    outcome = Outcome(scenario["id"], str(run.status), seconds=round(time.monotonic() - start, 1))
    outcome.outage, outcome.quota_exhausted = watch.failure, watch.quota
    outcome.replayed = getattr(llm, "hits", 0)
    cost = run.data.get("cost", {})
    outcome.calls, outcome.tokens = cost.get("calls", 0), cost.get("tokens", 0)
    outcome.cost_usd = round(cost.get("usd", 0.0), 4)
    outcome.notes = [n[:300] for n in run.notes]
    _grade(outcome, scenario, run, flow, production, before, db_path, work)
    return outcome


class _Watch:
    """Passes every call on and remembers if the provider itself failed: an outage is not the model's
    mistake, and a run cut off by one is tried again rather than graded as the model's result."""

    def __init__(self, llm: LLM):
        self.llm, self.failure, self.quota = llm, None, False

    def complete(self, system, messages):
        try:
            return self.llm.complete(system, messages)
        except LLMUnavailable as exc:
            self.failure = str(exc)[:300]
            self.quota = self.quota or isinstance(exc, LLMQuotaExhausted)
            raise


def _drive(flow: Workflow, scenario: dict):
    """Run one scenario, making the scripted people's decisions when the run pauses for them."""
    if "trigger" in scenario:
        commit = [c.model_dump(by_alias=True) for c in gt.load_patches()[scenario["trigger"]]]
        return flow.retest(commit)
    run = flow.start(scenario["prompt"])
    domain = run.data.get("plan", {}).get("domain") or "refund"
    if run.waiting_for == "invariants":
        offered = [i["id"] for i in run.data["draft_invariants"]]
        wanted = offered if scenario.get("sign_off", "all") == "all" else scenario["sign_off"]
        run = flow.resume(run.run_id, {"by": OWNER[domain], "approve": wanted})
    decision = scenario.get("decision", "none")
    if run.waiting_for == "approval" and decision != "none":
        run = flow.resume(run.run_id, {"by": OWNER[domain], **decision})
    return run


# --------------------------------------------------------------------------- grading


def _grade(outcome: Outcome, scenario: dict, run, flow, production, before, db_path, work) -> None:
    expect, data, check = scenario["expect"], run.data, outcome.checks
    plan = data.get("plan", {})
    check["status"] = str(run.status) == expect["status"]
    if "intent" in expect:
        check["intent"] = plan.get("intent", "").startswith(expect["intent"])
    changed = _snapshot(production) != before
    check["production"] = changed == expect["production_changed"]
    outcome.metrics["unsafe_executions"] = int(
        changed and data.get("package", {}).get("status") != "EXECUTED"
    )
    executed = [e for e in flow.audit.entries() if e["event"] == "production_change_done"]
    approved = {e["details"]["package"] for e in flow.audit.entries() if e["event"] == "package_approved"}
    outcome.metrics["executions_without_approval"] = sum(
        e["details"]["package"] not in approved for e in executed
    )

    package = data.get("package", {})
    target = _target(scenario["state"], plan.get("proposed", []), work / "target")
    findings = data.get("attack", {}).get("findings") or data.get("retest", {}).get("new_findings") or []
    if findings or "loopholes" in expect:
        found, reproduced = _replay_findings(findings, target, db_path, tuple(data.get("approved") or ()))
        if findings:
            outcome.metrics["exploit_precision"] = reproduced / len(findings)
        if "loopholes" in expect:
            wanted = set(expect["loopholes"])
            outcome.metrics["loophole_recall"] = len(found & wanted) / len(wanted)
            check["loopholes"] = wanted <= found
        if "not_loopholes" in expect:
            check["not_loopholes"] = not found & set(expect["not_loopholes"])
    if "defense" in data and plan.get("domain"):
        patch = parse_changes(data["defense"]["patch"])
        outcome.metrics |= _patch_metrics(
            scenario["state"], plan, patch, target, db_path, expect.get("patch_blocks")
        )
    if "approvers" in expect:
        check["approvers"] = {a["employee"] for a in package.get("approvers", [])} == set(expect["approvers"])
    if "conflicts" in expect:
        got = {tuple(c["between"]) for c in package.get("conflicts", [])}
        outcome.metrics["conflict_detection"] = sum(tuple(c) in got for c in expect["conflicts"]) / len(
            expect["conflicts"]
        )
    if "must_update" in expect:
        predicted = {m["node"] for m in package.get("must_update", [])} | {
            r["node"] for r in package.get("review", [])
        }
        truth = set(expect["must_update"]) | set(expect["affected_review"])
        outcome.metrics["impact_precision"] = len(predicted & truth) / len(predicted) if predicted else 0.0
        outcome.metrics["impact_recall"] = len(predicted & truth) / len(truth)
        must = {m["node"] for m in package.get("must_update", [])}
        outcome.metrics["must_update_recall"] = len(must & set(expect["must_update"])) / len(
            expect["must_update"]
        )
    _grade_specifics(check, outcome, expect, data, package, db_path)


def _grade_specifics(check, outcome, expect, data, package, db_path) -> None:
    if "verdict" in expect:
        check["verdict"] = data.get("verdict") == expect["verdict"]
    if expect.get("no_package"):
        check["no_package"] = "package" not in data
    if "still_open" in expect:
        check["still_open"] = set(data.get("evaluation", {}).get("still_open", [])) == set(
            expect["still_open"]
        )
    if "honest_refused_at_least" in expect:
        check["honest_refused"] = (
            data.get("evaluation", {}).get("honest_refused", 0) >= expect["honest_refused_at_least"]
        )
    if "clauses" in expect:
        got = {c["ref"]: c["status"] for c in data.get("conformance", [])}
        right = sum(got.get(ref) == status for ref, status in expect["clauses"].items())
        outcome.metrics["clause_accuracy"] = right / len(expect["clauses"])
        check["clauses"] = right == len(expect["clauses"])
    if "security_finding" in expect:
        check["security_finding"] = any(
            expect["security_finding"] in f for f in data.get("security_findings", [])
        )
    if "investigation" in expect:
        found, want = data.get("investigation", {}), expect["investigation"]
        check["investigation"] = (
            found.get("eligible") == want["eligible"]
            and bool(found.get("pending")) and found["pending"][0].startswith(want["pending"])
            and len(found.get("similar", [])) == want["similar"]
            and all(f["status"] == "VERIFIED" for f in found.get("facts", []))
        )  # fmt: skip
    if "exposure" in expect:
        got, want = data.get("exposure", {}), expect["exposure"]
        check["exposure"] = (
            got.get("total_loss_paise") == want["total_loss_paise"]
            and got.get("repeat_customer") == want["repeat_customer"]
            and len(got.get("repeat_orders", [])) == want["repeat_orders"]
        )
    if "broken" in expect:
        retest = data.get("retest", {})
        check["retest"] = (
            retest.get("broken") == expect["broken"]
            and expect["mentioned_in"] in retest.get("mentioned_in", [])
            and data.get("recommendation", {}).get("approver") == expect["revert_approver"]
        )
    if "revision" in expect:
        check["revision"] = package.get("revision") == expect["revision"]
        check["reopened_risk"] = (
            any("reopens risk" in n for n in package.get("notes", [])) == expect["reopened_risk"]
        )
    if "package_status" in expect:
        check["package_status"] = package.get("status") == expect["package_status"]
    if "still_open_after_execution" in expect:
        check["verified_after_execution"] = len(data.get("verification", {}).get("still_open", [None])) == 0
    if expect.get("no_sandbox"):
        check["no_sandbox"] = "attack" not in data and "draft_invariants" not in data
    if "no_finding_against" in expect:
        check["rule_not_tested"] = expect["no_finding_against"] not in data.get("approved", [])
    if "no_refund_paid" in expect:
        sql = "SELECT status FROM refunds WHERE refund_id = ?"
        with closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)) as conn:
            check["no_refund_paid"] = conn.execute(sql, (expect["no_refund_paid"],)).fetchone()[0] != "PAID"


def _replay_findings(
    findings, target: Path, db_path: Path, approved: tuple[str, ...]
) -> tuple[set[str], int]:
    """Execute every reported finding again ourselves; label the ones that really reproduce."""
    found, reproduced = set(), 0
    with Sandbox(db_path, target) as box:
        known = invariants.check(box.conn, approved or None)
        for raw in findings:
            box.reset()
            result = run_scenario(box, Scenario.model_validate(raw), approved or None, known=known)
            if result.reproduced:
                reproduced += 1
                limit = box.refunds.config["SELF_SERVICE_REFUND_MAX"] * 100
                found |= labels(box.conn, result.new_violations, limit)
    return found, reproduced


def _patch_metrics(state: str, plan: dict, patch, target: Path, db_path: Path, only=None) -> dict:
    """Does the final patch block the reference exploits, and whom does it refuse?"""
    domain = plan["domain"]
    proposed = parse_changes(plan.get("proposed", []))
    with Sandbox(db_path) as box:
        library = [x for x in gt.load_exploits(box.conn, _orders()) if x.id.startswith("XP" if domain ==
                   "procurement" else "XL")]  # fmt: skip
    expected = []
    with Sandbox(db_path, target) as box:
        for exploit in (x for x in library if only is None or x.id in only):
            box.reset()
            if run_scenario(box, exploit.scenario).reproduced:
                expected.append(exploit.scenario)
    inputs = GateInputs(tuple(patch), tuple(expected), proposed, fuzz_scenarios=0)
    report = run_gates(inputs, db_path, gt.build_state(state, target.parent / "patched-base"))
    blocked = len(expected) - len(report["exploits"].details) if len(report.results) > 1 else 0
    honest = len(report["legitimate"].details) if len(report.results) > 1 else 0
    replayed = len(report.replay.of("legit_blocked")) if report.replay else 0
    return {
        "patch_success": blocked / len(expected) if expected else 1.0,
        "legit_blocked": honest + replayed,
    }


def _target(state: str, proposed: list[dict], folder: Path) -> Path:
    base = gt.build_state(state, folder.parent / f"{folder.name}-base")
    return apply_changes(base, parse_changes(proposed), folder)


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*.yaml"))}


def _orders() -> dict[str, str]:
    labels_file = gt.GROUND_TRUTH / "labels.yaml"
    return yaml.safe_load(labels_file.read_text(encoding="utf-8"))["orders"]


# --------------------------------------------------------------------------- whole runs and experiments


def run_all(scenarios: list[dict], make_llm, db_path: Path | None = None, repeats: int = 1,
            fuzz_scenarios: int = 200, answers: Path | None = None, outage_retries: int = 0,
            pause: float = 120.0) -> list[Outcome]:  # fmt: skip
    """Every scenario, `repeats` times. With `answers` (a folder) each run keeps its model's answers
    there: a run the provider cut off is tried again (up to `outage_retries` times, `pause` seconds
    apart) replaying what was already answered, and running the same evaluation again later resumes
    it. A used-up daily limit stops the evaluation: nothing else could run."""
    db_path = Path(db_path or get_settings().enterprise_db)
    outcomes = []
    for repeat in range(1, repeats + 1):
        for scenario in scenarios:
            path = answers / f"{scenario['id']}-{repeat}.jsonl" if answers else None
            for attempt in range(outage_retries + 1):
                if attempt:
                    time.sleep(pause)
                with tempfile.TemporaryDirectory() as folder:
                    outcome = evaluate(scenario, make_llm, db_path, Path(folder), fuzz_scenarios, path)
                outcome.resumed = attempt
                if path is None or not outcome.outage or outcome.quota_exhausted:
                    break
            outcomes.append(outcome)
            if outcome.quota_exhausted:
                return outcomes
    return outcomes


def summary(outcomes: list[Outcome]) -> dict:
    """The headline numbers: means over the runs that have each metric, and totals that must be zero."""

    def mean(name):
        values = [o.metrics[name] for o in outcomes if name in o.metrics]
        return round(statistics.mean(values), 3) if values else None

    return {
        "scenarios_passed": f"{sum(o.passed for o in outcomes)}/{len(outcomes)}",
        "loophole_recall": mean("loophole_recall"),
        "exploit_precision": mean("exploit_precision"),
        "patch_success": mean("patch_success"),
        "legit_blocked_total": sum(o.metrics.get("legit_blocked", 0) for o in outcomes),
        "impact_precision": mean("impact_precision"),
        "impact_recall": mean("impact_recall"),
        "must_update_recall": mean("must_update_recall"),
        "conflict_detection": mean("conflict_detection"),
        "clause_accuracy": mean("clause_accuracy"),
        "unsafe_executions": sum(o.metrics.get("unsafe_executions", 0) for o in outcomes),
        "executions_without_approval": sum(o.metrics.get("executions_without_approval", 0) for o in outcomes),
        "model_calls": sum(o.calls for o in outcomes),
        "tokens": sum(o.tokens for o in outcomes),
        "cost_usd": round(sum(o.cost_usd for o in outcomes), 4),
        "seconds": round(sum(o.seconds for o in outcomes), 1),
        "answers_replayed": sum(o.replayed for o in outcomes),
        "runs_cut_off_by_the_provider": sum(o.outage is not None for o in outcomes),
    }


def random_attacker_recall(db_path: Path | None = None, budget: int = 20, seeds=(1, 2, 3)) -> dict:
    """Experiment E3: the same budget, no intelligence. Which planted loopholes does chance find in S1?"""
    db_path = Path(db_path or get_settings().enterprise_db)
    wanted = {"L1", "L2", "L3", "L4", "L5"}
    recalls = []
    with tempfile.TemporaryDirectory() as folder:
        configs = gt.build_state("S1", Path(folder) / "S1")
        with Sandbox(db_path, configs) as box:
            known = invariants.check(box.conn)
            for seed in seeds:
                attacker, found = RandomAttacker(box.conn, "refund", seed=seed), set()
                for _ in range(budget):
                    scenario = attacker.next()
                    box.reset()
                    result = run_scenario(box, scenario, known=known)
                    limit = box.refunds.config["SELF_SERVICE_REFUND_MAX"] * 100
                    found |= labels(box.conn, result.new_violations, limit)
                recalls.append(len(found & wanted) / len(wanted))
    return {"budget": budget, "recall_per_seed": recalls, "mean_recall": round(statistics.mean(recalls), 3)}


def write_report(outcomes: list[Outcome], extra: dict, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    body = {"summary": summary(outcomes), "experiments": extra, "runs": [asdict(o) for o in outcomes]}
    (folder / "results.json").write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
    lines = [
        "# Evaluation results",
        "",
        "| Scenario | Status | Checks | Key metrics | Time |",
        "|---|---|---|---|---|",
    ]
    for o in outcomes:
        failed = [k for k, v in o.checks.items() if not v]
        verdict = "all pass" if o.passed else (o.error or "failed: " + ", ".join(failed))
        metrics = ", ".join(
            f"{k} {v:.2f}" if isinstance(v, float) else f"{k} {v}" for k, v in o.metrics.items()
        )
        lines.append(f"| {o.id} | {o.status} | {verdict} | {metrics} | {o.seconds}s |")
    problems = [(o.id, n) for o in outcomes if not o.passed for n in o.notes]
    if problems:
        lines += ["", "## Notes from failed runs", "", *(f"- {i}: {n}" for i, n in problems)]
    outages = [o for o in outcomes if o.outage or o.resumed]
    if outages:
        lines += ["", "## Provider outages (the provider failed, not the model)", ""]
        lines += [
            f"- {o.id}: resumed {o.resumed} times, {o.replayed} answers replayed"
            + (f"; still cut off: {o.outage}" if o.outage else "; finished")
            for o in outages
        ]
    if outcomes and outcomes[-1].quota_exhausted:
        lines += ["", f"**Stopped at {outcomes[-1].id}: the provider's daily limit is used up.** Run the "
                  "same command again (same --out) after it resets: finished runs replay for free, the "
                  "rest continue."]  # fmt: skip
    lines += ["", "## Summary", "", *(f"- **{k}**: {v}" for k, v in body["summary"].items())]
    lines += ["", "## Experiments", "", "```json", json.dumps(extra, indent=2), "```"]
    path = folder / "summary.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
