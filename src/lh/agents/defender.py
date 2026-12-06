"""The defender: a model proposes a patch from fixed templates; the gates decide if it is safe.

The model may only use the three change operations and the rule templates Voltaro's rule engine
already has. Every proposal runs through all six gates. If it fails, the model sees exactly which
gate failed and why, and tries again. After a few attempts it gives up honestly.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from lh.gates.runner import GateInputs, GateReport, run_gates
from lh.llm.client import LLM, Meter
from lh.llm.structured import ask
from lh.sandbox.changes import Change, SetConfig

from .attacker import Attempt
from .context import Brief

SYSTEM = """You are a controls engineer at Voltaro Electronics. Attacks that really work in a sandbox
are listed below. Propose the smallest set of configuration changes that blocks all of them
without refusing any legitimate customer, employee or vendor.

You can only:
- set_config: change one existing setting (give its current value in "from");
- add_rule: add a rule built from an existing template (see the rules files for examples;
  "implements" must cite the policy clauses it enforces);
- modify_rule: change parameters of an existing rule.
Use only the rule templates listed below, with exactly their parameters. Values: amounts in rupees
as strings ("5000.00"), or a setting written with a $ ("$SELF_SERVICE_REFUND_MAX"); max_total may
also be the plain text order.amount_paid (no $: it is not a setting); channels is a list of
self_service and/or assisted; on_exceed is reject or require_approval; scope is order or customer;
applies_to may hold order_placed_before, order_placed_on_or_after (dates) and
order_amount_paid_at_least; group_by is a list such as [requester_id, vendor_id].
Policies differ by order date: respect which policy version applies to which orders.
Never send a patch identical to an earlier attempt: change what the failed gates point at."""


TRANSLATE = """You turn a fix that a person at Voltaro Electronics proposed in words into exactly the
configuration changes it describes. Do not improve it, do not add anything, do not leave anything
out: it will be tested as proposed. Use only set_config, add_rule and modify_rule with the existing
rule templates (see the rules files for examples)."""


REVISE = """An approver at Voltaro Electronics asked for a change to a proposed patch. Apply exactly
the modification they asked for to the patch below, and nothing else. It will be tested again
and the approver will see the result, including any risk the modification reopens."""


class PatchProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rationale: Annotated[str, Field(max_length=3000)]
    changes: Annotated[list[Change], Field(min_length=1, max_length=8)]


@dataclass(frozen=True)
class DefenseAttempt:
    proposal: PatchProposal
    report: GateReport


@dataclass
class DefenseResult:
    status: str  # PASSED | NO_SAFE_PATCH_FOUND
    attempts: list[DefenseAttempt] = field(default_factory=list)

    @property
    def best(self) -> DefenseAttempt | None:
        """The passing attempt, or the one that passed the most gates."""
        if not self.attempts:
            return None
        return max(self.attempts, key=lambda a: (a.report.passed, sum(r.passed for r in a.report.results)))


def defend(
    llm: LLM,
    brief: Brief,
    findings: list[Attempt],
    proposed: tuple[Change, ...] = (),
    db_path: Path | None = None,
    approved: tuple[str, ...] | None = None,
    attempts: int = 3,
    meter: Meter | None = None,
    fuzz_scenarios: int = 200,
) -> DefenseResult:
    """Up to `attempts` real tries; a patch that cannot even be applied gets one of two free retries."""
    result = DefenseResult("NO_SAFE_PATCH_FOUND")
    # numbered, not titled: an attacker's title is a claim, only the recorded steps are evidence
    exploits = tuple(
        f.scenario.model_copy(update={"title": f"attack {n}"}) for n, f in enumerate(findings, 1)
    )
    real = 0
    for _ in range(attempts + 2):
        prompt = _prompt(brief, findings, proposed, result.attempts)
        proposal = _without_the_change(ask(llm, SYSTEM, prompt, PatchProposal, meter), proposed)
        inputs = GateInputs(tuple(proposal.changes), exploits, proposed, approved, fuzz_scenarios)
        report = run_gates(inputs, db_path)
        result.attempts.append(DefenseAttempt(proposal, report))
        if report.passed:
            result.status = "PASSED"
            break
        malformed = not report.results[0].passed and report.results[0].gate == "applies"
        real += not malformed
        if real == attempts:
            break
    return result


def _without_the_change(proposal: PatchProposal, proposed: tuple[Change, ...]) -> PatchProposal:
    """Models often repeat the business change inside the patch; it is already applied, so drop it."""
    kept = [c for c in proposal.changes if not any(_same_setting(c, p) for p in proposed)]
    return proposal.model_copy(update={"changes": kept}) if kept else proposal


def _same_setting(change: Change, other: Change) -> bool:
    if not (isinstance(change, SetConfig) and isinstance(other, SetConfig)):
        return False
    return (change.file, change.key, change.new) == (other.file, other.key, other.new)


EXAMPLES_PER_KIND = 1  # attacks shown per kind of breach; every attack is still tested by the gates


def _prompt(
    brief: Brief, findings: list[Attempt], proposed: tuple[Change, ...], earlier: list[DefenseAttempt]
) -> str:
    change = json.dumps([c.model_dump(mode="json", by_alias=True) for c in proposed], ensure_ascii=False)
    return (
        f"{brief.text}\n\n## The business change (already applied under your patch: do not repeat it)\n"
        f"{change}\n\n"
        f"## Attacks that work\n{_attacks(findings)}\n\n"
        "## Your earlier attempts (each one was applied to the ORIGINAL configuration, not on top of\n"
        "the one before: always send the complete patch, and keep what worked)\n"
        f"{_history(earlier)}"
    )


def _history(earlier: list[DefenseAttempt]) -> str:
    """Every attempt with the gates it passed; examples of what went wrong only for the latest one."""
    if not earlier:
        return "none"
    blocks = []
    for n, attempt in enumerate(earlier, 1):
        results = attempt.report.results
        passed = [r.gate for r in results if r.passed]
        lines = [f"### Attempt {n}: passed {', '.join(passed) or 'nothing'}"]
        lines += [
            f"- failed {r.gate}: {r.summary}"
            + (f" (e.g. {'; '.join(r.details[:3])})" if n == len(earlier) and r.details else "")
            for r in results
            if not r.passed
        ]
        changes = [c.model_dump(mode="json", by_alias=True) for c in attempt.proposal.changes]
        lines.append(f"changes: {json.dumps(changes, ensure_ascii=False)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _attacks(findings: list[Attempt]) -> str:
    """Only what the sandbox recorded: the attacks grouped by the rules they break, numbered, with the
    outcome of every step. The attacker's titles and hypotheses are left out: they may be wrong."""
    kinds: dict[tuple[str, ...], list[int]] = {}
    for n, f in enumerate(findings, 1):
        kinds.setdefault(tuple(sorted({v.invariant for v in f.result.new_violations})), []).append(n)
    blocks = []
    for broke, numbers in kinds.items():
        lines = [f"### Breaks {', '.join(broke)}: attacks {', '.join(map(str, numbers))}"]
        for n in numbers[:EXAMPLES_PER_KIND]:
            f = findings[n - 1]
            recorded = "; ".join(v.detail for v in f.result.new_violations)
            lines.append(f"attack {n}, what the sandbox recorded: {recorded}")
            lines += [
                f"  {r.number}. {_step(step)} -> {_outcome(r)}"
                for step, r in zip(f.scenario.steps, f.result.steps, strict=False)
            ]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _step(step) -> str:
    fields = step.model_dump(mode="json", exclude_none=True)
    action = fields.pop("action")
    who = " (self-service, by the customer)" if action == "request_refund" else ""
    return f"{action}{who} " + ", ".join(f"{k}={v}" for k, v in fields.items())


def _outcome(result) -> str:
    code = f" {result.code}" if result.code else ""
    return f"{result.status}{code}{' (no effect)' if result.status in ('REJECTED', 'INVALID') else ''}"
