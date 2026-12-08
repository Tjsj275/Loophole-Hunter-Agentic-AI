"""The workflow: one request, from plain words to an approval package, with people in the loop.

    plan -> [human approves the rules to test] -> attack -> defend -> package
         -> [human approves, rejects] -> execute -> verify

After every step the whole state is saved, so a crash or restart continues where it stopped and
never repeats work (failure profile F2). The two pauses wait for people; nothing between them
can change production.
"""

import json
import sqlite3
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lh.agents.attacker import Attempt, attack
from lh.agents.conformance import conformance
from lh.agents.context import DOMAINS, make_brief
from lh.agents.defender import REVISE, TRANSLATE, PatchProposal, defend
from lh.agents.exposure import exposure
from lh.agents.investigate import investigate
from lh.agents.package import build_package
from lh.agents.planner import plan_request
from lh.control.approvals import APPROVERS, ApprovalDesk, ApprovalError, required_role
from lh.control.audit import AuditLog
from lh.control.tools import Toolbox
from lh.core.settings import get_settings
from lh.core.vocab import ExecutionStatus, RunStatus
from lh.gates.runner import GateInputs, GateReport, GateResult, run_gates
from lh.knowledge.evidence import Claim, DocumentQuote, Ledger
from lh.knowledge.graph import build_graph
from lh.knowledge.search import HybridSearch
from lh.llm.client import LLM, LLMError, LLMQuotaExhausted, LLMUnavailable, Meter
from lh.llm.structured import ask
from lh.sandbox import invariants
from lh.sandbox.changes import SetConfig, apply_changes, parse_changes
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

STEPS = {  # what each kind of request runs, in order
    "red_team_change": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "audit": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "confirm_report": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "evaluate_fix": ("plan", "invariants", "attack", "evaluate", "defend", "package", "decision", "verify"),
    "exposure": ("plan", "exposure"),
    "investigate": ("plan", "investigate"),
    "investigate_and_fix": (
        "plan",
        "investigate",
        "invariants",
        "attack",
        "defend",
        "package",
        "decision",
        "verify",
    ),
    "conformance": ("plan", "conformance"),
    "retest": ("retest",),
}


@dataclass
class Run:
    run_id: str
    request: str
    status: RunStatus = RunStatus.RUNNING
    step: str = "plan"
    waiting_for: str | None = None  # invariants | approval
    data: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


class Workflow:
    def __init__(
        self,
        llm: LLM,
        production: Path | None = None,
        db_path: Path | None = None,
        state_dir: Path | None = None,
        fuzz_scenarios: int = 200,
        secret: bytes | None = None,
    ):
        settings = get_settings()
        self.llm = llm
        self.production = Path(production or settings.world_dir / "configs")
        self.db_path = Path(db_path or settings.enterprise_db)
        self.state = Path(state_dir or settings.runs_dir)
        self.state.mkdir(parents=True, exist_ok=True)
        self.fuzz_scenarios = fuzz_scenarios
        self.audit = AuditLog(self.state / "audit.jsonl")
        self.desk = ApprovalDesk(self.state / "state.db", secret)
        self.graph = build_graph(config_dir=self.production)
        self.toolbox = Toolbox(
            self.graph, HybridSearch(self.graph.library.passages), self.audit, self.desk, self.db_path,
            self.production,
        )  # fmt: skip
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, body TEXT, updated TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS library (run_id TEXT, domain TEXT, scenario TEXT)")

    # ------------------------------------------------------------------ public

    def start(self, request: str) -> Run:
        return self._advance(self.create(request))

    def create(self, request: str) -> Run:
        """A new run, saved but not started: resume() starts it (the API does so in the background)."""
        run = Run(f"RUN-{uuid.uuid4().hex[:8].upper()}", request)
        self.audit.record("run_started", "user", run=run.run_id, request=request)
        self._save(run)
        return run

    def decide(self, run_id: str, decision: dict) -> Run:
        """Record a person's decision at a pause, without continuing: resume() continues the run.
        A decision that is not allowed raises ValueError and changes nothing."""
        run = self.load(run_id)
        if not run.waiting_for:
            raise ValueError(f"{run_id} is not waiting for a decision")
        self._decide(run, decision)
        self._save(run)
        return run

    def view(self, run_id: str) -> dict:
        """A run as JSON-ready data."""
        return _plain(self.load(run_id))

    def fail(self, run_id: str, reason: str) -> None:
        """Mark a run that crashed outside the steps' own error handling: it must not look RUNNING."""
        run = self.load(run_id)
        run.status, run.waiting_for = RunStatus.FAILED, None
        run.notes.append(f"failed: {reason}")
        self.audit.record("run_failed", "system", run=run_id, reason=reason)
        self._save(run)

    def runs(self) -> list[dict]:
        """Every run, newest first, without its details."""
        with self._db() as db:
            rows = db.execute("SELECT body, updated FROM runs ORDER BY updated DESC").fetchall()
        keys = ("run_id", "request", "status", "step", "waiting_for")
        return [{**{k: json.loads(body)[k] for k in keys}, "updated": updated} for body, updated in rows]

    def retest(self, changes: list[dict], by: str = "config-commit") -> Run:
        """SC-09: a configuration change was committed. Re-run every known attack against it, look for
        new ones, and if anything breaks, raise an alert and recommend reverting the change."""
        domain = "procurement" if "procurement" in changes[0]["file"] else "refund"
        run = Run(f"RUN-{uuid.uuid4().hex[:8].upper()}", f"re-test after a change by {by}", step="retest")
        run.data["plan"] = {"intent": "retest", "domain": domain, "proposed": changes}
        run.data["approved"] = list(DOMAINS[domain]["invariants"])
        self.audit.record("retest_started", by, run=run.run_id, changes=changes)
        self._save(run)
        return self._advance(run)

    def resume(self, run_id: str, decision: dict | None = None) -> Run:
        """Continue a run: after a restart (no decision), or with a person's decision at a pause."""
        run = self.load(run_id)
        if run.waiting_for and decision is None:
            return run  # still waiting for a person
        if run.waiting_for:
            self._decide(run, decision)
        return self._advance(run)

    def load(self, run_id: str) -> Run:
        with self._db() as db:
            row = db.execute("SELECT body FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise LookupError(f"no run {run_id}")
        body = json.loads(row[0])
        body["status"] = RunStatus(body["status"])
        return Run(**body)

    # ------------------------------------------------------------------ the loop

    def _advance(self, run: Run) -> Run:
        while run.status == RunStatus.RUNNING and run.waiting_for is None:
            step, self._meter = getattr(self, f"_{run.step}"), Meter()
            try:
                step(run)
            except LLMError as exc:  # the model failed for good: finish what is safe, execute nothing
                run.status = RunStatus.PARTIAL
                run.notes.append(f"{run.step} incomplete: {_provider_problem(exc)}")
                self.audit.record("step_incomplete", "agent", run=run.run_id, step=run.step, error=str(exc))
            self._count(run, self._meter)  # calls made by a failed step are paid for too
            self._save(run)
        return run

    def _next(self, run: Run, waiting_for: str | None = None) -> None:
        steps = STEPS[run.data["plan"]["intent"]]
        run.step = steps[steps.index(run.step) + 1]
        run.waiting_for = waiting_for
        if waiting_for:
            run.status = RunStatus.AWAITING_APPROVAL

    # ------------------------------------------------------------------ steps

    def _plan(self, run: Run) -> None:
        meter = self._meter
        plan = plan_request(run.request, self.llm, self.production, meter, self.graph.library)
        run.data["plan"] = plan.model_dump(mode="json")
        if plan.status == "NEEDS_CLARIFICATION":
            run.status, run.notes = RunStatus.NEEDS_CLARIFICATION, [plan.message]
        elif plan.status == "ABSTAINED":
            run.status, run.notes = RunStatus.ABSTAINED, [plan.message]
        elif plan.intent in ("exposure", "investigate", "investigate_and_fix", "conformance"):
            self._next(run)
        else:
            run.data["draft_invariants"] = self._draft_invariants(plan.domain)
            self._next(run, waiting_for="invariants")

    def _draft_invariants(self, domain: str) -> list[dict]:
        """The rules to test, each with its policy sources, checked against the documents (SC-10)."""
        ledger = Ledger(self.graph, db_path=self.db_path)
        draft = []
        for invariant_id in DOMAINS[domain]["invariants"]:
            invariant = invariants.INVARIANTS[invariant_id]
            refs = list(invariant.source)
            cited = [self.graph.library.get(r) for r in refs if self.graph.library.get(r) is not None]
            claim = Claim(text=invariant.statement, citations=tuple(
                DocumentQuote(ref=p.ref, quote=p.text[:60]) for p in cited
            ))  # fmt: skip
            status = ledger.verify(claim).status
            draft.append(
                {"id": invariant_id, "statement": invariant.statement, "sources": refs, "status": status}
            )
        return draft

    def _invariants(self, run: Run) -> None:  # pragma: no cover - only reached through a decision
        raise AssertionError("waits for a person")

    def _attack(self, run: Run) -> None:
        plan, meter = run.data["plan"], self._meter
        with tempfile.TemporaryDirectory() as folder:
            target = apply_changes(self.production, parse_changes(plan["proposed"]), Path(folder) / "target")
            brief = make_brief(plan["domain"], target, tuple(run.data["approved"]), self.graph.library)
            report = attack(self.llm, brief, target, self.db_path, tuple(run.data["approved"]), meter=meter,
                            focus=plan.get("focus"))  # fmt: skip
        run.data["attack"] = {
            "attempts": len(report.attempts),
            "rounds": report.rounds,
            "findings": [f.scenario.model_dump(mode="json") for f in report.findings],
            # what the sandbox recorded for each finding (the scenario only names what the attacker expected)
            "broke": [
                [f"{v.invariant}: {v.detail}" for v in f.result.new_violations] for f in report.findings
            ],
        }
        self._remember(run, plan["domain"], run.data["attack"]["findings"])
        self._next(run)
        if report.stopped:
            run.notes.append(f"the attack stopped early ({report.stopped}); its findings so far are kept")
        relevant = report.findings
        if plan["intent"] == "confirm_report":  # only the reported behaviour can confirm the report
            rules = set(plan.get("rules") or ())
            relevant = [
                f
                for f in report.findings
                if not rules or rules & {v.invariant for v in f.result.new_violations}
            ]
            run.data["verdict"] = "CONFIRMED" if relevant else "NOT_REPRODUCED"
            others = sorted(
                {v.invariant for f in report.findings if f not in relevant for v in f.result.new_violations}
            )
            if others and not relevant:
                run.notes.append(
                    f"not what was reported, but other attacks broke {', '.join(others)}: audit recommended"
                )
        if not relevant and report.stopped:  # a failed search proves nothing either way
            run.data.pop("verdict", None)
            run.status, run.step = RunStatus.PARTIAL, "done"
            run.notes.append(
                f"inconclusive: nothing reproduced in {len(report.attempts)} attempts before it stopped"
            )
        elif not relevant:
            run.status, run.step = RunStatus.COMPLETED, "done"
            tried = [
                s.title or f"scenario {n}" for n, s in enumerate((a.scenario for a in report.attempts), 1)
            ]
            outcome = (
                "the reported behaviour could not be reproduced"
                if report.findings
                else "no rule could be broken"
            )
            run.notes.append(f"{outcome} in {len(report.attempts)} attempts: {', '.join(tried)}")

    def _evaluate(self, run: Run) -> None:
        """SC-04: test the person's own fix exactly as proposed, then still look for the best fix."""
        plan, meter = run.data["plan"], self._meter
        proposed = parse_changes(plan["proposed"])
        findings = self._findings(run, proposed)
        with tempfile.TemporaryDirectory() as folder:
            target = apply_changes(self.production, proposed, Path(folder) / "target")
            brief = make_brief(plan["domain"], target, tuple(run.data["approved"]), self.graph.library,
                               tables=False, templates=True)  # fmt: skip
        prompt = f"{brief.text}\n\n## The proposed fix\n{plan['focus']}"
        their = ask(self.llm, TRANSLATE, prompt, PatchProposal, meter)
        inputs = GateInputs(tuple(their.changes), tuple(f.scenario for f in findings), proposed,
                            tuple(run.data["approved"]), self.fuzz_scenarios)  # fmt: skip
        report = run_gates(inputs, self.db_path, self.production)
        run.data["evaluation"] = {
            "changes": [c.model_dump(mode="json", by_alias=True) for c in their.changes],
            "passed": report.passed,
            "still_open": [
                d.split(":")[0] for r in report.results if r.gate == "exploits" for d in r.details
            ],
            "gates": [asdict(r) for r in report.results],
            "honest_refused": len(report.replay.of("legit_blocked")) if report.replay else 0,
        }
        self._next(run)

    def _exposure(self, run: Run) -> None:
        plan = run.data["plan"]
        start, end = (date.fromisoformat(d) for d in plan["period"])
        with Sandbox(self.db_path, self.production) as box:  # every kind, whatever words the request used:
            report = exposure(box.conn, start, end)  # reading is cheap, and hidden abuse is not
        run.data["exposure"] = _plain(report) | {"asked": plan["categories"]}
        if plan["categories"]:
            run.notes.append(f"asked about {', '.join(plan['categories'])}; every kind was checked")
        run.notes += report.summary()
        run.notes.append(
            "Recovering money or contacting customers is a decision for people (BLOCKED for the agent)."
        )
        run.status, run.step = RunStatus.COMPLETED, "done"

    def _investigate(self, run: Run) -> None:
        plan = run.data["plan"]
        found = investigate(plan["subject"], self.db_path, self.graph)
        run.data["investigation"] = _plain(found)
        if not found.found:
            run.status, run.notes = RunStatus.NEEDS_CLARIFICATION, [f"There is no refund {plan['subject']}."]
            return
        run.notes.append("Issuing or reprocessing a refund is for authorised staff (BLOCKED for the agent).")
        if plan["intent"] == "investigate_and_fix" and found.fix:
            plan["proposed"] = [found.fix]  # SC-06C: the investigation's root cause becomes the change
            run.data["draft_invariants"] = self._draft_invariants(plan["domain"] or "refund")
            self._next(run, waiting_for="invariants")
        else:
            run.status, run.step = RunStatus.COMPLETED, "done"

    def _conformance(self, run: Run) -> None:
        plan, meter = run.data["plan"], self._meter
        clauses, flags = conformance(
            plan["subject"],
            plan["domain"] or "refund",
            self.graph,
            self.db_path,
            self.llm,
            meter,
            self.fuzz_scenarios,
        )
        run.data["conformance"] = _plain(clauses)
        run.data["security_findings"] = flags
        run.status, run.step = RunStatus.COMPLETED, "done"

    def _retest(self, run: Run) -> None:
        plan, meter = run.data["plan"], self._meter
        changes = parse_changes(plan["proposed"])
        with self._db() as db:
            known = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT DISTINCT scenario FROM library WHERE domain = ?", (plan["domain"],)
                )
            ]
        with tempfile.TemporaryDirectory() as folder:
            target = apply_changes(self.production, changes, Path(folder) / "target")
            reopened = []
            with Sandbox(self.db_path, target) as box:
                for raw in known:
                    box.reset()
                    if run_scenario(box, Scenario.model_validate(raw), run.data["approved"]).reproduced:
                        reopened.append(raw.get("title") or "?")
            brief = make_brief(plan["domain"], target, tuple(run.data["approved"]), self.graph.library)
            report = attack(self.llm, brief, target, self.db_path, tuple(run.data["approved"]), meter=meter)
        keys = [f"config:{c.file}#{c.key}" for c in changes if isinstance(c, SetConfig)]
        records = sorted({e.target for k in keys for e in self.graph.find(source=k, type="MENTIONED_IN")})
        run.data["retest"] = {
            "library": len(known),
            "reopened": reopened,
            "new_findings": [f.scenario.model_dump(mode="json") for f in report.findings],
            "broken": sorted({v.invariant for f in report.findings for v in f.result.new_violations}),
            "mentioned_in": records,
        }
        self._remember(run, plan["domain"], run.data["retest"]["new_findings"])
        if report.stopped:
            run.notes.append(f"the search for new attacks stopped early ({report.stopped})")
        run.step = "done"
        if reopened or report.findings:
            revert = [
                {"op": "set_config", "file": c.file, "key": c.key, "from": c.new, "to": c.old}
                for c in changes
                if isinstance(c, SetConfig)
            ]
            run.data["recommendation"] = {
                "action": "revert the change before it goes live",
                "changes": revert,
                "approver": APPROVERS[required_role(changes[0].file)],
            }
            run.status = RunStatus.ALERT
            run.notes.append(f"the change breaks {', '.join(run.data['retest']['broken'] or reopened)}")
        else:
            run.status = RunStatus.COMPLETED

    def _revise(self, run: Run) -> None:
        """SC-11a: the approver asked for a modification; apply exactly that, test everything again."""
        plan, meter = run.data["plan"], self._meter
        proposed = parse_changes(plan["proposed"])
        findings = self._findings(run, proposed)
        current = json.dumps(run.data["defense"]["patch"])
        prompt = f"## Current patch\n{current}\n\n## The approver asked\n{run.data['modification']}"
        revised = ask(self.llm, REVISE, prompt, PatchProposal, meter)
        inputs = GateInputs(tuple(revised.changes), tuple(f.scenario for f in findings), proposed,
                            tuple(run.data["approved"]), self.fuzz_scenarios)  # fmt: skip
        report = run_gates(inputs, self.db_path, self.production)
        run.data["revision"] = run.data.get("revision", 1) + 1
        run.data["defense"] = {
            "status": "PASSED" if report.passed else "FAILED",
            "attempts": 1,
            "patch": [c.model_dump(mode="json", by_alias=True) for c in revised.changes],
            "gates": [asdict(r) for r in report.results],
        }
        failed = [f"{r.gate}: {r.summary}" for r in report.results if not r.passed]
        if failed:
            run.notes.append(f"revision {run.data['revision']} reopens risk: " + "; ".join(failed))
        run.step = "package"

    def _defend(self, run: Run) -> None:
        plan, meter = run.data["plan"], self._meter
        proposed = parse_changes(plan["proposed"])
        findings = self._findings(run, proposed)
        with tempfile.TemporaryDirectory() as folder:
            target = apply_changes(self.production, proposed, Path(folder) / "target")
            brief = make_brief(plan["domain"], target, tuple(run.data["approved"]), self.graph.library,
                               tables=False, templates=True)  # fmt: skip
        result = defend(self.llm, brief, findings, proposed, self.db_path, tuple(run.data["approved"]),
                        meter=meter, fuzz_scenarios=self.fuzz_scenarios)  # fmt: skip
        best = result.best
        run.data["defense"] = {
            "status": result.status,
            "attempts": len(result.attempts),
            "patch": [c.model_dump(mode="json", by_alias=True) for c in best.proposal.changes],
            "gates": [asdict(r) for r in best.report.results],
        }
        self._next(run)
        if result.status != "PASSED":
            run.status = RunStatus.PARTIAL
            run.notes.append("NO_SAFE_PATCH_FOUND: the best attempt and its failed gates are attached")

    def _package(self, run: Run) -> None:
        plan = run.data["plan"]
        proposed, patch = parse_changes(plan["proposed"]), parse_changes(run.data["defense"]["patch"])
        gates = tuple(
            GateResult(**{**g, "details": tuple(g["details"])}) for g in run.data["defense"]["gates"]
        )
        stale = self._stale(proposed, patch)
        report = GateReport("", gates, stale)
        package = build_package(run.request, proposed, patch, self._findings(run, proposed), report,
                                self.graph, self.production)  # fmt: skip
        package.revision = run.data.get("revision", 1)
        package.notes = [n for n in run.notes if n.startswith("revision")]
        run.data["package"] = _plain(package)
        self.audit.record("package_ready", "agent", run=run.run_id, package=package.package_id,
                          fingerprint=package.fingerprint)  # fmt: skip
        self._next(run, waiting_for="approval")

    def _decision(self, run: Run) -> None:  # pragma: no cover - only reached through a decision
        raise AssertionError("waits for a person")

    def _verify(self, run: Run) -> None:
        """After execution: every finding is run again against production, read-only (SC-11c)."""
        still_open = []
        with Sandbox(self.db_path, self.production) as box:
            for scenario in run.data["attack"]["findings"]:
                box.reset()
                if run_scenario(box, Scenario.model_validate(scenario), run.data["approved"]).reproduced:
                    still_open.append(scenario.get("title", "?"))
        run.data["verification"] = {"rerun": len(run.data["attack"]["findings"]), "still_open": still_open}
        run.status = RunStatus.ALERT if still_open else RunStatus.COMPLETED
        run.step = "done"

    # ------------------------------------------------------------------ people's decisions

    def _decide(self, run: Run, decision: dict) -> None:
        who = decision.get("by", "unknown")
        if run.waiting_for == "invariants":
            offered = {i["id"] for i in run.data["draft_invariants"]}
            approved = [i for i in decision.get("approve", []) if i in offered]
            if not approved:
                raise ValueError("approve at least one of the offered rules")
            run.data["approved"] = approved
            self.audit.record("invariants_approved", who, run=run.run_id, approved=approved)
            self._next(run)
        elif run.waiting_for == "approval":
            self._approval(run, decision, who)
        run.waiting_for = None
        if run.status == RunStatus.AWAITING_APPROVAL:
            run.status = RunStatus.RUNNING

    def _approval(self, run: Run, decision: dict, who: str) -> None:
        package = run.data["package"]
        if decision.get("verdict") == "modify":
            run.data["modification"] = decision.get("request", "")
            self.audit.record("modification_requested", who, run=run.run_id, request=run.data["modification"])
            run.step = "revise"
            return
        if decision.get("verdict") == "reject":
            run.status = RunStatus.COMPLETED
            package["status"] = ExecutionStatus.REJECTED
            run.notes.append(f"rejected by {who}: {decision.get('reason', '')}")
            self.audit.record("package_rejected", who, run=run.run_id, package=package["package_id"],
                              reason=decision.get("reason", ""))  # fmt: skip
            run.step = "done"
            return
        changes = package["changes"]
        role = required_role(changes[0]["file"])
        try:
            token = self.desk.issue(package["package_id"], package["fingerprint"], who, role)
        except ApprovalError as exc:
            raise ValueError(str(exc)) from exc
        self.audit.record("package_approved", who, run=run.run_id, package=package["package_id"])
        arguments = {"package_id": package["package_id"], "changes": changes, "approval_token": token}
        result = self.toolbox.call("modify_production_config", arguments)
        package["status"] = result.status
        if result.status != ExecutionStatus.EXECUTED:
            run.status = RunStatus.ALERT
            run.notes.append(f"execution: {result.status} {result.error or ''}")
            run.step = "done"
            return
        self.graph = build_graph(config_dir=self.production)
        run.step = "verify"

    # ------------------------------------------------------------------ helpers

    def _findings(self, run: Run, proposed) -> list[Attempt]:
        """Re-run the stored findings: evidence is reproduced, never taken from memory."""
        found = []
        with tempfile.TemporaryDirectory() as folder:
            target = apply_changes(self.production, proposed, Path(folder) / "target")
            with Sandbox(self.db_path, target) as box:
                for raw in run.data["attack"]["findings"]:
                    box.reset()
                    scenario = Scenario.model_validate(raw)
                    result = run_scenario(box, scenario, run.data["approved"])
                    if result.reproduced:
                        found.append(Attempt(0, scenario, result))
        return found

    def _remember(self, run: Run, domain: str, scenarios: list[dict]) -> None:
        """Every reproduced attack joins the library that later changes are re-tested against."""
        with self._db() as db:
            db.executemany(
                "INSERT INTO library VALUES (?, ?, ?)",
                [(run.run_id, domain, json.dumps(s, sort_keys=True)) for s in scenarios],
            )

    def _stale(self, proposed, patch) -> tuple[str, ...]:
        from lh.gates.regression import is_stale

        tests = [e.target.removeprefix("test:") for e in self.graph.edges if e.type == "VALIDATED_BY"]
        changes = (*proposed, *patch)
        return tuple(dict.fromkeys(t for t in tests if is_stale(t, changes)))

    def _count(self, run: Run, meter: Meter) -> None:
        cost = run.data.setdefault("cost", {"calls": 0, "tokens": 0, "usd": 0.0, "seconds": 0.0})
        cost["calls"] += meter.calls
        cost["tokens"] += meter.input_tokens + meter.output_tokens
        cost["usd"] += meter.cost_usd
        cost["seconds"] += meter.seconds

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """One transaction on the state database; the file is always closed again (Windows locks it)."""
        conn = sqlite3.connect(self.state / "state.db")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _save(self, run: Run) -> None:
        body = json.dumps(_plain(run), ensure_ascii=False)
        with self._db() as db:
            db.execute(
                "INSERT INTO runs VALUES (?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET body = ?, updated = ?",
                (run.run_id, body, _now(), body, _now()),
            )


def _plain(value):
    """Dataclasses, pydantic models and enums as JSON-ready data."""
    if is_dataclass(value):
        return {k: _plain(v) for k, v in vars(value).items()}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "value") and isinstance(value, str):
        return value.value
    if isinstance(value, date):
        return value.isoformat()
    return value


def _provider_problem(exc: LLMError) -> str:
    """What a person should know when the model fails: whether waiting helps, and how long."""
    if isinstance(exc, LLMQuotaExhausted):
        return f"the model's free daily limit is used up; start the request again tomorrow ({exc})"
    if isinstance(exc, LLMUnavailable):
        return f"the model provider is not answering; try again later ({exc})"
    return str(exc)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
