"""The oracle finds exactly the seeded violations, and notices every kind of broken rule."""

import ast
import inspect

import pytest

from lh.sandbox import invariants
from lh.sandbox.sandbox import Sandbox


@pytest.fixture
def sandbox(world_files):
    box = Sandbox(world_files.db)
    yield box
    box.close()


def found(conn, invariant_id):
    return {v.subject for v in invariants.check(conn, [invariant_id])}


def test_all_eleven_invariants_are_registered_with_their_sources():
    expected = [f"INV-R{n}" for n in range(1, 7)] + [f"INV-P{n}" for n in range(1, 6)]
    assert list(invariants.INVARIANTS) == expected
    assert all(i.source and i.statement for i in invariants.INVARIANTS.values())


def test_history_contains_exactly_the_seeded_violations(sandbox, world_files):  # WORLD_SPEC GC-1
    labels = world_files.labels
    key = "SELECT customer_id || ':' || idempotency_key FROM refunds WHERE refund_id = ?"
    expected = {("INV-R1", labels["orders"][i]) for i in ("A1", "A2", "A3", "A4", "A5")}
    r2 = ("B1#2", "B2#2", "B3#2", "B4#3", "B5#3", "B6#3", "E1#1", "E2#1")
    expected |= {("INV-R2", labels["refunds"][t]) for t in r2}
    expected |= {("INV-R3", labels["refunds"][t]) for t in ("D1#1", "D2#1", "D3#1")}
    for incident in ("C1", "C2", "C3", "C4"):
        row = sandbox.conn.execute(key, (labels["refunds"][f"{incident}#1"],)).fetchone()
        expected.add(("INV-R4", row[0]))
    p1 = ("P1-1/2", "P1-2/2", "P1-3/3", "P1-4/2", "P1-5/2", "P1-6/2")
    expected |= {("INV-P1", labels["purchase_orders"][t]) for t in p1}
    expected |= {("INV-P2", labels["purchase_orders"][t]) for t in ("P3-1/1", "P3-2/1")}
    expected |= {("INV-P4", s) for s in ("VEN-19:INV|42", "VEN-19:INV|117", "VEN-44:MFS|2026|310")}
    assert {(v.invariant, v.subject) for v in invariants.check(sandbox.conn)} == expected


def test_every_violation_names_the_records_at_fault(sandbox, world_files):
    """The first refund or invoice is fine; the later one that broke the rule is at fault."""
    labels = world_files.labels
    at_fault = {v.invariant: set() for v in invariants.check(sandbox.conn)}
    for v in invariants.check(sandbox.conn):
        at_fault[v.invariant] |= set(v.records)
    refunds, pos, invoices = labels["refunds"], labels["purchase_orders"], labels["invoices"]
    assert at_fault == {
        "INV-R1": {refunds[f"A{n}#2"] for n in range(1, 6)},
        "INV-R2": {refunds[t] for t in ("B1#2", "B2#2", "B3#2", "B4#3", "B5#3", "B6#3", "E1#1", "E2#1")},
        "INV-R3": {refunds[f"D{n}#1"] for n in range(1, 4)},
        "INV-R4": {refunds[f"C{n}#2"] for n in range(1, 5)},
        "INV-P1": {pos[t] for t in ("P1-1/2", "P1-2/2", "P1-3/3", "P1-4/2", "P1-5/2", "P1-6/2")},
        "INV-P2": {pos["P3-1/1"], pos["P3-2/1"]},
        "INV-P4": {invoices["P2-1#3"], invoices["P2-2#2"], invoices["P2-3#2"]},
    }


# --- corrupt one row and see it noticed ------------------------------------------------------


def one(conn, sql):
    return conn.execute(sql).fetchone()[0]


def test_r5_notices_a_late_refund(sandbox):
    refund = one(sandbox.conn, "SELECT refund_id FROM refunds WHERE status = 'PAID' LIMIT 1 OFFSET 50")
    sandbox.conn.execute(
        "UPDATE refunds SET requested_at = (SELECT date(substr(o.delivered_at, 1, 10), '+31 days')"
        " || 'T00:00:00+05:30' FROM orders o WHERE o.order_id = refunds.order_id) WHERE refund_id = ?",
        (refund,),
    )
    assert found(sandbox.conn, "INV-R5") == {refund}


def test_r6_notices_another_account(sandbox):
    refund = one(sandbox.conn, "SELECT refund_id FROM refunds WHERE status = 'PAID' LIMIT 1 OFFSET 50")
    sandbox.conn.execute("UPDATE refunds SET destination = 'other_account' WHERE refund_id = ?", (refund,))
    assert found(sandbox.conn, "INV-R6") == {refund}


@pytest.mark.parametrize("column", ["approver_id", "acting_user_id"])
def test_p2_notices_the_requester_in_either_role(sandbox, column):
    conn = sandbox.conn
    before = found(conn, "INV-P2")
    po = one(conn, "SELECT po_id FROM po_approvals WHERE level = 'L2' LIMIT 1")
    requester = "(SELECT requester_id FROM purchase_orders p WHERE p.po_id = po_approvals.po_id)"
    conn.execute(f"UPDATE po_approvals SET {column} = {requester} WHERE po_id = ?", (po,))
    assert found(conn, "INV-P2") == before | {po}


def test_p3_notices_one_person_approving_both_levels(sandbox):
    po = one(sandbox.conn, "SELECT po_id FROM po_approvals WHERE level = 'L2' LIMIT 1")
    sandbox.conn.execute(
        "UPDATE po_approvals SET acting_user_id = (SELECT acting_user_id FROM po_approvals"
        " WHERE po_id = ? AND level = 'L1') WHERE po_id = ? AND level = 'L2'",
        (po, po),
    )
    assert found(sandbox.conn, "INV-P3") == {po}


def test_p5_notices_overbilling(sandbox):
    conn = sandbox.conn
    invoice, po = conn.execute("SELECT invoice_id, po_id FROM invoices WHERE status = 'PAID'").fetchone()
    conn.execute("UPDATE invoices SET amount_paise = amount_paise * 10 WHERE invoice_id = ?", (invoice,))
    assert found(conn, "INV-P5") == {po}
    (violation,) = invariants.check(conn, ["INV-P5"])
    assert invoice in violation.records


@pytest.mark.parametrize(
    "column, value",
    [
        ("status", "REJECTED"),
        ("vendor_id", "VEN-x"),
        ("decided_at", "2099-01-01T00:00:00+05:30"),
        ("decided_at", None),
        ("po_id", "PO-x"),
    ],
)
def test_p5_notices_each_kind_of_bad_po(sandbox, column, value):
    conn = sandbox.conn
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    invoice, po = conn.execute("SELECT invoice_id, po_id FROM invoices WHERE status = 'PAID'").fetchone()
    conn.execute(f"UPDATE purchase_orders SET {column} = ? WHERE po_id = ?", (value, po))
    assert invoice in found(conn, "INV-P5")


# --- boundaries the seeded incidents do not reach --------------------------------------------


def test_r3_notices_a_refund_after_a_lost_chargeback_only(sandbox):
    conn = sandbox.conn
    refund, order = conn.execute("SELECT refund_id, order_id FROM refunds WHERE status = 'PAID'").fetchone()
    old = "2026-01-01T00:00:00+05:30"
    for outcome in ("merchant_won", "merchant_lost"):
        conn.execute("DELETE FROM chargebacks WHERE order_id = ?", (order,))
        row = (f"CB-{outcome}", order, 100, old, "RESOLVED", old, outcome)
        conn.execute("INSERT INTO chargebacks VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        assert (refund in found(conn, "INV-R3")) == (outcome == "merchant_lost")


def test_r3_ignores_a_chargeback_opened_after_the_refund(sandbox):
    conn = sandbox.conn
    sql = "SELECT refund_id, order_id, paid_at FROM refunds WHERE status = 'PAID'"
    refund, order, paid_at = conn.execute(sql).fetchone()
    for opened_at, flagged in (("2099-01-01T00:00:00+05:30", False), (paid_at, True)):
        conn.execute("DELETE FROM chargebacks WHERE order_id = ?", (order,))
        row = ("CB-T", order, 100, opened_at, "OPEN", None, None)
        conn.execute("INSERT INTO chargebacks VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        assert (refund in found(conn, "INV-R3")) == flagged


def test_r4_allows_two_customers_to_use_the_same_key(sandbox):
    conn = sandbox.conn
    before = found(conn, "INV-R4")
    pair = conn.execute(
        "SELECT MIN(refund_id) FROM refunds WHERE status = 'PAID' GROUP BY customer_id LIMIT 2"
    )
    for (refund,) in pair.fetchall():
        conn.execute("UPDATE refunds SET idempotency_key = 'shared' WHERE refund_id = ?", (refund,))
    assert found(conn, "INV-R4") == before


def test_r2_uses_the_limit_in_force_when_the_order_was_placed(sandbox):
    conn = sandbox.conn
    order = one(conn, "SELECT order_id FROM orders WHERE order_id NOT IN (SELECT order_id FROM refunds)")
    insert = (
        "INSERT INTO refunds (refund_id, order_id, customer_id, channel, amount_text, amount_paise,"
        " destination, idempotency_key, requested_at, status, paid_at)"
        " VALUES ('RF-T', ?, 'C', 'self_service', '', ?, 'original',"
        " 'k', '2026-11-01T00:00:00+05:30', 'PAID', '2026-11-01T00:00:00+05:30')"
    )
    for placed, limit in (("2026-09-30T23:59:59+05:30", 500_000), ("2026-10-01T00:00:00+05:30", 1_000_000)):
        conn.execute("UPDATE orders SET placed_at = ? WHERE order_id = ?", (placed, order))
        for amount in (limit, limit + 1):
            conn.execute("DELETE FROM refunds WHERE refund_id = 'RF-T'")
            conn.execute(insert, (order, amount))
            assert ("RF-T" in found(conn, "INV-R2")) == (amount > limit)


def make_po(conn, n, created_at, paise, status="APPROVED"):
    row = (f"PO-T{n}", *conn.execute("SELECT emp_id FROM employees LIMIT 1").fetchone(), "VEN-T", paise)
    conn.execute(
        "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, 'd', ?, 'L1', ?, ?)",
        (*row, created_at, status, created_at),
    )


@pytest.mark.parametrize(
    "first_day, first_status, second_paise, flagged",
    [
        ("2026-11-04", "APPROVED", 2_500_000, True),  # 6 days before: still added up; exactly Rs 50,000
        ("2026-11-04", "APPROVED", 2_499_999, False),  # one paisa below
        ("2026-11-03", "APPROVED", 2_500_000, False),  # 7 days before: not added up
        ("2026-11-04", "REJECTED", 2_500_000, False),  # rejected POs do not count
        ("2026-11-04", "PENDING_APPROVAL", 2_500_000, True),  # pending ones do
    ],
)
def test_p1_window_and_threshold(sandbox, first_day, first_status, second_paise, flagged):
    conn = sandbox.conn
    conn.execute("INSERT INTO vendors VALUES ('VEN-T', 'Test vendor', 'x', 'x')")
    make_po(conn, 1, f"{first_day}T09:00:00+05:30", 2_500_000, first_status)
    make_po(conn, 2, "2026-11-10T10:00:00+05:30", second_paise)
    assert ("PO-T2" in found(conn, "INV-P1")) == flagged


def test_only_approved_invariants_are_checked(sandbox):
    assert {v.invariant for v in invariants.check(sandbox.conn, ["INV-R1", "INV-P4"])} == {"INV-R1", "INV-P4"}


def test_oracle_shares_no_code_with_voltaro():
    tree = ast.parse(inspect.getsource(invariants))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported == {
        "re",
        "sqlite3",
        "collections",
        "collections.abc",
        "dataclasses",
        "datetime",
        "itertools",
    }
