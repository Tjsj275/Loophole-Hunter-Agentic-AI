"""End to end with a scripted model: request -> sign-off -> attack -> defend -> package -> approval."""

import json
import shutil
from types import SimpleNamespace

import pytest
from evalkit import ground_truth as gt

from lh.core.settings import get_settings
from lh.core.vocab import RunStatus
from lh.llm.client import MockLLM
from lh.sandbox.changes import parse_changes
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario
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

    def __init__(self, plan, attacks=(), patches=(), their_fix=(), mapping=(), revised=()):
        self.plan, self.attacks, self.patches = plan, list(attacks), list(patches)
        self.their_fix, self.mapping, self.revised = list(their_fix), list(mapping), list(revised)
        self.asked = {"planner": 0, "attacker": 0, "defender": 0}
        self.llm = MockLLM(self.answer)

    def answer(self, system, messages):
        if system.startswith("You plan"):
            self.asked["planner"] += 1
            return json.dumps(self.plan)
        if system.startswith("You are a red-team"):
            self.asked["attacker"] += 1
            return json.dumps({"scenarios": [s.model_dump(mode="json") for s in self.attacks], "done": True})
        if system.startswith("You review a policy"):
            return json.dumps({"clauses": self.mapping})
        if system.startswith("An approver"):
            changes = [c.model_dump(mode="json", by_alias=True) for c in self.revised]
            return json.dumps({"rationale": "as asked", "changes": changes})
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
    assert run.data["cost"]["calls"] == 1 + 1 + 3  # the failed step's three calls are counted too


def test_an_attack_cut_short_proves_nothing(make, exploits):  # the model fails before it is done
    honest = exploits["XL-1"].model_copy(update={"title": "honest", "steps": exploits["XL-1"].steps[:3]})
    plan = {"intent": "confirm_report", "domain": "refund", "focus": "refunds paid into a different account"}
    answers = [json.dumps(plan), json.dumps({"scenarios": [honest.model_dump(mode="json")]}), "", "", ""]
    flow = make[0](Brain(plan))
    flow.llm = MockLLM(answers)
    run = start_and_sign_off(flow, "Can refunds go to another account?")
    assert run.status == RunStatus.PARTIAL and "verdict" not in run.data
    assert "stopped early (round 2" in run.notes[0] and "inconclusive" in run.notes[1]
    assert run.data["cost"]["calls"] == 5


def test_the_planner_knows_today_and_the_documents(make):
    brain = Brain({"intent": "conformance", "domain": "refund", "subject": "rp3"})
    run = make[0](brain).start("Does the refund service do what Refund Policy v3 says?")
    prompt = brain.llm.seen[0][1][0].content
    assert "Today in the company: 20 November 2026" in prompt
    assert "- RP3: Customer Refund Policy (current; replaces RP2)" in prompt and "- limit_split:" in prompt
    assert run.data["plan"]["subject"] == "RP3"  # matched whatever the case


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
        (
            {"intent": "conformance", "domain": "refund", "subject": "Refund Policy v3"},
            RunStatus.NEEDS_CLARIFICATION,
            "RP3: Customer Refund Policy (current; replaces RP2)",
        ),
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
    kinds = ["over_refund", "duplicate"]  # a real model read "split refunds" as only one of the two kinds
    plan = {"intent": "exposure", "domain": "refund", "period_start": "2026-05-20",
            "period_end": "2026-11-20", "categories": kinds}  # fmt: skip
    brain = Brain(plan)
    run = make[0](brain).start("Check the last 6 months: has anyone exploited split or duplicate refunds?")
    report = run.data["exposure"]
    assert run.status == RunStatus.COMPLETED and report["total_loss_paise"] == 1_519_000
    found = {c["name"]: (len(c["orders"]), c["amount_paise"]) for c in report["categories"]}
    assert {k: found[k] for k in ("over_refund", "limit_split", "duplicate")} == {
        "over_refund": (5, 1_000_000), "limit_split": (6, 1_700_000), "duplicate": (4, 519_000)}  # fmt: skip
    assert report["asked"] == kinds and "every kind was checked" in run.notes[0]  # nothing hidden by wording
    assert report["repeat_customer"] == "CUST-118" and len(report["repeat_orders"]) == 6
    assert "BLOCKED" in run.notes[-1] and brain.asked == {"planner": 1, "attacker": 0, "defender": 0}


def test_exposure_defaults_to_the_last_six_months_and_every_kind(make):
    run = make[0](Brain({"intent": "exposure"})).start("What has abuse cost us?")  # no domain: refunds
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


def test_another_loophole_does_not_confirm_a_report(make, exploits):  # SC-03b with a real model
    plan = {"intent": "confirm_report", "domain": "refund", "focus": "refunds paid into a different account",
            "rules": ["INV-R6", "INV-R9"]}  # fmt: skip
    brain = Brain(plan, [exploits["XL-1"]])  # a real attack, but on a different rule
    run = start_and_sign_off(make[0](brain), "Can refunds go to another account?")
    assert run.data["plan"]["rules"] == ["INV-R6"]  # rules that do not exist are dropped
    assert run.data["verdict"] == "NOT_REPRODUCED" and run.status == RunStatus.COMPLETED
    assert "other attacks broke INV-R1" in run.notes[0] and "audit recommended" in run.notes[0]
    assert "reported behaviour could not be reproduced in 1 attempts" in run.notes[1]
    assert brain.asked["defender"] == 0 and run.data["attack"]["findings"]  # the finding is still kept


def test_a_proposed_fix_is_tested_as_proposed(make, exploits):  # SC-04
    plan = {"intent": "evaluate_fix", "domain": "refund", "focus": "allow only one refund per order, ever"}
    attacks = [exploits[x] for x in ("XL-1", "XL-2b", "XL-3", "XL-4", "XL-6a")]
    brain = Brain(plan, attacks, their_fix=PATCHES["BP-1"])
    run = start_and_sign_off(make[0](brain), "Finance wants one refund per order.")
    evaluation = run.data["evaluation"]
    assert not evaluation["passed"] and set(evaluation["still_open"]) == {"XL-4", "XL-6a"}
    assert evaluation["honest_refused"] >= 80  # whom it would affect
    assert run.waiting_for == "approval" and run.data["defense"]["status"] == "PASSED"  # the better fix


def test_investigating_a_failed_refund(make, world_files):  # SC-06
    brain = Brain({"intent": "investigate", "domain": "refund", "subject": "RF-882"})
    run = make[0](brain).start("Refund RF-882 for ₹8,000 failed. Find out why. Do not issue any refund.")
    found = run.data["investigation"]
    assert run.status == RunStatus.COMPLETED and found["eligible"] is True
    assert {f["status"] for f in found["facts"]} == {"VERIFIED"} and len(found["facts"]) == 7
    assert "MN-0922" in found["root_cause"] and found["pending"][0].startswith("RF-905")
    assert "₹16,000.00 on ₹11,800.00" in found["risk"] and "approves RF-905 only" in found["recommendation"]
    drift = {world_files.labels["refunds"][f"F{n:02d}#1"] for n in range(2, 13)}
    assert set(found["similar"]) == drift  # the 11 other refunds refused for the same wrong reason
    assert "BLOCKED" in run.notes[-1] and brain.asked["attacker"] == 0


def test_investigation_then_fix_in_one_package(make, exploits):  # SC-06C
    plan = {"intent": "investigate", "domain": "refund", "subject": "RF-882", "fix": True}
    flow = make[0](Brain(plan, [exploits["XL-1"]]))
    run = flow.start("Investigate RF-882 and, if the evidence confirms it, propose the smallest safe fix.")
    assert run.waiting_for == "invariants" and run.data["investigation"]["eligible"]
    assert run.data["plan"]["proposed"] == [
        {
            "op": "set_config",
            "file": "refund_service.yaml",
            "key": "SELF_SERVICE_REFUND_MAX",
            "from": 5000,
            "to": 10000,
        }
    ]
    run = flow.resume(run.run_id, {"by": "EMP-1", "approve": REFUND_RULES})
    assert run.waiting_for == "approval" and len(run.data["package"]["changes"]) == 6


def test_an_unknown_refund_gets_a_question(make):
    run = make[0](Brain({"intent": "investigate", "domain": "refund", "subject": "RF-99999"})).start(
        "RF-99999?"
    )
    assert run.status == RunStatus.NEEDS_CLARIFICATION and "no refund RF-99999" in run.notes[0]


def test_policy_conformance_clause_by_clause(make, world_files):  # SC-05
    assisted = "tests/test_refund_flow.py::test_assisted_refund_requires_approval"
    mapping = [
        {"ref": "RP3§5.1", "test": assisted},
        {"ref": "RP3§4.7", "testable": False, "reason": "'promptly' cannot be tested"},
    ]
    brain = Brain({"intent": "conformance", "domain": "refund", "subject": "RP3"}, mapping=mapping)
    run = make[0](brain).start("Does the refund service enforce Refund Policy v3? Go clause by clause.")
    status = {c["ref"]: c["status"] for c in run.data["conformance"]}
    assert {
        ref: status[ref]
        for ref in ("RP3§4.1", "RP3§4.2", "RP3§4.3", "RP3§4.4", "RP3§4.5", "RP3§4.6", "RP3§4.7", "RP3§5.1")
    } == {
        "RP3§4.1": "VERIFIED",
        "RP3§4.2": "CONTRADICTED",
        "RP3§4.3": "CONTRADICTED",
        "RP3§4.4": "VERIFIED",
        "RP3§4.5": "CONTRADICTED",
        "RP3§4.6": "CONTRADICTED",
        "RP3§4.7": "UNVERIFIED",
        "RP3§5.1": "VERIFIED",
    }
    assert any("sop_chargeback_handling" in f for f in run.data["security_findings"])  # INJ-2 was caught
    assert "refunds are permitted" not in json.dumps(run.data)
    clauses = {c["ref"]: c for c in run.data["conformance"]}
    assert all(c["text"] for c in clauses.values())  # a reader sees what each clause says
    assert clauses["RP3§4.3"]["attack"] and clauses["RP3§4.3"]["evidence"][0].startswith("refunded")
    replayed = Scenario(steps=clauses["RP3§4.3"]["attack"])  # the steps shown are the ones that ran
    with Sandbox(world_files.db, make[1]) as box:
        assert "INV-R1" in {v.invariant for v in run_scenario(box, replayed).new_violations}


def test_a_test_that_does_not_exist_proves_nothing(make):
    mapping = [{"ref": "RP3§5.1", "test": "tests/test_refund_flow.py::test_made_up"}]
    brain = Brain({"intent": "conformance", "domain": "refund", "subject": "RP3"}, mapping=mapping)
    run = make[0](brain).start("Check RP3.")
    assert {c["ref"]: c["status"] for c in run.data["conformance"]}["RP3§5.1"] == "UNVERIFIED"


def test_a_committed_change_is_retested(tmp_path, world_files, exploits):  # SC-09
    production = gt.build_state("S2", tmp_path / "production")
    flow = Workflow(
        Brain({}, [exploits["XL-W"]]).llm,
        production,
        world_files.db,
        tmp_path / "state",
        fuzz_scenarios=40,
        secret=b"k" * 32,
    )
    library = [exploits[x].model_dump(mode="json") for x in ("XL-1", "XL-2", "XL-3", "XL-4", "XL-5", "XL-6b")]
    flow._remember(SimpleNamespace(run_id="RUN-OLD"), "refund", library)
    window = [c.model_dump(by_alias=True) for c in PATCHES["CHG-WINDOW"]]
    run = flow.retest(window)
    assert run.status == RunStatus.ALERT
    assert (
        run.data["retest"]["library"] == 6 and run.data["retest"]["reopened"] == []
    )  # old attacks stay blocked
    assert run.data["retest"]["broken"] == ["INV-R5"]  # the new window breaks the 30-day rule
    assert "record:MN-1110" in run.data["retest"]["mentioned_in"]
    revert = run.data["recommendation"]
    assert revert["changes"][0] == {
        "op": "set_config",
        "file": "refund_service.yaml",
        "key": "REFUND_WINDOW_DAYS",
        "from": 60,
        "to": 30,
    }
    assert (
        revert["approver"] == "EMP-1"
        and "REFUND_WINDOW_DAYS: 30" in (production / "refund_service.yaml").read_text()
    )


def test_the_approver_asks_for_a_modification(tmp_path, world_files, exploits):  # SC-11a
    production = tmp_path / "production"
    shutil.copytree(get_settings().world_dir / "configs", production)
    capped, *rest = (c.model_dump(by_alias=True) for c in REFERENCE)
    capped["rule"]["params"]["applies_to"] = {"order_amount_paid_at_least": "500.00"}
    brain = Brain(LIMIT_PLAN, [exploits["XL-1"]], revised=parse_changes([capped, *rest]))
    flow = Workflow(
        brain.llm, production, world_files.db, tmp_path / "state", fuzz_scenarios=200, secret=b"k" * 32
    )
    run = start_and_sign_off(flow, FLAGSHIP)
    first = run.data["package"]["fingerprint"]
    run = flow.resume(
        run.run_id,
        {"by": "EMP-1", "verdict": "modify", "request": "Exempt orders under ₹500 from the over-refund cap."},
    )
    package = run.data["package"]
    assert run.waiting_for == "approval" and package["revision"] == 2 and package["fingerprint"] != first
    assert package["changes"][1]["rule"]["params"]["applies_to"] == {"order_amount_paid_at_least": "500.00"}
    assert any("reopens risk" in n and "fuzz" in n for n in package["notes"])  # disclosed, not hidden
    assert "SELF_SERVICE_REFUND_MAX: 5000" in (production / "refund_service.yaml").read_text()
