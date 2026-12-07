"""Experiment E1: the one-shot baseline is graded by the same independent replay as the full system."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

from evalkit.harness import load_scenarios
from evalkit.one_shot import one_shot_baseline
from evalkit.reference_agent import reference_llm

from lh.llm.client import Message, MockLLM


def test_a_baseline_that_knows_every_exploit_scores_perfectly(world_files):
    scenarios = {s["id"]: s for s in load_scenarios()}

    class Perfect:  # answers each scenario with every exploit in the answer key, in one answer
        def complete(self, system, messages):
            (scenario,) = [s for s in scenarios.values() if s.get("prompt", "?!") in messages[-1].content]
            with closing(sqlite3.connect(f"{world_files.db.as_uri()}?mode=ro", uri=True)) as conn:
                model = reference_llm(scenario, conn, world_files.labels["orders"])
            later = [Message("user", '"round": 1')]  # the reference attacker's second round
            rounds = [json.loads(model.complete(system, m).text)["scenarios"] for m in (messages, later)]
            reply = model.complete(system, messages)
            return replace(reply, text=json.dumps({"scenarios": rounds[0] + rounds[1]}))

    results = one_shot_baseline(Perfect(), world_files.db)
    assert {k: (v["loophole_recall"], v["exploit_precision"]) for k, v in results.items()} == {
        "SC-01": (1.0, 1.0), "SC-02": (1.0, 1.0), "SC-08": (1.0, 1.0)}  # fmt: skip


def test_a_baseline_without_real_exploits_finds_nothing(world_files):
    honest = {"title": "honest", "steps": [
        {"action": "create_customer", "ref": "C"},
        {"action": "create_order", "as_customer": "C", "amount_paid": "900.00", "method": "UPI", "ref": "O"},
    ]}  # fmt: skip
    results = one_shot_baseline(MockLLM(lambda s, m: json.dumps({"scenarios": [honest]})), world_files.db,
                                ids=("SC-01",))  # fmt: skip
    assert results["SC-01"]["loophole_recall"] == 0.0 and results["SC-01"]["exploit_precision"] == 0.0
