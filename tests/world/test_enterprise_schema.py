"""Voltaro's database schema: the right tables, and the constraints the world relies on."""

import sqlite3

import pytest
from services.db import connect, create_schema

TS = "2026-11-20T10:00:00+05:30"
TABLES = {
    "customers", "orders", "payments", "employees", "refunds", "chargebacks",
    "delegations", "vendors", "purchase_orders", "po_approvals", "invoices", "api_logs",
}  # fmt: skip


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    conn.execute("INSERT INTO customers VALUES ('CUST-1', 'A', 'a@example.com', 'Delhi', ?)", (TS,))
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-1', 'CUST-1', ?, ?, 300000, 'DELIVERED', 'Earbuds')",
        (TS, TS),
    )
    yield conn
    conn.close()


def add_refund(conn, refund_id, key="k1", status="PAID", paid_at=TS, amount_paise=100000):
    conn.execute(
        "INSERT INTO refunds (refund_id, order_id, customer_id, channel, amount_text, amount_paise,"
        " destination, idempotency_key, requested_at, status, paid_at)"
        " VALUES (?, 'ORD-1', 'CUST-1', 'self_service', '1000.00', ?, 'original', ?, ?, ?, ?)",
        (refund_id, amount_paise, key, TS, status, paid_at),
    )


def test_all_tables_exist(db):
    names = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert TABLES <= names


def test_foreign_keys_are_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO payments VALUES ('PAY-1', 'ORD-404', 'UPI', 100, ?, 'x')", (TS,))


def test_strict_tables_reject_text_in_money_columns(db):
    with pytest.raises(sqlite3.IntegrityError):
        add_refund(db, "RF-1", amount_paise="5000.99")


def test_unknown_status_is_rejected(db):
    with pytest.raises(sqlite3.IntegrityError):
        add_refund(db, "RF-1", status="APPROVED", paid_at=None)


def test_paid_refund_must_have_paid_at(db):
    with pytest.raises(sqlite3.IntegrityError):
        add_refund(db, "RF-1", status="PAID", paid_at=None)


def test_duplicate_idempotency_keys_are_possible_by_design(db):
    """Loophole L2 lives in the service config, so the database must not block duplicates."""
    add_refund(db, "RF-1", key="same-key")
    add_refund(db, "RF-2", key="same-key")
    count = db.execute("SELECT COUNT(*) FROM refunds WHERE idempotency_key = 'same-key'").fetchone()[0]
    assert count == 2


def test_rejected_request_for_missing_order_can_be_recorded(db):
    db.execute(
        "INSERT INTO refunds (refund_id, order_id, customer_id, channel, amount_text, destination,"
        " idempotency_key, requested_at, status, reason_code)"
        " VALUES ('RF-9', 'ORD-404', 'CUST-1', 'self_service', 'abc', 'original', 'k', ?,"
        " 'REJECTED', 'ORDER_NOT_FOUND')",
        (TS,),
    )


@pytest.mark.parametrize(
    "status, resolved_at, outcome, allowed",
    [
        ("OPEN", None, None, True),
        ("RESOLVED", TS, "merchant_lost", True),
        ("OPEN", TS, None, False),
        ("RESOLVED", TS, None, False),
        ("RESOLVED", None, "merchant_won", False),
    ],
)
def test_chargeback_status_is_consistent(db, status, resolved_at, outcome, allowed):
    sql = "INSERT INTO chargebacks VALUES ('CB-1', 'ORD-1', 300000, ?, ?, ?, ?)"
    params = (TS, status, resolved_at, outcome)
    if allowed:
        db.execute(sql, params)
    else:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql, params)


def test_po_approval_level_recorded_once(db):
    db.execute("INSERT INTO employees VALUES ('EMP-1', 'X', 'OPS', 'staff', NULL)")
    db.execute("INSERT INTO vendors VALUES ('VEN-1', 'V', 'IT', 'V-NNNN')")
    db.execute(
        "INSERT INTO purchase_orders VALUES ('PO-1', 'EMP-1', 'VEN-1', 100, 'd', ?, 'L1',"
        " 'PENDING_APPROVAL', NULL)",
        (TS,),
    )
    approve = "INSERT INTO po_approvals VALUES (?, 'PO-1', 'L1', 'EMP-1', 'EMP-1', ?)"
    db.execute(approve, ("APR-1", TS))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(approve, ("APR-2", TS))
