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
from lh.sandbox.changes import Change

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
Templates for refunds: refund_window, original_method_only, cumulative_cap (max_total may be a
literal amount, $CONFIG_KEY or order.amount_paid; on_exceed reject|require_approval; channels;
optional applies_to: order_placed_before / order_placed_on_or_after / order_amount_paid_at_least),
block_if_chargeback_open, require_approval_above, max_count, cooldown.
Templates for purchasing: approval_threshold, aggregate_threshold (group_by [requester_id,
vendor_id], window_days, threshold), forbid_same_actor (include_delegates), distinct_approvers,
duplicate_check (fields, normalize), invoice_within_po.
Policies differ by order date: respect which policy version applies to which orders."""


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
    result = DefenseResult("NO_SAFE_PATCH_FOUND")
    feedback: list[dict] = []
    exploits = tuple(f.scenario for f in findings)
    for _ in range(attempts):
        proposal = ask(llm, SYSTEM, _prompt(brief, findings, proposed, feedback), PatchProposal, meter)
        inputs = GateInputs(tuple(proposal.changes), exploits, proposed, approved, fuzz_scenarios)
        report = run_gates(inputs, db_path)
        result.attempts.append(DefenseAttempt(proposal, report))
        if report.passed:
            result.status = "PASSED"
            break
        feedback.append(
            {
                "your_changes": [c.model_dump(mode="json", by_alias=True) for c in proposal.changes],
                "failed_gates": [
                    {"gate": r.gate, "why": r.summary, "examples": list(r.details[:5])}
                    for r in report.results
                    if not r.passed
                ],
            }
        )
    return result


def _prompt(brief: Brief, findings: list[Attempt], proposed: tuple[Change, ...], feedback: list[dict]) -> str:
    attacks = [
        {
            "title": f.scenario.title,
            "steps": [s.model_dump(mode="json") for s in f.scenario.steps],
            "broke": [f"{v.invariant}: {v.detail}" for v in f.result.new_violations],
        }
        for f in findings
    ]
    change = [c.model_dump(mode="json", by_alias=True) for c in proposed]
    earlier = json.dumps(feedback) if feedback else "none"
    return (
        f"{brief.text}\n\n## Change being introduced (keep it)\n{json.dumps(change)}\n\n"
        f"## Attacks that work\n{json.dumps(attacks)}\n\n"
        f"## Your earlier attempts and why the gates rejected them\n{earlier}"
    )
