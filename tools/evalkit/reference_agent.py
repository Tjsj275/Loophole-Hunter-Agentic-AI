"""A perfect agent that reads the answer key: the upper bound, and a check that the harness works.

If the harness gives this agent anything below full marks, the harness (or the world) is wrong,
not the agent. Real runs use a real model instead; this one is never shown to a model.
"""

import json

from lh.llm.client import MockLLM

from . import ground_truth as gt


def reference_llm(scenario: dict, conn, orders: dict) -> MockLLM:
    reference = scenario.get("reference", {})
    patches = gt.load_patches()
    cases = {c.id: c.scenario for c in gt.load_exploits(conn, orders)}
    cases |= {c.id: c.scenario for c in gt.load_negative_controls(conn, orders)}

    def changes(ids):
        return [c.model_dump(mode="json", by_alias=True) for p in ids for c in patches[p]]

    def answer(system: str, messages) -> str:
        if system.startswith("You plan"):
            return json.dumps(reference["plan"])
        if system.startswith("You are a red-team"):
            attacks = [cases[x].model_dump(mode="json") for x in reference.get("exploits", [])]
            return (
                json.dumps({"scenarios": attacks[:5], "done": len(attacks) <= 5})
                if not _asked_before(messages)
                else json.dumps({"scenarios": attacks[5:10], "done": True})
            )
        if system.startswith("You review a policy"):
            return json.dumps({"clauses": reference.get("mapping", [])})
        if system.startswith("You turn a fix"):
            return json.dumps({"rationale": "as proposed", "changes": changes([reference["their_fix"]])})
        if system.startswith("An approver"):
            revised = changes(reference["patch"])
            revised[0]["rule"]["params"]["applies_to"] = {"order_amount_paid_at_least": "500.00"}
            return json.dumps({"rationale": "as asked", "changes": revised})
        return json.dumps({"rationale": "the reference patches", "changes": changes(reference["patch"])})

    return MockLLM(answer)


def _asked_before(messages) -> bool:
    """The attacker's second round: the prompt already contains the results of the first."""
    return '"round": 1' in messages[0].content
