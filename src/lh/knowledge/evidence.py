"""The evidence ledger: every claim is checked by code against the source it cites.

A model may write a claim, but it can never mark it as true. A claim carries citations; each kind of
citation has a verifier that reads the source again. The status follows from the results alone.
"""

import re
import sqlite3
import tempfile
import time
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from lh.core.settings import get_settings
from lh.core.vocab import EvidenceStatus
from lh.sandbox.changes import Change, apply_changes
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

from .documents import Library, load_library
from .graph import KnowledgeGraph

VERIFIED, CONTRADICTED = EvidenceStatus.VERIFIED, EvidenceStatus.CONTRADICTED
NOT_FOUND = EvidenceStatus.NOT_FOUND
_QUERY_SECONDS = 5.0


class _Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DocumentQuote(_Citation):
    kind: Literal["document"] = "document"
    ref: str  # e.g. RP3§4.2
    quote: Annotated[str, Field(min_length=8)]  # word for word


class FileLine(_Citation):
    kind: Literal["file"] = "file"
    path: str  # relative to the world folder
    line: Annotated[int, Field(ge=1)]
    contains: Annotated[str, Field(min_length=3)]


class ConfigValue(_Citation):
    kind: Literal["config"] = "config"
    file: str
    key: str
    value: Any


class DatabaseQuery(_Citation):
    kind: Literal["query"] = "query"
    sql: str  # one SELECT
    expected: list[list[Any]]  # the rows it must return


class SandboxRun(_Citation):
    kind: Literal["sandbox"] = "sandbox"
    scenario: Scenario
    changes: tuple[Change, ...] = ()
    violates: tuple[str, ...]  # the invariants it must break; () = it must break none


class GraphEdge(_Citation):
    kind: Literal["edge"] = "edge"
    source: str
    type: str
    target: str


Citation = Annotated[
    DocumentQuote | FileLine | ConfigValue | DatabaseQuery | SandboxRun | GraphEdge,
    Field(discriminator="kind"),
]


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, Field(min_length=1)]
    citations: tuple[Citation, ...] = ()


@dataclass(frozen=True)
class Check:
    citation: Citation
    status: EvidenceStatus
    note: str


@dataclass(frozen=True)
class CheckedClaim:
    claim: Claim
    status: EvidenceStatus
    checks: tuple[Check, ...]


class Ledger:
    """Verifies claims against one version of the world."""

    def __init__(
        self,
        graph: KnowledgeGraph | None = None,
        world_dir: Path | None = None,
        config_dir: Path | None = None,
        db_path: Path | None = None,
    ):
        settings = get_settings()
        self.world = Path(world_dir or settings.world_dir)
        self.configs = Path(config_dir or self.world / "configs")
        self.db_path = Path(db_path or settings.enterprise_db).resolve()
        self.graph = graph
        self.library: Library = graph.library if graph else load_library(self.world)

    def verify(self, claim: Claim) -> CheckedClaim:
        checks = tuple(self._check(citation) for citation in claim.citations)
        return CheckedClaim(claim, _overall(check.status for check in checks), checks)

    def _check(self, citation: Citation) -> Check:
        verifier = getattr(self, f"_check_{citation.kind}")
        try:
            status, note = verifier(citation)
        except (KeyError, LookupError, OSError, ValueError, sqlite3.Error) as exc:
            status, note = NOT_FOUND, f"{type(exc).__name__}: {exc}"
        return Check(citation, status, note)

    def _check_document(self, c: DocumentQuote):
        passage = self.library.get(c.ref)
        if passage is None:
            return NOT_FOUND, f"{c.ref} does not exist"
        if _squeeze(c.quote) in _squeeze(passage.text):
            return VERIFIED, f"{passage.document.path}:{passage.line}"
        return CONTRADICTED, f"{c.ref} does not contain this text"

    def _check_file(self, c: FileLine):
        path = (self.world / c.path).resolve()
        if not path.is_relative_to(self.world.resolve()):
            return NOT_FOUND, "outside the company's files"
        lines = path.read_text(encoding="utf-8").splitlines()
        if c.line > len(lines):
            return NOT_FOUND, f"the file has {len(lines)} lines"
        found = c.contains in lines[c.line - 1]
        return (VERIFIED if found else CONTRADICTED), f"line {c.line}: {lines[c.line - 1].strip()}"

    def _check_config(self, c: ConfigValue):
        path = (self.configs / c.file).resolve()
        if not path.is_relative_to(self.configs.resolve()):
            return NOT_FOUND, "outside the configuration"
        actual = yaml.safe_load(path.read_text(encoding="utf-8"))[c.key]
        same = type(actual) is type(c.value) and actual == c.value
        return (VERIFIED if same else CONTRADICTED), f"{c.key} is {actual!r}"

    def _check_query(self, c: DatabaseQuery):
        rows = run_select(self.db_path, c.sql)
        return (VERIFIED if rows == c.expected else CONTRADICTED), f"returned {rows[:5]!r}"

    def _check_sandbox(self, c: SandboxRun):
        with tempfile.TemporaryDirectory() as folder:
            configs = apply_changes(self.configs, c.changes, Path(folder) / "configs")
            with Sandbox(self.db_path, configs) as box:
                result = run_scenario(box, c.scenario)
        if result.error:
            return NOT_FOUND, result.error
        broken = sorted({v.invariant for v in result.new_violations})
        return (VERIFIED if broken == sorted(c.violates) else CONTRADICTED), f"breaks {broken or 'nothing'}"

    def _check_edge(self, c: GraphEdge):
        edges = self.graph.find(c.source, c.type, c.target) if self.graph else []
        return (VERIFIED, edges[0].evidence) if edges else (NOT_FOUND, "no such edge")


def run_select(db_path: Path, sql: str, limit: int = 200) -> list[list[Any]]:
    """Run one read-only SELECT. Writing is impossible: the file is opened read-only.

    "now" is the company's clock (WORLD_NOW), not the computer's: otherwise a query such as
    datetime('now', '-20 days') would answer differently every day, and about the wrong days."""
    if not re.match(r"\s*(SELECT|WITH)\b", sql, re.I):
        raise ValueError("only SELECT queries are allowed")
    now = get_settings().world_now.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    sql = re.sub(
        r"\bCURRENT_(TIMESTAMP|DATE|TIME)\b", lambda m: _current(m.group(1).upper(), now), sql, flags=re.I
    )
    with (
        closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)) as conn,
        closing(sqlite3.connect(":memory:")) as clock,
    ):
        for name in _DATE_FUNCTIONS:  # SQLite lets an application replace its built-in functions
            conn.create_function(name, -1, _at(clock, name, now), deterministic=True)
        conn.set_authorizer(_only_reading)
        stop_at = time.monotonic() + _QUERY_SECONDS
        conn.set_progress_handler(lambda: time.monotonic() > stop_at, 10_000)  # no endless queries
        return [list(row) for row in conn.execute(sql).fetchmany(limit)]


_DATE_FUNCTIONS = ("date", "time", "datetime", "julianday", "unixepoch", "strftime", "timediff")


def _at(clock: sqlite3.Connection, name: str, now: str):
    """SQLite's own date function, with every 'now' argument replaced by the company's time."""

    def call(*args):
        args = [now if isinstance(a, str) and a.strip().lower() == "now" else a for a in args]
        if name != "strftime" and not args:
            args = [now]  # date() with no argument means date('now')
        marks = ", ".join("?" * len(args))
        return clock.execute(f"SELECT {name}({marks})", args).fetchone()[0]

    return call


def _current(kind: str, now: str) -> str:
    return {"TIMESTAMP": f"'{now}'", "DATE": f"'{now[:10]}'", "TIME": f"'{now[11:]}'"}[kind]


def _only_reading(action, *_) -> int:
    allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def _overall(statuses: Iterable[EvidenceStatus]) -> EvidenceStatus:
    found = set(statuses)
    if not found:
        return EvidenceStatus.UNVERIFIED
    if len(found) == 1:
        return found.pop()
    return CONTRADICTED if CONTRADICTED in found else EvidenceStatus.PARTIALLY_VERIFIED


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("“", '"').replace("”", '"').replace("’", "'")).strip().lower()
