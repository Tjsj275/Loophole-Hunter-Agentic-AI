"""Policy conformance: does the system do what a policy says, clause by clause? (SC-05)

    CONTRADICTED  the configuration disagrees with the clause, or a sandbox attack breaks it
    VERIFIED      the clause's rule held against every attack, or a passing company test checks it
    UNVERIFIED    nothing can check it (for example "refunds should be processed promptly")

The model only says which company test, if any, checks a clause that no business rule covers;
code confirms the test exists and passes before believing it.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from lh.attack.random_attacker import RandomAttacker
from lh.gates.regression import run_enterprise_suite
from lh.knowledge.analysis import find_conflicts
from lh.knowledge.graph import KnowledgeGraph
from lh.llm.client import LLM, Meter
from lh.llm.structured import ask
from lh.sandbox import invariants
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox

SYSTEM = """You review a policy of Voltaro Electronics clause by clause. For each clause listed, say
whether one of the company's automated tests checks what the clause requires, and if so which
one (its exact id from the list). A clause that is too vague to test, such as "should be done
promptly", is not testable. Only name a test whose code really checks the clause."""


class ClauseMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    test: str | None = None
    testable: bool = True
    reason: Annotated[str, Field(max_length=500)] = ""

    @field_validator("ref")
    @classmethod
    def _plain_ref(cls, ref: str) -> str:
        return ref.strip().strip("[]").strip()  # models copy the brackets the clauses are shown in


class Mappings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clauses: list[ClauseMapping]


@dataclass
class ClauseResult:
    ref: str
    status: str
    why: str
    evidence: list[str] = field(default_factory=list)
    text: str = ""  # the clause's own words, so a reader sees what was checked
    attack: list[dict] = field(default_factory=list)  # the sandbox steps that broke it, if any


def conformance(
    document: str,
    domain: str,
    graph: KnowledgeGraph,
    db_path: Path,
    llm: LLM,
    meter: Meter | None = None,
    attacks: int = 200,
) -> tuple[list[ClauseResult], list[str]]:
    clauses = [p for p in graph.library.passages if p.document.doc_id == document and p.section != "0"]
    conflicts = find_conflicts(graph)
    broken = _attack(domain, graph.config_dir, db_path, attacks)
    unmapped, results = [], {}
    for clause in clauses:
        rules = [i for i, inv in invariants.INVARIANTS.items() if clause.ref in inv.source]
        disagree = [c for c in conflicts if clause.node in (c.first, c.second)]
        if disagree:
            results[clause.ref] = ClauseResult(
                clause.ref,
                "CONTRADICTED",
                disagree[0].explanation,
                [f"{c.first} <> {c.second}" for c in disagree],
            )
        elif any(r in broken for r in rules):
            rule = next(r for r in rules if r in broken)
            detail, steps = broken[rule]
            statement = invariants.INVARIANTS[rule].statement
            why = f"a sandbox attack breaks {rule} ({statement.rstrip('.')})"
            results[clause.ref] = ClauseResult(clause.ref, "CONTRADICTED", why, [detail], attack=steps)
        elif rules:
            held = ", ".join(f"{r} ({invariants.INVARIANTS[r].statement.rstrip('.')})" for r in rules)
            why = f"{held} held against {attacks} attacks"
            results[clause.ref] = ClauseResult(clause.ref, "VERIFIED", why)
        else:
            unmapped.append(clause)
    if unmapped:
        tests = run_enterprise_suite(graph.config_dir)
        listed = "\n".join(f"[{c.ref}] {c.text}" for c in unmapped)
        sources = "\n\n".join(f"{name}:\n{code}" for name, code in graph.tests.items())
        prompt = f"## Clauses\n{listed}\n\n## The company's tests\n{sources}"
        for mapping in ask(llm, SYSTEM, prompt, Mappings, meter).clauses:
            test = (mapping.test or "").removeprefix("test:")
            if mapping.ref not in {c.ref for c in unmapped} or mapping.ref in results:
                continue
            if mapping.testable and tests.get(test):
                results[mapping.ref] = ClauseResult(
                    mapping.ref, "VERIFIED", f"checked by {test}, which passes", [test]
                )
            elif mapping.testable and test in tests:
                results[mapping.ref] = ClauseResult(mapping.ref, "CONTRADICTED", f"{test} fails", [test])
            else:
                why = mapping.reason or "no test or business rule checks it"
                results[mapping.ref] = ClauseResult(mapping.ref, "UNVERIFIED", why)
        for clause in unmapped:
            results.setdefault(
                clause.ref, ClauseResult(clause.ref, "UNVERIFIED", "no test or business rule checks it")
            )
    for clause in clauses:
        results[clause.ref].text = clause.text
    flags = [f"{f.path}:{f.line} {f.reason}" for f in graph.library.flags]
    return [results[c.ref] for c in clauses], flags


def _attack(domain: str, config_dir: Path, db_path: Path, attacks: int) -> dict[str, tuple[str, list[dict]]]:
    """Run random attacks against the current configuration: which rules break, how, and by which steps?"""
    broken = {}
    with Sandbox(db_path, config_dir) as box:
        known = invariants.check(box.conn)
        attacker = RandomAttacker(box.conn, domain, seed=1)
        for _ in range(attacks):
            scenario = attacker.next()
            box.reset()
            for violation in run_scenario(box, scenario, known=known).new_violations:
                steps = [s.model_dump(mode="json", exclude_defaults=True) for s in scenario.steps]
                broken.setdefault(violation.invariant, (violation.detail, steps))
    return broken
