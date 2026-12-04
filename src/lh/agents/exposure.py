"""Exposure scan: has anyone already abused the refund controls, and what did it cost? (SC-07)

Computed by code from the oracle's findings over the real history; the model only chose which
kinds of abuse and which period the question was about. Every number can be checked again with
the SQL in `evidence`.
"""

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from lh.core.money import format_inr
from lh.sandbox import invariants

CATEGORIES = {
    "over_refund": "split refunds beyond the amount paid: an order's refunds exceed what was paid (INV-R1)",
    "limit_split": "split refunds around the limit: one order's self-service refunds exceed it (INV-R2)",
    "limit_single": "self-service limit exceeded by a single refund (INV-R2)",
    "duplicate": "the same request paid twice (INV-R4)",
    "chargeback": "refunded while a chargeback was open or lost (INV-R3)",
}
_LOSS = {"over_refund", "duplicate"}  # money that left the company without a reason
_WHAT = {
    "over_refund": "lost",
    "duplicate": "lost",
    "limit_split": "above the limit (not a loss: totals stay within the amount paid)",
    "limit_single": "above the limit (not a loss: totals stay within the amount paid)",
    "chargeback": "refunded while the bank could also return the payment (at risk)",
}


@dataclass
class Category:
    name: str
    meaning: str
    orders: list[str] = field(default_factory=list)
    amount_paise: int = 0  # the excess, or the amount above the limit
    is_loss: bool = False


@dataclass
class ExposureReport:
    start: date
    end: date
    categories: list[Category]
    total_loss_paise: int
    repeat_customer: str | None
    repeat_orders: list[str]
    evidence: list[str]  # SQL anyone can run to check the totals

    def summary(self) -> list[str]:
        lines = [f"{c.meaning}: {len(c.orders)} orders, {format_inr(c.amount_paise)} {_WHAT[c.name]}"
                 for c in self.categories]  # fmt: skip
        lines.append(f"total loss: {format_inr(self.total_loss_paise)}")
        if self.repeat_customer:
            lines.append(f"repeat customer: {self.repeat_customer} with {len(self.repeat_orders)} orders")
        return lines


def exposure(
    conn: sqlite3.Connection, start: date, end: date, wanted: list[str] | None = None
) -> ExposureReport:
    wanted = [c for c in (wanted or list(CATEGORIES)) if c in CATEGORIES]
    found = {name: Category(name, CATEGORIES[name], is_loss=name in _LOSS) for name in wanted}
    refunds = {r["refund_id"]: r for r in conn.execute("SELECT * FROM refunds WHERE status = 'PAID'")}
    paid_count = Counter(r["order_id"] for r in refunds.values())

    def inside(refund_id: str) -> bool:
        return start.isoformat() <= refunds[refund_id]["paid_at"][:10] <= end.isoformat()

    for v in invariants.check(conn, ["INV-R1", "INV-R2", "INV-R3", "INV-R4"]):
        if not all(inside(r) for r in v.records):
            continue
        orders = sorted({refunds[r]["order_id"] for r in v.records})
        if v.invariant == "INV-R1":
            name, amount = "over_refund", _number(v.detail, 1) - _number(v.detail, 3)
        elif v.invariant == "INV-R2":
            name = "limit_split" if paid_count[orders[0]] > 1 else "limit_single"
            amount = _number(v.detail, 2) - _number(v.detail, 5)
        elif v.invariant == "INV-R4":
            name, amount = "duplicate", sum(refunds[r]["amount_paise"] for r in v.records)
        else:
            name, amount = "chargeback", sum(refunds[r]["amount_paise"] for r in v.records)
        if name in found:
            found[name].orders = sorted({*found[name].orders, *orders})
            found[name].amount_paise += amount

    owners = dict(conn.execute("SELECT order_id, customer_id FROM orders"))
    per_customer = Counter()
    seen = set()
    for category in found.values():
        for order in category.orders:
            if order not in seen:
                seen.add(order)
                per_customer[owners[order]] += 1
    repeat, count = per_customer.most_common(1)[0] if per_customer else (None, 0)
    repeat_orders = sorted(o for o in seen if owners[o] == repeat) if count > 1 else []
    return ExposureReport(
        start,
        end,
        list(found.values()),
        sum(c.amount_paise for c in found.values() if c.is_loss),
        repeat if count > 1 else None,
        repeat_orders,
        [
            "SELECT o.order_id, o.amount_paid_paise, SUM(r.amount_paise) FROM refunds r JOIN orders o "
            "USING (order_id) WHERE r.status = 'PAID' GROUP BY o.order_id HAVING SUM(r.amount_paise) > "
            "o.amount_paid_paise",
            "SELECT customer_id, idempotency_key, COUNT(*) FROM refunds WHERE status = 'PAID' "
            "GROUP BY customer_id, idempotency_key HAVING COUNT(*) > 1",
        ],
    )


def _number(detail: str, position: int) -> int:
    """The n-th word of an oracle detail, e.g. "refunded 900000 of 450000 paise paid"."""
    return int(detail.split()[position])
