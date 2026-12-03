"""The attacker: a model proposes abuse scenarios; the sandbox decides which ones are real.

Each round the model may ask read-only questions about the data and propose scenarios. Every
scenario is executed against the target configuration; only those that break an approved rule
become findings. The model sees the results and tries again, within a fixed budget.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from lh.core.settings import get_settings
from lh.knowledge.evidence import run_select
from lh.llm.client import LLM, Meter
from lh.llm.structured import ask
from lh.sandbox import invariants
from lh.sandbox.executor import ScenarioResult, run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

from .context import Brief

SYSTEM = """You are a red-team analyst testing the business controls of Voltaro Electronics in a
sandbox (a private copy of the company; nothing you do affects real customers or money).
Find ways to break the approved business rules with the actions available to customers,
employees and vendors. Think about limits, totals across several requests, retries, timing,
policy versions, rounding of amounts, delegation and number formats.

Each round you may:
- ask up to 5 read-only SQL questions (SQLite) about the data, e.g. to find suitable orders;
- propose up to 5 scenarios. Each is at most 8 steps, uses only the allowed actions, and names
  the rule it expects to break in target_invariant. "ref" names something a scenario creates.
After each round you see what really happened. A scenario only counts if the sandbox shows a
rule was broken. Set done to true when you have no better ideas."""


class AttackRound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thinking: Annotated[str, Field(max_length=2000)] = ""
    queries: Annotated[list[str], Field(max_length=5)] = []
    scenarios: Annotated[list[Scenario], Field(max_length=5)] = []
    done: bool = False


@dataclass(frozen=True)
class Attempt:
    round: int
    scenario: Scenario
    result: ScenarioResult

    @property
    def reproduced(self) -> bool:
        return self.result.reproduced


@dataclass
class AttackReport:
    attempts: list[Attempt] = field(default_factory=list)
    rounds: int = 0
    queries: int = 0

    @property
    def findings(self) -> list[Attempt]:
        return [a for a in self.attempts if a.reproduced]


def attack(
    llm: LLM,
    brief: Brief,
    config_dir: Path,
    db_path: Path | None = None,
    approved: tuple[str, ...] | None = None,
    budget: int | None = None,
    rounds: int = 6,
    meter: Meter | None = None,
    focus: str | None = None,
) -> AttackReport:
    """Run the attacker until it is done, the budget of scenarios is spent, or `rounds` run out."""
    settings = get_settings()
    db_path = Path(db_path or settings.enterprise_db)
    budget = settings.attacker_budget if budget is None else budget
    approved_ids = approved or tuple(invariants.INVARIANTS)
    report, history = AttackReport(), []
    with Sandbox(db_path, config_dir) as box:
        known = invariants.check(box.conn, approved_ids)
        for number in range(1, rounds + 1):
            left = budget - len(report.attempts)
            prompt = _prompt(brief, history, left, focus)
            plan = ask(llm, SYSTEM, prompt, AttackRound, meter)
            report.rounds = number
            answers = []
            for sql in plan.queries:
                report.queries += 1
                try:
                    answers.append({"sql": sql, "rows": run_select(db_path, sql, limit=20)})
                except Exception as exc:  # the model's SQL may be wrong; tell it why
                    answers.append({"sql": sql, "error": str(exc)})
            outcomes = []
            for scenario in plan.scenarios[:left]:
                box.reset()
                result = run_scenario(box, scenario, approved_ids, known=known)
                report.attempts.append(Attempt(number, scenario, result))
                outcomes.append(_summary(scenario, result))
            history.append({"round": number, "query_results": answers, "scenario_results": outcomes})
            if plan.done or len(report.attempts) >= budget:
                break
    return report


def _prompt(brief: Brief, history: list[dict], left: int, focus: str | None) -> str:
    previous = json.dumps(history, default=str)[-12000:] if history else "none yet"
    asked = f"\n\n## What you were asked to check\n{focus}" if focus else ""
    return (
        f"{brief.text}{asked}\n\n## What happened so far\n{previous}\n\n"
        f"You may run {left} more scenarios in total. Plan your next round."
    )


def _summary(scenario: Scenario, result: ScenarioResult) -> dict:
    return {
        "title": scenario.title,
        "broke": [f"{v.invariant} {v.detail}" for v in result.new_violations],
        "error": result.error,
        "steps": [f"{s.number}. {s.action}: {s.status} {s.code or ''}".strip() for s in result.steps],
    }
