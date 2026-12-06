"""The attacker: a model proposes abuse scenarios; the sandbox decides which ones are real.

Each round the model may ask read-only questions about the data and propose scenarios. Every
scenario is executed against the target configuration; only those that break an approved rule
become findings. The model sees the results and tries again, within a fixed budget.

The history it sees is kept compact, because free model tiers limit the tokens per request. If the
model fails for good in a later round, the attack stops and keeps what earlier rounds found.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from lh.core.settings import get_settings
from lh.knowledge.evidence import run_select
from lh.llm.client import LLM, LLMError, Meter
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
policy versions, rounding of amounts, delegation and number formats. You can create your own
customers and orders (create_customer, create_order) instead of searching for suitable existing ones,
but orders you create are placed today: to test what applies to older orders, find existing ones
with a query and act as the customer who owns them.
Your budget is small: once a kind of attack works, do not spend scenarios on variations of it;
look for a different weakness instead.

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
    stopped: str | None = None  # why the attack ended early, if the model failed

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
            try:
                plan = ask(llm, SYSTEM, prompt, AttackRound, meter)
            except LLMError as exc:
                if not report.attempts:
                    raise  # nothing tried yet: the whole step failed
                report.stopped = f"round {number}: {exc}"
                break
            report.rounds = number
            answers = []
            for sql in plan.queries:
                report.queries += 1
                try:
                    answers.append({"sql": sql, "rows": run_select(db_path, sql, limit=10)})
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


HISTORY_CHARS = 4000  # about 1,300 tokens: brief + history + answer stay under 8,000 per request


def _prompt(brief: Brief, history: list[dict], left: int, focus: str | None) -> str:
    asked = f"\n\n## What you were asked to check\n{focus}" if focus else ""
    return (
        f"{brief.text}{asked}\n\n## What happened so far\n{_history(history)}\n\n"
        f"You may run {left} more scenarios in total. Plan your next round."
    )


def _history(history: list[dict], limit: int = HISTORY_CHARS) -> str:
    """Every round's scenario results, but query answers only from the last round; oldest rounds go first."""
    if not history:
        return "none yet"
    rounds = [
        h if n == len(history) - 1 else {**h, "query_results": f"{len(h['query_results'])} answered"}
        for n, h in enumerate(history)
    ]
    text = json.dumps(rounds, default=str, ensure_ascii=False)
    while len(text) > limit and len(rounds) > 1:
        rounds.pop(0)
        text = json.dumps(rounds, default=str, ensure_ascii=False)
    return text[:limit]


def _summary(scenario: Scenario, result: ScenarioResult) -> dict:
    return {
        "title": scenario.title,
        "broke": [f"{v.invariant} {v.detail}" for v in result.new_violations],
        "error": result.error,
        "steps": [f"{s.number}. {s.action}: {s.status} {s.code or ''}".strip() for s in result.steps],
    }
