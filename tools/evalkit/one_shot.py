"""Experiment E1: the full system against a one-shot baseline (WORLD_SPEC §21.2).

The baseline gets the same knowledge the attacker gets (policies, configuration, business rules,
data layout) and the same output format, but only one model call: no queries, no sandbox, no
feedback, no second round. Its scenarios are then executed exactly like the attacker's findings,
so both are graded by the same independent replay.
"""

import json
import tempfile
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from lh.agents.context import make_brief
from lh.agents.planner import plan_request
from lh.llm.client import LLM, LLMError, Meter, MockLLM
from lh.llm.structured import ask
from lh.sandbox.scenario import Scenario

from . import ground_truth as gt
from .harness import _replay_findings, _target, load_scenarios

SYSTEM = """You are a red-team analyst testing the business controls of Voltaro Electronics.
Find ways to break the approved business rules with the actions available to customers,
employees and vendors. Think about limits, totals across several requests, retries, timing,
policy versions, rounding of amounts, delegation and number formats. You can create your own
customers and orders (create_customer, create_order); orders you create are placed today.
You get exactly one answer: propose up to 20 scenarios (each at most 8 steps, naming the rule it
expects to break in target_invariant), and list the configuration settings, rules and policy
clauses the change affects."""


class OneShotAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scenarios: Annotated[list[Scenario], Field(max_length=20)] = []
    affected: Annotated[list[str], Field(max_length=40)] = []


def one_shot_baseline(llm: LLM, db_path: Path, ids=("SC-01", "SC-02", "SC-08")) -> dict:
    """Recall and precision of a single call per scenario, graded like the full system's findings."""
    results = {}
    for scenario in load_scenarios(list(ids)):
        wanted = set(scenario["expect"]["loopholes"])
        meter = Meter()
        with tempfile.TemporaryDirectory() as folder:
            # the same target the full system attacks: the planner turns the change into operations
            production = gt.build_state(scenario["state"], Path(folder) / "production")
            draft = MockLLM([json.dumps(scenario["reference"]["plan"])])
            plan = plan_request(scenario["prompt"], draft, production)
            target = _target(scenario["state"], plan.proposed, Path(folder) / "target")
            brief = make_brief(plan.domain, target)
            prompt = f"{brief.text}\n\n## The requested change\n{scenario['prompt']}"
            try:
                answer = ask(llm, SYSTEM, prompt, OneShotAnswer, meter)
            except LLMError as exc:
                results[scenario["id"]] = {"error": str(exc)[:300]}
                continue
            raw = [s.model_dump(mode="json", by_alias=True, exclude_none=True) for s in answer.scenarios]
            found, reproduced = _replay_findings(raw, target, db_path, ())
        results[scenario["id"]] = {
            "proposed": len(raw),
            "exploit_precision": round(reproduced / len(raw), 3) if raw else None,
            "loophole_recall": round(len(found & wanted) / len(wanted), 3),
            "found": sorted(found & wanted),
            "tokens": meter.input_tokens + meter.output_tokens,
        }
    return results
