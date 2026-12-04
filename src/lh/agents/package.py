"""The approval package: everything a human needs to say yes or no, put together by code.

Nothing here is written by a model. It collects the reproduced findings, the patch and its gate
report, the impact analysis, the conflicts, who must approve what (CM1 §2) and the exact old file
contents for rollback, all bound together by one fingerprint.
"""

import uuid
from dataclasses import dataclass, field
from pathlib import Path

from lh.control.approvals import APPROVERS, required_role
from lh.core.vocab import ExecutionStatus
from lh.gates.runner import GateReport
from lh.knowledge.analysis import analyse_changes, find_conflicts
from lh.knowledge.graph import KnowledgeGraph
from lh.sandbox.changes import Change, fingerprint

from .attacker import Attempt


@dataclass(frozen=True)
class Approver:
    employee: str
    role: str
    approves: tuple[str, ...]  # what they sign off
    reason: str  # the policy clause


@dataclass
class ChangePackage:
    package_id: str
    request: str
    changes: tuple[Change, ...]  # the business change followed by the patch: exactly what gets applied
    fingerprint: str
    findings: list[dict]
    gates: list[dict]
    stale_tests: tuple[str, ...]
    must_update: list[dict]
    review: list[dict]
    conflicts: list[dict]
    approvers: list[Approver]
    rollback: dict[str, str]  # file -> its content before the change
    status: ExecutionStatus = ExecutionStatus.AWAITING_APPROVAL
    revision: int = 1
    notes: list[str] = field(default_factory=list)


def build_package(
    request: str,
    proposed: tuple[Change, ...],
    patch: tuple[Change, ...],
    findings: list[Attempt],
    report: GateReport,
    graph: KnowledgeGraph,
    production_dir: Path,
) -> ChangePackage:
    changes = (*proposed, *patch)
    impact = analyse_changes(graph, proposed or patch)  # what the business change touches (§18.4)
    owners = {p.node: p.document.owner for p in graph.library.passages}
    return ChangePackage(
        package_id=f"PKG-{uuid.uuid4().hex[:8].upper()}",
        request=request,
        changes=changes,
        fingerprint=fingerprint(changes),
        findings=[
            {
                "title": f.scenario.title,
                "violations": [f"{v.invariant}: {v.detail}" for v in f.result.new_violations],
                "scenario": f.scenario.model_dump(mode="json"),  # replayable by anyone
                "trace": [
                    f"{s.number}. {s.action} -> {s.status} {s.code or ''}".strip() for s in f.result.steps
                ],
            }
            for f in findings
        ],
        gates=[{"gate": r.gate, "passed": r.passed, "summary": r.summary} for r in report.results],
        stale_tests=report.stale_tests,
        must_update=[{"node": m.node, "why": m.why, "new_value": m.new_value} for m in impact.must_update],
        review=[{"node": i.node, "path": " ".join(i.path)} for i in impact.review],
        conflicts=[{"between": [c.first, c.second], "why": c.explanation} for c in find_conflicts(graph)],
        approvers=_approvers(changes, [m.node for m in impact.must_update], owners),
        rollback={c.file: (production_dir / c.file).read_text(encoding="utf-8") for c in changes},
    )


def _approvers(changes, must_update: list[str], owners: dict[str, str]) -> list[Approver]:
    """CM1 §2.1-2.4: configuration by the business owner; tests and alerts by the engineering owner;
    documents by their owner."""
    wanted: dict[str, list[str]] = {}
    for change in changes:
        wanted.setdefault(required_role(change.file), []).append(change.file)
    for node in must_update:
        if node.startswith(("test:", "config:alerts.yaml")):
            wanted.setdefault("eng_owner_refund_service", []).append(node)
        elif node in owners:
            role = next(r for r, e in APPROVERS.items() if e == owners[node])
            wanted.setdefault(role, []).append(node)
    reasons = {
        "finance_controller": "CM1§2.1",
        "head_of_procurement": "CM1§2.2",
        "eng_owner_refund_service": "CM1§2.3",
        "eng_owner_procurement_service": "CM1§2.3",
        "support_lead": "CM1§2.4",
    }
    return [Approver(APPROVERS[r], r, tuple(dict.fromkeys(items)), reasons[r]) for r, items in wanted.items()]
