"""Questions the knowledge graph answers without an LLM: conflicts, gaps and what a change must update."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from lh.core.money import format_inr
from lh.gates.regression import is_stale
from lh.sandbox.changes import Change, SetConfig

from .documents import Passage
from .graph import Impact, KnowledgeGraph, _glossary_terms

_AMOUNT = re.compile(r"₹([\d,]+(?:\.\d{2})?)")
_DAYS = re.compile(r"\b(\d+) days\b")


@dataclass(frozen=True)
class Conflict:
    first: str
    second: str
    explanation: str


@dataclass(frozen=True)
class MustUpdate:
    node: str
    why: str
    new_value: str | None = None


@dataclass(frozen=True)
class ChangeImpact:
    must_update: tuple[MustUpdate, ...]
    review: tuple[Impact, ...]


def find_conflicts(graph: KnowledgeGraph) -> list[Conflict]:
    """Places where the policy, the configuration and the documentation disagree."""
    conflicts = []
    for key in sorted({e.target for e in graph.edges if e.type == "DEFINES"}):
        value = graph.config_value(key)
        policies = [_passage(graph, e.source) for e in graph.find(type="DEFINES", target=key)]
        current = [p for p in policies if p.document.superseded_by is None]
        documents = [_passage(graph, e.target) for e in graph.find(source=key, type="DOCUMENTED_BY")]
        for clause in current:
            stated = _stated(clause, key)
            if value is False:
                conflicts.append(Conflict(key, clause.node, f"{key} is off, but {clause.ref} requires it"))
            elif stated is not None and stated != _number(value):
                conflicts.append(
                    Conflict(key, clause.node, f"config says {value}, {clause.ref} says {stated}")
                )
            for other in documents:
                theirs = _stated(other, key)
                if stated is not None and theirs is not None and theirs != stated:
                    why = f"{other.ref} says {theirs}, {clause.ref} says {stated}"
                    conflicts.append(Conflict(other.node, clause.node, why))
        if value is False:
            conflicts += [
                Conflict(_passage(graph, e.target).node, key, f"{e.target} promises it, but {key} is off")
                for e in graph.find(source=key, type="DOCUMENTED_BY")
                if e.evidence.startswith("glossary")  # the document defines the promise
            ]
    return conflicts


def missing_implementations(graph: KnowledgeGraph) -> list[str]:
    """Current policy clauses the glossary knows, but no config key and no rule implements."""
    missing = []
    for term in _glossary_terms(graph):
        for ref in term["defined_by"]:
            passage = graph.library.get(ref)
            if passage is None or passage.document.superseded_by or term["config_key"]:
                continue
            if not graph.find(type="IMPLEMENTS", target=passage.node):
                missing.append(passage.node)
    return missing


def analyse_changes(graph: KnowledgeGraph, changes: Iterable[Change]) -> ChangeImpact:
    """What a set of config changes touches: what must be updated, and what a human should review."""
    must: dict[str, MustUpdate] = {}
    review: dict[str, Impact] = {}
    for change in changes:
        if not isinstance(change, SetConfig):
            continue
        for impact in graph.impact(f"config:{change.file}#{change.key}"):
            update = _must_update(graph, impact.node, change)
            if update:
                must[impact.node] = update
            else:
                review.setdefault(impact.node, impact)
    return ChangeImpact(tuple(must.values()), tuple(i for n, i in review.items() if n not in must))


def _must_update(graph: KnowledgeGraph, node: str, change: SetConfig) -> MustUpdate | None:
    if type(change.old) is not int:
        return None
    repo = graph.world_dir / "enterprise_repo"
    if node.startswith("test:") and is_stale(node.removeprefix("test:"), [change], repo):
        return MustUpdate(node, f"hard-codes the old value of {change.key} ({change.old})")
    if node.startswith("doc:"):
        passage = _passage(graph, node)
        if _stated(passage, f"config:{change.file}#{change.key}") == change.old:
            return MustUpdate(node, f"states the old value ({change.old})", format_inr(change.new * 100))
    if node.startswith("config:alerts.yaml#"):
        alert = graph.alerts[node.split("#")[1]]
        share = re.search(rf"(\d+)% of {change.key}\b", alert.get("note", ""))
        for field, value in alert.items():
            if share and type(value) is int and value * 100 == change.old * int(share[1]):
                return MustUpdate(
                    node, f"{field} is {share[1]}% of the old value", str(change.new * int(share[1]) // 100)
                )
    return None


def _passage(graph: KnowledgeGraph, node: str) -> Passage:
    return graph.library.get(node.split(":", 1)[1])


def _number(value) -> Decimal | None:
    return Decimal(value) if type(value) is int else None


def _stated(passage: Passage, key: str) -> Decimal | None:
    """The value a passage states for a key: an amount for money keys, a number of days for windows."""
    if key.endswith("_DAYS"):
        match = _DAYS.search(passage.text)
    elif key.endswith(("_MAX", "_THRESHOLD")):
        match = _AMOUNT.search(passage.text)
    else:
        return None
    return Decimal(match[1].replace(",", "")) if match else None
