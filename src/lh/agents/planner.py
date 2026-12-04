"""The planner: turn a request in plain words into a plan the workflow can run, or ask back.

The model suggests what the request means. Code then checks it against reality: a change must
name a setting that exists, with a value of the right type. Anything unclear becomes a question
to the user instead of a guess (SC-13), and anything outside the company's own material is
declined (SC-14).
"""

from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from lh.core.settings import get_settings
from lh.llm.client import LLM, Meter
from lh.llm.structured import ask
from lh.sandbox.changes import SetConfig, parse_changes

from .context import DOMAINS

SYSTEM = """You plan the work of a controls-testing assistant at Voltaro Electronics. Classify the
request into exactly one intent:
- red_team_change: a concrete configuration change is proposed; find how it could be abused
  before it goes live. Give change_key (the setting's name) and change_value.
- audit: find how the current controls of one area (refund or procurement) can be abused today.
- confirm_report: someone reports a specific way the controls can be beaten; check whether it
  is real. Put the reported behaviour in focus.
- evaluate_fix: someone proposes their own fix; check whether it works and whom it affects.
  Put the proposed fix, word for word, in focus.
- exposure: has this already happened in the past, and what did it cost? Give period_start and
  period_end (default: the last 6 months) and the kinds asked about in categories, from:
  over_refund, limit_split, limit_single, duplicate, chargeback.
- investigate: look into one specific refund; put its id (e.g. RF-123) in subject. Set fix to true
  if the request also asks to propose and prepare a fix.
- conformance: check whether the systems do what one policy says, clause by clause; put the
  policy's id (e.g. RP3 or PP2) in subject.
- clarify: the request is too vague to act on; write the question to ask the user.
- abstain: the request needs information the company's own documents and data cannot provide
  (for example external laws or regulators); explain why in reason.
Never invent a setting. If you are unsure, choose clarify."""


class PlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal[
        "red_team_change", "audit", "confirm_report", "evaluate_fix", "exposure", "investigate",
        "conformance", "clarify", "abstain",
    ]  # fmt: skip
    domain: Literal["refund", "procurement"] | None = None
    change_key: str | None = None
    change_value: int | bool | str | None = None
    effective_date: date | None = None
    question: str | None = None
    focus: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    categories: list[str] = []
    subject: str | None = None
    fix: bool = False
    reason: str = ""


class Plan(BaseModel):
    """A checked plan: what the workflow will actually do."""

    status: Literal["READY", "NEEDS_CLARIFICATION", "ABSTAINED"]
    intent: str
    domain: str | None = None
    proposed: list[dict] = []  # the business change, as change operations
    effective_date: date | None = None
    message: str = ""  # the question to ask, or why it declined
    focus: str | None = None  # the reported weakness, or the proposed fix, in the user's words
    period: tuple[date, date] | None = None
    categories: list[str] = []
    subject: str | None = None  # the refund to investigate, or the policy to check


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
    if draft.intent in ("audit", "confirm_report", "evaluate_fix"):
        if draft.intent != "audit" and not draft.focus:
            return Plan(
                status="NEEDS_CLARIFICATION",
                intent="clarify",
                message="What exactly was reported or proposed?",
            )
        return Plan(status="READY", intent=draft.intent, domain=draft.domain, focus=draft.focus)
    if draft.intent in ("investigate", "conformance"):
        if not draft.subject:
            what = "Which refund (its id)?" if draft.intent == "investigate" else "Which policy?"
            return Plan(status="NEEDS_CLARIFICATION", intent="clarify", message=what)
        intent = "investigate_and_fix" if draft.intent == "investigate" and draft.fix else draft.intent
        return Plan(status="READY", intent=intent, domain=draft.domain, subject=draft.subject.strip())
    if draft.intent == "exposure":
        end = draft.period_end or get_settings().world_now.date()
        start = draft.period_start or end - timedelta(days=184)
        return Plan(status="READY", intent="exposure", domain=draft.domain, period=(start, end),
                    categories=draft.categories)  # fmt: skip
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
