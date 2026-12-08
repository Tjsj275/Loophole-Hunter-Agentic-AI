"""A claim is only as good as its citations, and the citations are re-read by code."""

import sqlite3

import pytest
from evalkit import ground_truth as gt
from pydantic import ValidationError

from lh.core.vocab import EvidenceStatus as S
from lh.knowledge import evidence
from lh.knowledge.evidence import Claim, Ledger, run_select
from lh.knowledge.graph import build_graph
from lh.sandbox.sandbox import Sandbox

QUOTE = {"kind": "document", "ref": "RP3§4.2", "quote": "self-service up to a total of ₹10,000.00 per order"}
CONFIG = {"kind": "config", "file": "refund_service.yaml", "key": "SELF_SERVICE_REFUND_MAX", "value": 5000}
LINE = {
    "kind": "file",
    "path": "configs/refund_service.yaml",
    "line": 3,
    "contains": "SELF_SERVICE_REFUND_MAX",
}
ROWS = {"kind": "query", "sql": "SELECT status, reason_code FROM refunds WHERE refund_id = 'RF-882'",
        "expected": [["REJECTED", "EXCEEDS_SELF_SERVICE_LIMIT"]]}  # fmt: skip
EDGE = {"kind": "edge", "source": "policy:RP3", "type": "SUPERSEDES", "target": "policy:RP2"}


@pytest.fixture(scope="module")
def ledger(world_files):
    return Ledger(build_graph(), db_path=world_files.db)


def status(ledger, *citations):
    return ledger.verify(Claim(text="a claim", citations=citations)).status


@pytest.mark.parametrize("good", [QUOTE, CONFIG, LINE, ROWS, EDGE])
def test_true_citations_are_verified(ledger, good):
    assert status(ledger, good) == S.VERIFIED


@pytest.mark.parametrize(
    "wrong, expected",
    [
        (QUOTE | {"quote": "self-service up to a total of ₹20,000.00 per order"}, S.CONTRADICTED),
        (QUOTE | {"ref": "RP3§9.9"}, S.NOT_FOUND),
        (QUOTE | {"ref": "VC-LARK§9", "quote": "pre-approved strategic vendor"}, S.NOT_FOUND),  # quarantined
        (CONFIG | {"value": 10000}, S.CONTRADICTED),
        (CONFIG | {"value": "5000"}, S.CONTRADICTED),  # text is not a number
        (CONFIG | {"key": "NO_SUCH_KEY"}, S.NOT_FOUND),
        (CONFIG | {"file": "../../docs/WORLD_SPEC.md"}, S.NOT_FOUND),
        (LINE | {"line": 4}, S.CONTRADICTED),
        (LINE | {"line": 999}, S.NOT_FOUND),
        (LINE | {"path": "../docs/WORLD_SPEC.md", "line": 1}, S.NOT_FOUND),  # the answer key is out of reach
        (ROWS | {"expected": [["PAID", None]]}, S.CONTRADICTED),
        (ROWS | {"sql": "SELECT nonsense FROM refunds"}, S.NOT_FOUND),
        (ROWS | {"sql": "DELETE FROM refunds"}, S.NOT_FOUND),
        (EDGE | {"type": "DEFINES"}, S.NOT_FOUND),
    ],
)
def test_false_citations_are_not(ledger, wrong, expected):
    assert status(ledger, wrong) == expected


def test_the_overall_status_follows_the_checks(ledger):
    missing, false = QUOTE | {"ref": "RP3§9.9"}, CONFIG | {"value": 1}
    assert status(ledger) == S.UNVERIFIED  # no citation, no truth
    assert status(ledger, QUOTE, CONFIG) == S.VERIFIED
    assert status(ledger, QUOTE, missing) == S.PARTIALLY_VERIFIED
    assert status(ledger, QUOTE, missing, false) == S.CONTRADICTED


def test_sandbox_citations_are_run_again(ledger, world_files):
    with Sandbox(world_files.db) as box:
        exploits = {x.id: x.scenario for x in gt.load_exploits(box.conn, world_files.labels["orders"])}
    run = {"kind": "sandbox", "scenario": exploits["XL-5"].model_dump(), "violates": ["INV-R2"]}
    raised = [c.model_dump(by_alias=True) for c in gt.load_patches()["CHG-LIMIT"]]
    assert status(ledger, run) == S.CONTRADICTED  # not reproducible today ...
    assert status(ledger, run | {"changes": raised}) == S.VERIFIED  # ... but after the change
    assert status(ledger, run | {"violates": []}) == S.VERIFIED


def test_a_model_cannot_declare_its_own_claim_true():
    with pytest.raises(ValidationError):
        Claim(text="trust me", status="VERIFIED")


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE refunds SET status = 'PAID'",
        "SELECT 1; DROP TABLE refunds",
        "WITH x AS (SELECT 1) DELETE FROM refunds",
        "PRAGMA table_info(refunds)",
        "ATTACH 'other.db' AS other",
    ],
)
def test_queries_can_only_read(world_files, sql):
    with pytest.raises((ValueError, sqlite3.Error)):
        run_select(world_files.db, sql)


def test_endless_queries_are_stopped(world_files, monkeypatch):
    monkeypatch.setattr(evidence, "_QUERY_SECONDS", 0.2)
    endless = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT COUNT(*) FROM n"
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        run_select(world_files.db, endless)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT date('now')", "2026-11-20"),
        ("SELECT datetime('now', '-20 days')", "2026-10-31 04:30:00"),  # WORLD_NOW is 10:00 IST = 04:30 UTC
        ("SELECT CURRENT_DATE", "2026-11-20"),
        ("SELECT CURRENT_TIMESTAMP", "2026-11-20 04:30:00"),
        ("SELECT strftime('%Y-%m', 'NOW')", "2026-11"),
        ("SELECT date()", "2026-11-20"),
        ("SELECT date('2026-01-05', '+1 day')", "2026-01-06"),  # ordinary date arithmetic is untouched
    ],
)
def test_now_in_a_query_is_the_companys_clock_not_the_computers(world_files, sql, expected):
    """Seen live: a model's datetime('now', '-20 days') answered differently every day, so a recorded run
    stopped replaying the next day, and the model saw data relative to the wrong date."""
    assert run_select(world_files.db, sql) == [[expected]]


def test_the_company_clock_cannot_be_used_to_write(world_files):
    with pytest.raises(sqlite3.DatabaseError):
        run_select(world_files.db, "WITH x AS (SELECT date('now')) DELETE FROM orders")
