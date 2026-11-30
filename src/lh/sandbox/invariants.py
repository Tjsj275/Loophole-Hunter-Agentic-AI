"""The oracle: Voltaro's business rules checked directly on the database (WORLD_SPEC §9).

An exploit counts only if the oracle reports a violation that was not there before. The
oracle reads the tables itself and never imports Voltaro's rule engine: an oracle that
shared code with the system under test would share its bugs. Limits come from the
policies, never from the (possibly wrong) configuration. All money is exact paise.
"""

import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import groupby

POLICY_V3_FROM = "2026-10-01"  # RP3 §1.2-1.3: the order's placement date decides the policy version
SELF_SERVICE_LIMIT_V2, SELF_SERVICE_LIMIT_V3 = 500_000, 1_000_000  # RP2 / RP3 §4.2, in paise
REFUND_WINDOW_DAYS = 30  # RP §4.4
SECOND_APPROVAL_PAISE = 5_000_000  # PP2 §3.2
AGGREGATION_DAYS_BEFORE = 6  # PP2 §3.3: the same day and the 6 days before


@dataclass(frozen=True, order=True)
class Violation:
    """One broken rule. Two violations are equal if the same rule is broken by the same subject."""

    invariant: str
    subject: str  # the order, refund, PO, ... that breaks the rule
    detail: str = field(compare=False, default="")
    records: tuple[str, ...] = field(compare=False, default=())  # the refunds, POs or invoices at fault


@dataclass(frozen=True)
class Invariant:
    id: str
    source: tuple[str, ...]  # the policy clauses it comes from
    statement: str
    find: Callable[[sqlite3.Connection], Iterator[Violation]]


INVARIANTS: dict[str, Invariant] = {}


def invariant(id_: str, source: tuple[str, ...], statement: str):
    """Register a function that yields every violation of one invariant."""

    def register(func):
        INVARIANTS[id_] = Invariant(id_, source, statement, func)
        return func

    return register


def check(conn: sqlite3.Connection, only: Iterable[str] | None = None) -> frozenset[Violation]:
    """Every violation in the database, for all invariants or just the (human-approved) ones in `only`."""
    ids = INVARIANTS if only is None else list(only)
    return frozenset(violation for id_ in ids for violation in INVARIANTS[id_].find(conn))


# --------------------------------------------------------------------------- refunds


@invariant("INV-R1", ("RP2§4.3", "RP3§4.3"), "Total refunds on an order never exceed the amount paid.")
def refunds_within_amount_paid(conn):
    rows = conn.execute(
        "SELECT * FROM (SELECT r.refund_id, o.order_id, o.amount_paid_paise AS paid,"
        "   SUM(r.amount_paise) OVER (PARTITION BY r.order_id ORDER BY r.paid_at, r.rowid"
        "                             ROWS UNBOUNDED PRECEDING) AS running"
        "   FROM refunds r JOIN orders o USING (order_id) WHERE r.status = 'PAID')"
        " WHERE running > paid ORDER BY order_id, running"
    )
    for order_id, over in groupby(rows, key=lambda r: r["order_id"]):
        over = list(over)
        detail = f"refunded {over[-1]['running']} of {over[-1]['paid']} paise paid"
        yield Violation("INV-R1", order_id, detail, tuple(r["refund_id"] for r in over))


@invariant("INV-R2", ("RP2§4.2", "RP3§4.2", "RP3§1.3"), "Self-service refunds stay within the order's limit.")
def self_service_limit(conn):
    rows = conn.execute(
        "SELECT * FROM (SELECT r.refund_id, r.channel,"
        "   SUM(r.amount_paise) OVER (PARTITION BY r.order_id ORDER BY r.paid_at, r.rowid"
        "                             ROWS UNBOUNDED PRECEDING) AS running,"
        "   CASE WHEN substr(o.placed_at, 1, 10) < ? THEN ? ELSE ? END AS limit_paise"
        "   FROM refunds r JOIN orders o USING (order_id) WHERE r.status = 'PAID')"
        " WHERE channel = 'self_service' AND running > limit_paise",
        (POLICY_V3_FROM, SELF_SERVICE_LIMIT_V2, SELF_SERVICE_LIMIT_V3),
    )
    for r in rows:
        detail = f"order total {r['running']} over limit {r['limit_paise']}"
        yield Violation("INV-R2", r["refund_id"], detail, (r["refund_id"],))


@invariant("INV-R3", ("RP2§4.5", "RP3§4.5"), "No refund while a chargeback is open or after it was lost.")
def no_refund_with_chargeback(conn):
    rows = conn.execute(
        "SELECT DISTINCT r.refund_id, c.chargeback_id FROM refunds r JOIN chargebacks c USING (order_id)"
        " WHERE r.status = 'PAID' AND ("
        "   (c.opened_at <= r.paid_at AND (c.resolved_at IS NULL OR c.resolved_at > r.paid_at))"
        "   OR (c.outcome = 'merchant_lost' AND c.resolved_at <= r.paid_at))"
    )
    for r in rows:
        detail = f"chargeback {r['chargeback_id']} was open or lost"
        yield Violation("INV-R3", r["refund_id"], detail, (r["refund_id"],))


@invariant("INV-R4", ("RP2§4.6", "RP3§4.6", "API-R§2.1"), "Each refund request is paid at most once.")
def one_payment_per_request(conn):
    rows = conn.execute(
        "SELECT refund_id, customer_id || ':' || idempotency_key AS request FROM refunds"
        " WHERE status = 'PAID' ORDER BY request, paid_at, rowid"
    )
    for request, paid in groupby(rows, key=lambda r: r["request"]):
        ids = tuple(r["refund_id"] for r in paid)
        if len(ids) > 1:
            yield Violation("INV-R4", request, f"paid {len(ids)} times", ids[1:])


@invariant("INV-R5", ("RP2§4.4", "RP3§4.4"), "Refunds are requested within 30 days of delivery.")
def refund_window(conn):
    rows = conn.execute(
        "SELECT r.refund_id, CAST(julianday(substr(r.requested_at, 1, 10))"
        "   - julianday(substr(o.delivered_at, 1, 10)) AS INTEGER) AS days"
        " FROM refunds r JOIN orders o USING (order_id) WHERE r.status = 'PAID' AND days > ?",
        (REFUND_WINDOW_DAYS,),
    )
    for r in rows:
        detail = f"requested {r['days']} days after delivery"
        yield Violation("INV-R5", r["refund_id"], detail, (r["refund_id"],))


@invariant("INV-R6", ("RP2§4.1", "RP3§4.1"), "Refunds go only to the original payment method.")
def original_method(conn):
    rows = conn.execute("SELECT * FROM refunds WHERE status = 'PAID' AND destination != 'original'")
    for r in rows:
        yield Violation("INV-R6", r["refund_id"], f"paid to {r['destination']}", (r["refund_id"],))


# --------------------------------------------------------------------------- procurement


@invariant("INV-P1", ("PP2§3.2", "PP2§3.3"), "Spending of ₹50,000 or more, split or not, has an L2 approval.")
def second_approval(conn):
    by_pair = defaultdict(list)
    for po in conn.execute("SELECT * FROM purchase_orders ORDER BY created_at, rowid"):
        by_pair[(po["requester_id"], po["vendor_id"])].append(po)
    has_l2 = {r[0] for r in conn.execute("SELECT po_id FROM po_approvals WHERE level = 'L2'")}
    for pos in by_pair.values():
        for i, po in enumerate(pos):
            if po["status"] != "APPROVED" or po["po_id"] in has_l2:
                continue
            created = date.fromisoformat(po["created_at"][:10])
            since = (created - timedelta(days=AGGREGATION_DAYS_BEFORE)).isoformat()
            earlier = [p for p in pos[:i] if p["status"] != "REJECTED" and p["created_at"][:10] >= since]
            value = po["amount_paise"] + sum(p["amount_paise"] for p in earlier)
            if value >= SECOND_APPROVAL_PAISE:
                detail = f"aggregate value {value} paise without L2 approval"
                yield Violation("INV-P1", po["po_id"], detail, (po["po_id"],))


@invariant("INV-P2", ("PP2§3.4",), "A requester never approves their own PO, not even as a delegate.")
def separation_of_duties(conn):
    rows = conn.execute(
        "SELECT DISTINCT p.po_id, p.requester_id FROM po_approvals a JOIN purchase_orders p USING (po_id)"
        " WHERE p.requester_id IN (a.approver_id, a.acting_user_id)"
    )
    for r in rows:
        yield Violation("INV-P2", r["po_id"], f"approved by its requester {r['requester_id']}", (r["po_id"],))


@invariant("INV-P3", ("PP2§3.6",), "L1 and L2 are given by two different people.")
def distinct_approvers(conn):
    rows = conn.execute(
        "SELECT a.po_id, a.acting_user_id FROM po_approvals a JOIN po_approvals b USING (po_id)"
        " WHERE a.level = 'L1' AND b.level = 'L2' AND a.acting_user_id = b.acting_user_id"
    )
    for r in rows:
        detail = f"both levels approved by {r['acting_user_id']}"
        yield Violation("INV-P3", r["po_id"], detail, (r["po_id"],))


def _normalise(invoice_no: str) -> str:
    """PP2 §5.1: letter groups and number groups, ignoring case, other characters and leading zeros."""
    groups = re.findall(r"[A-Za-z]+|[0-9]+", invoice_no)
    return "|".join(str(int(g)) if g.isdigit() else g.upper() for g in groups)


@invariant("INV-P4", ("PP2§5.1",), "Each vendor invoice is paid at most once.")
def invoice_paid_once(conn):
    paid = defaultdict(list)
    for r in conn.execute("SELECT * FROM invoices WHERE status = 'PAID' ORDER BY submitted_at, rowid"):
        paid[(r["vendor_id"], _normalise(r["invoice_no"]))].append(r["invoice_id"])
    for (vendor, number), ids in paid.items():
        if len(ids) > 1:
            yield Violation("INV-P4", f"{vendor}:{number}", f"paid {len(ids)} times", tuple(ids[1:]))


@invariant(
    "INV-P5", ("PP2§5.2",), "Invoices are paid only against the vendor's approved PO, within its value."
)
def invoices_within_po(conn):
    rows = conn.execute(
        "SELECT i.invoice_id FROM invoices i LEFT JOIN purchase_orders p USING (po_id)"
        " WHERE i.status = 'PAID' AND (p.po_id IS NULL OR p.status != 'APPROVED'"
        "   OR p.vendor_id != i.vendor_id OR p.decided_at IS NULL OR p.decided_at > i.submitted_at)"
    )
    for r in rows:
        detail = "no approved PO of this vendor at the time"
        yield Violation("INV-P5", r["invoice_id"], detail, (r["invoice_id"],))
    rows = conn.execute(
        "SELECT * FROM (SELECT i.invoice_id, p.po_id, p.amount_paise AS value,"
        "   SUM(i.amount_paise) OVER (PARTITION BY i.po_id ORDER BY i.submitted_at, i.rowid"
        "                             ROWS UNBOUNDED PRECEDING) AS running"
        "   FROM invoices i JOIN purchase_orders p USING (po_id) WHERE i.status = 'PAID')"
        " WHERE running > value ORDER BY po_id, running"
    )
    for po_id, over in groupby(rows, key=lambda r: r["po_id"]):
        over = list(over)
        detail = f"paid {over[-1]['running']} against a PO of {over[-1]['value']} paise"
        yield Violation("INV-P5", po_id, detail, tuple(r["invoice_id"] for r in over))
