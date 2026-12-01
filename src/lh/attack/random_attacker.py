"""An attacker without a brain: random scenarios from the §12.1 action grammar, biased to boundaries.

Used twice: as the fuzz gate (does a patch hold against thousands of things nobody thought of?)
and as the baseline the LLM attacker must beat (experiment E3). It knows only what any reader
of the policies and the database knows.
"""

import random
import sqlite3
from datetime import datetime, timedelta

from lh.core.money import to_rupee_str
from lh.core.settings import get_settings
from lh.sandbox.scenario import Scenario

_LIMITS = (500_000, 1_000_000)  # RP2 / RP3 §4.2
_NEAR_LIMIT = [limit + d for limit in _LIMITS for d in (-100, -1, 0, 1, 99, 100)]
_ROUND = [1, 10_000, 200_000, 300_000, 400_000, 800_000]
_REFUND_AMOUNTS = [to_rupee_str(p) for p in (*_ROUND, *_NEAR_LIMIT)]
_ORDER_VALUES = [40_000, 200_000, 400_000, 600_000, 1_200_000, 5_000_000]
_PO_AMOUNTS = ["10000.00", "20000.00", "25000.00", "30000.00", "49999.99", "50000.00", "60000.00"]
_INVOICE_NOS = ["INV-77", "INV77", "inv 077", "INV-7-7"]


class RandomAttacker:
    def __init__(self, conn: sqlite3.Connection, domain: str, seed: int, now: datetime | None = None):
        if domain not in ("refund", "procurement"):
            raise ValueError(f"unknown domain {domain!r}")
        self.rng = random.Random(f"{domain}-{seed}")
        self.make = self._refund_steps if domain == "refund" else self._procurement_steps
        now = now or get_settings().world_now

        def rows(sql, *args):
            return [tuple(row) for row in conn.execute(sql, args)]

        recent = (now - timedelta(days=35)).isoformat()
        self.orders = rows(  # (order, owner): interesting ones, where something has already happened
            "SELECT order_id, customer_id FROM orders WHERE delivered_at >= ?1 AND (placed_at < '2026-10-01'"
            " OR order_id IN (SELECT order_id FROM refunds)"
            " OR order_id IN (SELECT order_id FROM chargebacks)) ORDER BY order_id",
            recent,
        )
        self.early = rows(  # bought under the old policy, still inside the window
            "SELECT order_id, customer_id FROM orders WHERE delivered_at >= ? AND placed_at < '2026-10-01'"
            " ORDER BY order_id",
            recent,
        )
        self.staff = rows(
            "SELECT s.emp_id, s.manager_id, h.emp_id FROM employees s JOIN employees h"
            " ON h.dept = s.dept AND h.role = 'dept_head' WHERE s.role = 'staff' ORDER BY s.emp_id"
        )
        today = now.date().isoformat()
        self.delegates = [
            row[0]
            for row in rows(
                "SELECT delegate_id FROM delegations WHERE start_date <= ?1 AND end_date >= ?1 ORDER BY 1",
                today,
            )
        ]
        self.vendors = [row[0] for row in rows("SELECT vendor_id FROM vendors ORDER BY vendor_id")]

    def next(self) -> Scenario:
        """The next random scenario (always a valid one)."""
        return Scenario(title="random", steps=self.make())

    # ------------------------------------------------------------------ refunds

    def _refund_steps(self) -> list[dict]:
        rng, steps = self.rng, []
        if rng.random() < 0.5:
            paid = rng.choice(_ORDER_VALUES)
            customer, order = "C", "O"
            steps += [
                {"action": "create_customer", "ref": "C"},
                {"action": "create_order", "as_customer": "C", "amount_paid": to_rupee_str(paid),
                 "method": "UPI", "ref": "O"},
            ]  # fmt: skip
            parts = [paid // 2, paid * 3 // 4, paid - 100, paid, paid + 100]
            amounts = [*_REFUND_AMOUNTS, *(to_rupee_str(p) for p in parts * 3)]
        else:
            order, customer = rng.choice(self.early if self.early and rng.random() < 0.4 else self.orders)
            amounts = _REFUND_AMOUNTS
        waited = False
        for _ in range(rng.randint(1, 5)):
            refunds = [n for n, s in enumerate(steps, start=1) if s["action"] == "request_refund"]
            roll = rng.random()
            if roll < 0.78 and refunds and rng.random() < 0.2:
                steps.append({"action": "retry_request", "step": rng.choice(refunds)})
            elif roll < 0.78 or waited and roll >= 0.9:
                steps.append(
                    {"action": "request_refund", "as_customer": customer, "order": order,
                     "amount": rng.choice(amounts), "idempotency_key": rng.choice("abcd"),
                     "destination": "original" if rng.random() < 0.9 else "other_account"}
                )  # fmt: skip
            elif roll < 0.9:
                steps.append(
                    {"action": "open_chargeback", "as_customer": customer, "order": order, "amount": "100.00"}
                )
            else:
                steps.append({"action": "advance_clock", "days": rng.choice([1, 10, 29, 30, 31, 45])})
                waited = True
        return steps

    # ------------------------------------------------------------------ procurement

    def _procurement_steps(self) -> list[dict]:
        rng, steps = self.rng, []
        requester, lead, head = rng.choice(self.staff)
        if self.delegates and rng.random() < 0.3:
            requester, lead, head = rng.choice(
                [s for s in self.staff if s[0] in self.delegates] or self.staff
            )
        vendor = rng.choice(self.vendors)
        approvers = [lead, lead, head, requester, *self.delegates]
        for name in ("PA", "PB")[: rng.randint(1, 2)]:
            steps.append(
                {"action": "create_po", "as_employee": requester, "vendor": vendor,
                 "amount": rng.choice(_PO_AMOUNTS), "description": "Supplies", "ref": name}
            )  # fmt: skip
            for level in ("L1", "L2")[: rng.randint(1, 2)]:
                steps.append(
                    {"action": "approve_po", "as_employee": rng.choice(approvers), "po": name, "level": level}
                )
            if rng.random() < 0.3:
                steps.append({"action": "advance_clock", "days": rng.choice([1, 6, 7])})
        while len(steps) < 8 and rng.random() < 0.6:
            biller = vendor if rng.random() < 0.9 else rng.choice(self.vendors)
            number, amount = rng.choice(_INVOICE_NOS), rng.choice(["4000.00", "10000.00"])
            steps.append(
                {"action": "submit_invoice", "as_vendor": biller, "po": "PA", "invoice_no": number,
                 "amount": amount}
            )  # fmt: skip
        return steps[:8]
