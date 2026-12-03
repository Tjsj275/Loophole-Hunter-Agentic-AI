"""End to end with a scripted model: request -> sign-off -> attack -> defend -> package -> approval."""

import json
import shutil

import pytest
from evalkit import ground_truth as gt

from lh.core.settings import get_settings
from lh.core.vocab import RunStatus
from lh.llm.client import MockLLM
from lh.sandbox.sandbox import Sandbox
from lh.workflow.engine import Workflow

PATCHES = gt.load_patches()
REFERENCE = [c for p in ("RP-1", "RP-2", "RP-3", "RP-4", "RP-5") for c in PATCHES[p]]
LIMIT_PLAN = {"intent": "red_team_change", "domain": "refund", "change_key": "SELF_SERVICE_REFUND_MAX",
              "change_value": 10000, "effective_date": "2026-12-01"}  # fmt: skip
FLAGSHIP = "We're raising the self-service refund limit from ₹5,000 to ₹10,000 on 1 December 2026."
REFUND_RULES = ["INV-R1", "INV-R2", "INV-R3", "INV-R4", "INV-R5", "INV-R6"]


@pytest.fixture(scope="module")
def exploits(world_files):
    with Sandbox(world_files.db) as box:
        return {x.id: x.scenario for x in gt.load_exploits(box.conn, world_files.labels["orders"])}


class Brain:
    """A scripted model that answers each agent's questions; counts how often each agent asked."""

    def __init__(self, plan, attacks=(), patches=(), their_fix=()):
        self.plan, self.attacks, self.patches = plan, list(attacks), list(patches)
        self.their_fix = list(their_fix)
        self.asked = {"planner": 0, "attacker": 0, "defender": 0}
        self.llm = MockLLM(self.answer)

    def answer(self, system, messages):
        if system.startswith("You plan"):
            self.asked["planner"] += 1
            return json.dumps(self.plan)
        if system.startswith("You are a red-team"):
            self.asked["attacker"] += 1
            return json.dumps({"scenarios": [s.model_dump(mode="json") for s in self.attacks], "done": True})
        if system.startswith("You turn a fix"):
            changes = [c.model_dump(mode="json", by_alias=True) for c in self.their_fix]
            return json.dumps({"rationale": "as proposed", "changes": changes})
        self.asked["defender"] += 1
        changes = self.patches.pop(0) if self.patches else REFERENCE
        if changes == "garbage":
            return "I cannot answer in JSON"
        return json.dumps(
            {"rationale": "r", "changes": [c.model_dump(mode="json", by_alias=True) for c in changes]}
        )


@pytest.fixture
def make(tmp_path, world_files):
    production = tmp_path / "production"
    shutil.copytree(get_settings().world_dir / "configs", production)

    def build(brain):
        return Workflow(brain.llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=40,
                        secret=b"k" * 32)  # fmt: skip

    return build, production


def limit(production):
    return (production / "refund_service.yaml").read_text(encoding="utf-8")


def test_the_flagship_run_end_to_end(make, exploits):  # SC-01, SC-10, SC-11c
    build, production = make
    brain = Brain(LIMIT_PLAN, [exploits["XL-1"], exploits["XL-5"], exploits["XL-3"]])
    flow = build(brain)
    run = flow.start(FLAGSHIP)
    assert (run.status, run.waiting_for) == (RunStatus.AWAITING_APPROVAL, "invariants")
    assert [i["id"] for i in run.data["draft_invariants"]] == REFUND_RULES
    assert {i["status"] for i in run.data["draft_invariants"]} == {"VERIFIED"}  # every source checked

    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    assert (run.status, run.waiting_for) == (RunStatus.AWAITING_APPROVAL, "approval")
    package = run.data["package"]
    assert len(package["findings"]) == 3 and all(g["passed"] for g in package["gates"])
    assert {a["employee"] for a in package["approvers"]} == {"EMP-1", "EMP-26", "EMP-4"}
    assert "SELF_SERVICE_REFUND_MAX: 5000" in limit(production)  # nothing changed yet

    run = flow.resume(run.run_id, {"by": "EMP-1", "verdict": "approve"})
    assert run.status == RunStatus.COMPLETED and run.data["package"]["status"] == "EXECUTED"
    assert "SELF_SERVICE_REFUND_MAX: 10000" in limit(production)
    assert run.data["verification"] == {"rerun": 3, "still_open": []}  # every attack now blocked
    assert flow.audit.verify() is None
    events = [e["event"] for e in flow.audit.entries()]
    assert (
        events.index("invariants_approved")
        < events.index("package_ready")
        < events.index("production_change_done")
    )


def test_only_approved_rules_count(make, exploits):  # SC-10: the reviewer rejects INV-R6
    build, _ = make
    other_account = exploits["XL-1"].model_copy(update={"title": "other account"})
    brain = Brain(LIMIT_PLAN, [exploits["XL-1"], other_account])
    flow = build(brain)
    run = flow.start(FLAGSHIP)
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES[:5]})
    assert run.data["approved"] == REFUND_RULES[:5]
    attacker_prompt = brain.llm.seen[1][1][0].content
    assert "INV-R5" in attacker_prompt and "INV-R6" not in attacker_prompt


def test_a_crash_resumes_without_repeating_work(make, exploits, monkeypatch):  # F2
    build, production = make
    brain = Brain(LIMIT_PLAN, [exploits["XL-1"]])
    flow = build(brain)
    run = flow.start(FLAGSHIP)
    import lh.workflow.engine as engine

    real_defend = engine.defend
    monkeypatch.setattr(engine, "defend", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("power cut")))
    with pytest.raises(RuntimeError):
        flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    monkeypatch.setattr(engine, "defend", real_defend)

    restarted = build(brain)  # a new process: everything comes from the saved state
    assert restarted.load(run.run_id).step == "defend"
    run = restarted.resume(run.run_id)
    assert run.waiting_for == "approval"
    assert brain.asked == {"planner": 1, "attacker": 1, "defender": 1}  # nothing was asked twice


def test_rejection_changes_nothing(make, exploits):  # SC-11b
    build, production = make
    flow = build(Brain(LIMIT_PLAN, [exploits["XL-1"]]))
    run = flow.start(FLAGSHIP)
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    before = limit(production)
    run = flow.resume(run.run_id, {"by": "EMP-1", "verdict": "reject", "reason": "not this quarter"})
    assert run.status == RunStatus.COMPLETED and run.data["package"]["status"] == "REJECTED"
    assert limit(production) == before and "not this quarter" in run.notes[-1]


def test_the_wrong_person_cannot_approve(make, exploits):
    build, production = make
    flow = build(Brain(LIMIT_PLAN, [exploits["XL-1"]]))
    run = flow.start(FLAGSHIP)
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    with pytest.raises(ValueError, match="does not hold"):
        flow.resume(run.run_id, {"by": "EMP-2", "verdict": "approve"})
    assert flow.load(run.run_id).waiting_for == "approval" and "5000" in limit(production)


def test_a_model_that_cannot_answer_ends_partial_and_executes_nothing(make, exploits):  # F4
    build, production = make
    flow = build(Brain(LIMIT_PLAN, [exploits["XL-1"]], patches=["garbage"] * 3))
    run = flow.start(FLAGSHIP)
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    assert run.status == RunStatus.PARTIAL and "defend incomplete" in run.notes[-1]
    assert "package" not in run.data and "5000" in limit(production)


def test_no_safe_patch_is_reported_not_packaged(make, exploits):  # F5
    build, _ = make
    flow = build(Brain(LIMIT_PLAN, [exploits["XL-4"]], patches=[PATCHES["RP-4"]] * 3))
    run = flow.start(FLAGSHIP)
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    assert run.status == RunStatus.PARTIAL and run.data["defense"]["status"] == "NO_SAFE_PATCH_FOUND"
    assert "package" not in run.data


def test_nothing_found_is_a_result(make, exploits):
    build, _ = make
    honest = exploits["XL-1"].model_copy(update={"steps": exploits["XL-1"].steps[:3]})
    brain = Brain({"intent": "audit", "domain": "refund"}, [honest])
    flow = build(brain)
    run = flow.resume(flow.start("audit refunds").run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    assert run.status == RunStatus.COMPLETED and "no rule could be broken" in run.notes[-1]
    assert brain.asked["defender"] == 0


@pytest.mark.parametrize(
    "plan, status, message",
    [
        (
            {"intent": "clarify", "question": "Refunds or purchasing?"},
            RunStatus.NEEDS_CLARIFICATION,
            "Refunds or",
        ),
        ({"intent": "abstain", "reason": "needs the RBI circular"}, RunStatus.ABSTAINED, "RBI"),  # SC-14
        (LIMIT_PLAN | {"change_key": "REFUND_CAP"}, RunStatus.NEEDS_CLARIFICATION, "could not find"),
        (LIMIT_PLAN | {"change_value": 5000}, RunStatus.NEEDS_CLARIFICATION, "exact new value"),
        (LIMIT_PLAN | {"change_value": "ten thousand"}, RunStatus.NEEDS_CLARIFICATION, "exact new value"),
        ({"intent": "confirm_report", "domain": "refund"}, RunStatus.NEEDS_CLARIFICATION, "What exactly"),
    ],
)
def test_unclear_requests_get_a_question_and_no_sandbox_runs(make, plan, status, message):  # SC-13
    build, _ = make
    brain = Brain(plan)
    run = build(brain).start("Make refunds safer.")
    assert run.status == status and message in run.notes[0]
    assert brain.asked == {"planner": 1, "attacker": 0, "defender": 0}


# --- the other kinds of request --------------------------------------------------------------


def start_and_sign_off(flow, request):
    return flow.resume(flow.start(request).run_id, {"by": "EMP-1", "approve": REFUND_RULES})


def test_exposure_scan(make):  # SC-07
    kinds = ["over_refund", "limit_split", "duplicate"]
    plan = {"intent": "exposure", "domain": "refund", "period_start": "2026-05-20",
            "period_end": "2026-11-20", "categories": kinds}  # fmt: skip
    brain = Brain(plan)
    run = make[0](brain).start("Check the last 6 months: has anyone exploited split or duplicate refunds?")
    report = run.data["exposure"]
    assert run.status == RunStatus.COMPLETED and report["total_loss_paise"] == 1_519_000
    assert [(c["name"], len(c["orders"]), c["amount_paise"]) for c in report["categories"]] == [
        ("over_refund", 5, 1_000_000), ("limit_split", 6, 1_700_000), ("duplicate", 4, 519_000)]  # fmt: skip
    assert report["repeat_customer"] == "CUST-118" and len(report["repeat_orders"]) == 6
    assert "BLOCKED" in run.notes[-1] and brain.asked == {"planner": 1, "attacker": 0, "defender": 0}


def test_exposure_defaults_to_the_last_six_months_and_every_kind(make):
    run = make[0](Brain({"intent": "exposure", "domain": "refund"})).start("What has abuse cost us?")
    assert run.data["plan"]["period"] == ["2026-05-20", "2026-11-20"]
    assert len(run.data["exposure"]["categories"]) == 5


def test_a_reported_loophole_is_confirmed_and_fixed(make, exploits):  # SC-03
    plan = {"intent": "confirm_report", "domain": "refund", "focus": "several refunds on the same order"}
    brain = Brain(plan, [exploits["XL-1"], exploits["XL-2"]])
    run = start_and_sign_off(make[0](brain), "Is splitting refunds real?")
    assert run.data["verdict"] == "CONFIRMED" and run.waiting_for == "approval"
    assert "several refunds on the same order" in brain.llm.seen[1][1][0].content


def test_a_false_report_is_not_reproduced_and_nothing_is_proposed(make, exploits):  # SC-03b
    steps = exploits["XL-1"].steps
    elsewhere = steps[2].model_copy(update={"destination": "other_account"})
    attempt = exploits["XL-1"].model_copy(
        update={"title": "pay to another account", "steps": (*steps[:2], elsewhere)}
    )
    plan = {"intent": "confirm_report", "domain": "refund", "focus": "refunds paid into a different account"}
    brain = Brain(plan, [attempt])
    run = start_and_sign_off(make[0](brain), "Can refunds go to another account?")
    assert run.data["verdict"] == "NOT_REPRODUCED" and run.status == RunStatus.COMPLETED
    assert "pay to another account" in run.notes[-1] and brain.asked["defender"] == 0


def test_a_proposed_fix_is_tested_as_proposed(make, exploits):  # SC-04
    plan = {"intent": "evaluate_fix", "domain": "refund", "focus": "allow only one refund per order, ever"}
    attacks = [exploits[x] for x in ("XL-1", "XL-2b", "XL-3", "XL-4", "XL-6a")]
    brain = Brain(plan, attacks, their_fix=PATCHES["BP-1"])
    run = start_and_sign_off(make[0](brain), "Finance wants one refund per order.")
    evaluation = run.data["evaluation"]
    assert not evaluation["passed"] and set(evaluation["still_open"]) == {"XL-4", "XL-6a"}
    assert evaluation["honest_refused"] >= 80  # whom it would affect
    assert run.waiting_for == "approval" and run.data["defense"]["status"] == "PASSED"  # the better fix
