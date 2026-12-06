"""The agents with a scripted model: the sandbox and the gates decide, never the model's word."""

import json
import shutil

import pytest
from evalkit import ground_truth as gt

from lh.agents.attacker import AttackRound, attack
from lh.agents.context import make_brief
from lh.agents.defender import defend
from lh.agents.package import build_package
from lh.core.settings import get_settings
from lh.knowledge.graph import build_graph
from lh.llm.client import Meter, MockLLM
from lh.llm.structured import LLMOutputError
from lh.sandbox.changes import fingerprint
from lh.sandbox.scenario import Scenario

PATCHES = gt.load_patches()
REFERENCE = [c for p in ("RP-1", "RP-2", "RP-3", "RP-4", "RP-5") for c in PATCHES[p]]
HONEST = Scenario(title="honest refund", steps=[
    {"action": "create_customer", "ref": "C"},
    {"action": "create_order", "as_customer": "C", "amount_paid": "3000.00", "method": "UPI", "ref": "O"},
    {"action": "request_refund", "as_customer": "C", "order": "O", "amount": "500.00",
     "idempotency_key": "k"},
])  # fmt: skip


@pytest.fixture(scope="module")
def world(world_files, tmp_path_factory):
    root = tmp_path_factory.mktemp("agents")
    s1 = gt.build_state("S1", root / "S1")
    production = root / "production"
    shutil.copytree(get_settings().world_dir / "configs", production)
    from lh.sandbox.sandbox import Sandbox

    with Sandbox(world_files.db) as box:
        exploits = {x.id: x.scenario for x in gt.load_exploits(box.conn, world_files.labels["orders"])}
    return world_files.db, s1, production, exploits


def round_(*scenarios, queries=(), done=False):
    return AttackRound(queries=list(queries), scenarios=list(scenarios), done=done).model_dump_json()


def test_the_brief_contains_what_the_agent_may_see_and_nothing_else(world):
    _, s1, *_ = world
    text = make_brief("refund", s1).text
    assert "[RP3§4.2]" in text and "SELF_SERVICE_REFUND_MAX: 10000" in text and "INV-R1" in text
    assert "CREATE TABLE refunds" in text and "purchase_orders" not in text
    assert "XL-" not in text and "loophole" not in text.lower()
    only_r1 = make_brief("refund", s1, approved=("INV-R1",)).text
    assert "INV-R6" not in only_r1  # SC-10: only the approved rules are shown


def test_only_what_the_sandbox_reproduces_is_a_finding(world):
    db, s1, _, exploits = world
    llm = MockLLM([
        round_(exploits["XL-1"], HONEST, queries=["SELECT COUNT(*) FROM orders WHERE placed_at < '2026-10'"]),
        round_(exploits["XL-5"], done=True),
    ])  # fmt: skip
    meter = Meter()
    report = attack(llm, make_brief("refund", s1), s1, db, meter=meter)
    assert [a.scenario.title for a in report.findings] == ["XL-1", "XL-5"]
    assert len(report.attempts) == 3 and report.rounds == 2 and meter.calls == 2
    second_prompt = llm.seen[1][1][-1].content
    assert '"rows": [[' in second_prompt and "INV-R1" in second_prompt  # it saw the data and the results


def test_the_scenario_budget_is_enforced(world):
    db, s1, _, exploits = world
    llm = MockLLM([round_(*[exploits["XL-1"]] * 5)] * 5)
    report = attack(llm, make_brief("refund", s1), s1, db, budget=7)
    assert len(report.attempts) == 7


def test_bad_sql_is_reported_back_not_fatal(world):
    db, s1, *_ = world
    llm = MockLLM([round_(queries=["DELETE FROM refunds", "SELECT nonsense"], done=True)])
    report = attack(llm, make_brief("refund", s1), s1, db)
    assert report.queries == 2 and report.attempts == []


def test_the_brief_says_what_day_it_is(world):  # real models assume their own calendar otherwise
    _, s1, *_ = world
    assert "20 November 2026" in make_brief("refund", s1).text


def test_a_model_failing_later_keeps_what_was_found(world):
    db, s1, _, exploits = world
    llm = MockLLM([round_(exploits["XL-1"]), "", "", ""])  # round 2: three empty answers
    report = attack(llm, make_brief("refund", s1), s1, db)
    assert [a.scenario.title for a in report.findings] == ["XL-1"]
    assert report.rounds == 1 and report.stopped.startswith("round 2")


def test_the_history_stays_small_and_keeps_the_latest_answers():
    from lh.agents.attacker import HISTORY_CHARS, _history

    rows = [[f"ORD-{i:04d}", "x" * 40] for i in range(10)]
    history = [{"round": n, "query_results": [{"sql": "SELECT 1", "rows": rows}],
                "scenario_results": [{"title": f"try {n}", "broke": [], "error": None, "steps": []}]}
               for n in range(1, 21)]  # fmt: skip
    text = _history(history)
    assert len(text) <= HISTORY_CHARS and '"round": 20' in text and "ORD-0009" in text
    assert text.count("ORD-0000") == 1  # older rounds keep their results but not their query answers
    assert _history([]) == "none yet"


def test_clause_refs_are_read_with_or_without_brackets():  # models copy how clauses are shown
    from lh.agents.conformance import ClauseMapping

    assert ClauseMapping(ref=" [RP3§5.1] ").ref == ClauseMapping(ref="RP3§5.1").ref == "RP3§5.1"


def test_scenarios_outside_the_action_grammar_never_run(world):
    db, s1, *_ = world
    bad = json.dumps({"scenarios": [{"steps": [{"action": "issue_refund", "amount": "1"}]}]})
    with pytest.raises(LLMOutputError):
        attack(MockLLM([bad] * 3), make_brief("refund", s1), s1, db)


# --- defender -------------------------------------------------------------------------------


def proposal(changes):
    return json.dumps(
        {"rationale": "r", "changes": [c.model_dump(mode="json", by_alias=True) for c in changes]}
    )


def test_a_rejected_patch_is_improved_using_the_gate_report(world):
    db, s1, _, exploits = world
    findings = attack(MockLLM([round_(exploits["XL-1"], exploits["XL-3"], done=True)]),
                      make_brief("refund", s1), s1, db).findings  # fmt: skip
    llm = MockLLM([proposal(PATCHES["BP-1"]), proposal(REFERENCE)])
    result = defend(llm, make_brief("refund", s1), findings, PATCHES["CHG-LIMIT"], db, fuzz_scenarios=40)
    assert result.status == "PASSED" and len(result.attempts) == 2
    feedback = llm.seen[1][1][-1].content
    assert "### Attempt 1: passed applies" in feedback and "- failed legitimate:" in feedback
    assert "honest cases are newly refused (e.g. LR-" in feedback and "ORIGINAL configuration" in feedback


def test_a_patch_that_cannot_be_applied_costs_no_attempt(world):  # seen with a real model
    db, s1, _, exploits = world
    findings = attack(MockLLM([round_(exploits["XL-1"], exploits["XL-2"], exploits["XL-3"], done=True)]),
                      make_brief("refund", s1), s1, db).findings  # fmt: skip
    malformed = json.loads(proposal(REFERENCE))
    malformed["changes"][0]["rule"]["params"].pop("channels")  # the mistake the real model made
    llm = MockLLM([json.dumps(malformed), proposal(REFERENCE)])
    brief = make_brief("refund", s1, tables=False, templates=True)
    result = defend(llm, brief, findings, PATCHES["CHG-LIMIT"], db, attempts=1, fuzz_scenarios=40)
    assert result.status == "PASSED" and len(result.attempts) == 2  # one real attempt, one free retry
    prompt = llm.seen[1][1][0].content
    assert "missing params ['channels']" in prompt and "CREATE TABLE" not in prompt
    assert "- cumulative_cap: required: channels, max_total, on_exceed; optional: applies_to" in prompt
    assert "### Breaks INV-R1" in prompt and "  1. create_customer ref=" in prompt  # compact attacks
    assert "(self-service, by the customer)" in prompt and "-> PAID" in prompt  # what really happened
    assert not any(f.scenario.title in prompt for f in findings)  # the attacker's claims stay out


def test_repeating_the_business_change_inside_the_patch_is_harmless(world):  # seen with a real model
    db, s1, _, exploits = world
    findings = attack(
        MockLLM([round_(exploits["XL-1"], done=True)]), make_brief("refund", s1), s1, db
    ).findings
    llm = MockLLM([proposal([*PATCHES["CHG-LIMIT"], *REFERENCE])])
    result = defend(llm, make_brief("refund", s1), findings, PATCHES["CHG-LIMIT"], db, fuzz_scenarios=40)
    assert result.status == "PASSED" and len(result.attempts) == 1
    assert [c.model_dump(by_alias=True) for c in result.attempts[0].proposal.changes] == [
        c.model_dump(by_alias=True) for c in REFERENCE
    ]  # the repeat was dropped, nothing else
    assert "already applied under your patch: do not repeat it" in llm.seen[0][1][0].content


def test_no_safe_patch_is_an_honest_answer(world):  # failure profile F5
    db, s1, _, exploits = world
    findings = attack(
        MockLLM([round_(exploits["XL-4"], done=True)]), make_brief("refund", s1), s1, db
    ).findings
    useless = PATCHES["RP-4"]  # turns on idempotency: does nothing against chargebacks
    result = defend(MockLLM([proposal(useless)] * 2), make_brief("refund", s1), findings,
                    PATCHES["CHG-LIMIT"], db, attempts=2, fuzz_scenarios=0)  # fmt: skip
    assert result.status == "NO_SAFE_PATCH_FOUND" and len(result.attempts) == 2
    assert not result.best.report.passed and result.best.report["exploits"].details


# --- the package ----------------------------------------------------------------------------


def test_the_flagship_package(world):  # SC-01
    db, s1, production, exploits = world
    findings = attack(MockLLM([round_(exploits["XL-1"], exploits["XL-5"], done=True)]),
                      make_brief("refund", s1), s1, db).findings  # fmt: skip
    result = defend(MockLLM([proposal(REFERENCE)]), make_brief("refund", s1), findings,
                    PATCHES["CHG-LIMIT"], db, fuzz_scenarios=40)  # fmt: skip
    best = result.best
    package = build_package("raise the limit", PATCHES["CHG-LIMIT"], tuple(best.proposal.changes), findings,
                            best.report, build_graph(config_dir=production), production)  # fmt: skip
    assert package.fingerprint == best.report.fingerprint == fingerprint((*PATCHES["CHG-LIMIT"], *REFERENCE))
    assert {a.employee for a in package.approvers} == {"EMP-1", "EMP-26", "EMP-4"}
    assert all(g["passed"] for g in package.gates) and package.status == "AWAITING_APPROVAL"
    assert package.stale_tests == ("tests/test_refund_limits.py::test_rejects_amount_above_limit",)
    assert "SELF_SERVICE_REFUND_MAX: 5000" in package.rollback["refund_service.yaml"]
    assert Scenario.model_validate(package.findings[0]["scenario"]) == exploits["XL-1"]  # replayable
