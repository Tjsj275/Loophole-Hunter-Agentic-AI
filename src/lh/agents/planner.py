"""The planner: turn a request in plain words into a plan the workflow can run, or ask back.

The model suggests what the request means. Code then checks it against reality: a change must
name a setting that exists, with a value of the right type. Anything unclear becomes a question
to the user instead of a guess (SC-13), and anything outside the company's own material is
declined (SC-14).
"""

from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from lh.llm.client import LLM, Meter
from lh.llm.structured import ask
from lh.sandbox.changes import SetConfig, parse_changes

from .context import DOMAINS

SYSTEM = """You plan the work of a controls-testing assistant at Voltaro Electronics. Classify the
request into exactly one intent:
- red_team_change: a concrete configuration change is proposed; find how it could be abused
  before it goes live. Give change_key (the setting's name) and change_value.
- audit: find how the current controls of one area (refund or procurement) can be abused today.
- clarify: the request is too vague to act on; write the question to ask the user.
- abstain: the request needs information the company's own documents and data cannot provide
  (for example external laws or regulators); explain why in reason.
Never invent a setting. If you are unsure, choose clarify."""


class PlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["red_team_change", "audit", "clarify", "abstain"]
    domain: Literal["refund", "procurement"] | None = None
    change_key: str | None = None
    change_value: int | bool | str | None = None
    effective_date: date | None = None
    question: str | None = None
    reason: str = ""


class Plan(BaseModel):
    """A checked plan: what the workflow will actually do."""

    status: Literal["READY", "NEEDS_CLARIFICATION", "ABSTAINED"]
    intent: str
    domain: str | None = None
    proposed: list[dict] = []  # the business change, as change operations
    effective_date: date | None = None
    message: str = ""  # the question to ask, or why it declined


def plan_request(request: str, llm: LLM, production: Path, meter: Meter | None = None) -> Plan:
    configs = {
        name: _settings(production / name) for spec in DOMAINS.values() for name in spec["configs"][:1]
    }
    known = "\n".join(f"{name}: {values}" for name, values in configs.items())
    draft = ask(llm, SYSTEM, f"Current settings:\n{known}\n\nRequest:\n{request}", PlanDraft, meter)
    if draft.intent == "abstain":
        return Plan(status="ABSTAINED", intent="abstain", message=draft.reason)
    if draft.intent == "clarify" or draft.domain is None:
        question = (
            draft.question or "Which area should I look at (refunds or procurement), and what is changing?"
        )
        return Plan(status="NEEDS_CLARIFICATION", intent="clarify", message=question)
    if draft.intent == "audit":
        return Plan(status="READY", intent="audit", domain=draft.domain)
    return _checked_change(draft, configs)


def _checked_change(draft: PlanDraft, configs: dict[str, dict]) -> Plan:
    file = DOMAINS[draft.domain]["configs"][0]
    current = configs[file]
    if draft.change_key not in current:
        keys = ", ".join(current)
        question = f"I could not find a setting called {draft.change_key!r}. Which of these: {keys}?"
        return Plan(status="NEEDS_CLARIFICATION", intent="clarify", message=question)
    old, new = current[draft.change_key], draft.change_value
    if type(old) is int and type(new) is str and new.isdigit():
        new = int(new)
    if type(new) is not type(old) or new == old:
        question = f"{draft.change_key} is {old!r} now. What exact new value do you mean?"
        return Plan(status="NEEDS_CLARIFICATION", intent="clarify", message=question)
    change = {"op": "set_config", "file": file, "key": draft.change_key, "from": old, "to": new}
    (parsed,) = parse_changes([change])  # validates the operation itself
    assert isinstance(parsed, SetConfig)
    return Plan(status="READY", intent="red_team_change", domain=draft.domain, proposed=[change],
                effective_date=draft.effective_date)  # fmt: skip


def _settings(path: Path) -> dict:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if k.isupper() and k != "RULES_FILE"}
