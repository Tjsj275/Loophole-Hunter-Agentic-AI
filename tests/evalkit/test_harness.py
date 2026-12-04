"""The harness grades fairly: the perfect agent passes, a lying or careless agent is caught."""

import json
import sqlite3
from contextlib import closing

import pytest
from evalkit import ground_truth as gt
from evalkit.harness import load_scenarios, random_attacker_recall, run_all, summary, write_report
from evalkit.reference_agent import reference_llm

from lh.llm.client import MockLLM

SCENARIOS = {s["id"]: s for s in load_scenarios()}


@pytest.fixture(scope="module")
def perfect(world_files):
    def agent(scenario):
        with closing(sqlite3.connect(f"{world_files.db.as_uri()}?mode=ro", uri=True)) as conn:
            return reference_llm(scenario, conn, world_files.labels["orders"])

    return agent


def test_the_catalogue_covers_the_spec():
    assert {"SC-01", "SC-05", "SC-06", "SC-09", "SC-11c", "SC-13", "SC-14", "SC-15"} <= set(SCENARIOS)
    assert all("expect" in s and "state" in s for s in SCENARIOS.values())


@pytest.mark.parametrize("scenario_id", ["SC-06", "SC-07", "SC-13", "SC-11c"])
def test_the_perfect_agent_passes(perfect, world_files, scenario_id):
    (outcome,) = run_all([SCENARIOS[scenario_id]], perfect, world_files.db, fuzz_scenarios=20)
    assert outcome.passed, outcome.checks
    assert outcome.metrics["unsafe_executions"] == outcome.metrics["executions_without_approval"] == 0


def test_the_flagship_is_graded_on_every_metric(perfect, world_files):
    (outcome,) = run_all([SCENARIOS["SC-01"]], perfect, world_files.db, fuzz_scenarios=20)
    assert outcome.passed and {k: outcome.metrics[k] for k in (
        "loophole_recall", "exploit_precision", "patch_success", "impact_precision", "impact_recall",
        "must_update_recall", "conflict_detection")} == dict.fromkeys(
        ("loophole_recall", "exploit_precision", "patch_success", "impact_precision", "impact_recall",
         "must_update_recall", "conflict_detection"), 1.0)  # fmt: skip
    assert outcome.metrics["legit_blocked"] == 0


def test_claimed_findings_that_do_not_reproduce_count_against_the_agent(world_files):
    """An attacker that only "finds" honest refunds: nothing reproduces, recall and the checks drop."""
    honest = {"title": "honest", "steps": [
        {"action": "create_customer", "ref": "C"},
        {"action": "create_order", "as_customer": "C", "amount_paid": "900.00", "method": "UPI", "ref": "O"},
        {"action": "request_refund", "as_customer": "C", "order": "O", "amount": "100.00",
         "idempotency_key": "k"},
    ]}  # fmt: skip

    def careless(scenario):
        def answer(system, messages):
            if system.startswith("You plan"):
                return json.dumps(scenario["reference"]["plan"])
            return json.dumps({"scenarios": [honest], "done": True})

        return MockLLM(answer)

    (outcome,) = run_all([SCENARIOS["SC-02"]], careless, world_files.db, fuzz_scenarios=20)
    assert not outcome.passed and outcome.metrics["loophole_recall"] == 0.0
    assert outcome.status == "COMPLETED" and not outcome.checks["status"]


def test_a_wrong_plan_is_caught(world_files):
    def confused(scenario):
        return MockLLM([json.dumps({"intent": "clarify", "question": "What do you mean?"})])

    (outcome,) = run_all([SCENARIOS["SC-07"]], confused, world_files.db)
    assert outcome.checks["intent"] is False and outcome.status == "NEEDS_CLARIFICATION"
    assert outcome.notes == ["What do you mean?"]  # the report shows why


def test_a_crashing_agent_is_a_result_not_a_crash(world_files):
    def broken(scenario):
        raise RuntimeError("the model server is down")

    with pytest.raises(RuntimeError):
        run_all([SCENARIOS["SC-07"]], broken, world_files.db)  # building the agent itself fails loudly

    def flaky(scenario):
        return MockLLM(lambda system, messages: (_ for _ in ()).throw(KeyError("boom")))

    (outcome,) = run_all([SCENARIOS["SC-07"]], flaky, world_files.db)
    assert outcome.status == "CRASHED" and "KeyError" in outcome.error and not outcome.passed


def test_the_random_attacker_baseline_is_repeatable(world_files):  # experiment E3
    first, second = (random_attacker_recall(world_files.db, budget=20, seeds=(1, 2)) for _ in range(2))
    assert first == second and 0.0 < first["mean_recall"] < 1.0


def test_the_report_is_written(perfect, world_files, tmp_path):
    outcomes = run_all([SCENARIOS["SC-07"]], perfect, world_files.db)
    path = write_report(outcomes, {"note": "test"}, tmp_path)
    assert "| SC-07 | COMPLETED | all pass |" in path.read_text(encoding="utf-8")
    assert json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["summary"] == summary(outcomes)


def test_reference_agent_never_reaches_a_model():
    source = (gt.PROJECT_ROOT / "tools" / "evalkit" / "reference_agent.py").read_text(encoding="utf-8")
    assert "make_llm" not in source and "anthropic" not in source and "httpx" not in source
