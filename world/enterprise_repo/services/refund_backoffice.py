"""Voltaro's refund back office (enterprise code).

Two jobs that happen outside the customer portal:
  * refund managers approve or reject assisted refunds (POST /v1/refunds/{id}/approve);
  * Finance records chargebacks raised by customers' banks, and their outcomes.

As WORLD_SPEC §7.1 says, approval does NOT re-run any rule: whatever was true when the
request was created is trusted. That is why an over-refund can slip through if a
self-service refund is paid on the same order while an assisted one is still pending.
"""

import sqlite3
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .refund_service import SERVICE, RefundResult, load_config
from .rule_engine import iso

APPROVE_ENDPOINT = "POST /v1/refunds/{id}/approve"
OUTCOMES = ("merchant_won", "merchant_lost")


class RefundBackOffice:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config_dir: str | Path,
        new_chargeback_id: Callable[[], str] | None = None,
    ):
        self.conn = conn
        self.config = load_config(config_dir)
        self.new_chargeback_id = new_chargeback_id or self._next_chargeback_id

    # ------------------------------------------------------------------ manager decisions

    def approve_refund(self, *, now: datetime, manager_id: str, refund_id: str) -> RefundResult:
        """A refund manager approves a PENDING_APPROVAL refund; it is paid immediately."""
        return self._decide(now, manager_id, refund_id, approve=True)

    def reject_refund(self, *, now: datetime, manager_id: str, refund_id: str) -> RefundResult:
        """A refund manager rejects a PENDING_APPROVAL refund."""
        return self._decide(now, manager_id, refund_id, approve=False)

    def _decide(self, now: datetime, manager_id: str, refund_id: str, approve: bool) -> RefundResult:
        _require_aware(now)
        with self.conn:
            manager = self.conn.execute(
                "SELECT role FROM employees WHERE emp_id = ?", (manager_id,)
            ).fetchone()
            refund = self.conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
            if manager is None or manager["role"] != "refund_manager":
                return self._refuse(now, refund_id, 403, "NOT_AUTHORISED")
            if refund is None:
                return self._refuse(now, refund_id, 404, "REFUND_NOT_FOUND")
            if refund["status"] != "PENDING_APPROVAL":
                return self._refuse(now, refund_id, 409, "NOT_PENDING")

            # No rule is re-evaluated here (WORLD_SPEC §7.1).
            if approve:
                status, code, paid_at = "PAID", None, iso(now)
            else:
                status, code, paid_at = "REJECTED", "MANAGER_REJECTED", None
            self.conn.execute(
                "UPDATE refunds SET status = ?, reason_code = ?, decided_by = ?, decided_at = ?,"
                " paid_at = ? WHERE refund_id = ?",
                (status, code, manager_id, iso(now), paid_at, refund_id),
            )
            self._log(now, refund_id, 200, code or status)
            return RefundResult(refund_id, status, code, 200)

    def _refuse(self, now: datetime, refund_id: str, http_status: int, code: str) -> RefundResult:
        self._log(now, refund_id, http_status, code)
        return RefundResult(refund_id, "UNCHANGED", code, http_status)

    # ------------------------------------------------------------------ chargebacks (bank events)

    def open_chargeback(self, *, now: datetime, order_id: str, amount: str) -> str:
        """Record a chargeback the customer's bank has opened. Returns its id."""
        _require_aware(now)
        order = self.conn.execute(
            "SELECT amount_paid_paise FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise ValueError(f"unknown order {order_id}")
        amount_paise = int(Decimal(amount) * 100)
        if not 0 < amount_paise <= order["amount_paid_paise"]:
            raise ValueError("chargeback amount must be positive and at most the amount paid")
        chargeback_id = self.new_chargeback_id()
        with self.conn:
            self.conn.execute(
                "INSERT INTO chargebacks VALUES (?, ?, ?, ?, 'OPEN', NULL, NULL)",
                (chargeback_id, order_id, amount_paise, iso(now)),
            )
        return chargeback_id

    def resolve_chargeback(self, *, now: datetime, chargeback_id: str, outcome: str) -> None:
        """Finance records the bank's final decision on an open chargeback."""
        _require_aware(now)
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}")
        row = self.conn.execute(
            "SELECT status, opened_at FROM chargebacks WHERE chargeback_id = ?", (chargeback_id,)
        ).fetchone()
        if row is None or row["status"] != "OPEN":
            raise ValueError(f"{chargeback_id} is not an open chargeback")
        if iso(now) < row["opened_at"]:
            raise ValueError("a chargeback cannot be resolved before it was opened")
        with self.conn:
            self.conn.execute(
                "UPDATE chargebacks SET status = 'RESOLVED', resolved_at = ?, outcome = ?"
                " WHERE chargeback_id = ?",
                (iso(now), outcome, chargeback_id),
            )

    # ------------------------------------------------------------------ helpers

    def _log(self, now: datetime, refund_id: str, http_status: int, result_code: str) -> None:
        self.conn.execute(
            "INSERT INTO api_logs (ts, service, endpoint, request_ref, idempotency_key, http_status,"
            " result_code, latency_ms, config_version) VALUES (?, ?, ?, ?, NULL, ?, ?, 35, ?)",
            (
                iso(now),
                SERVICE,
                APPROVE_ENDPOINT,
                refund_id,
                http_status,
                result_code,
                self.config["config_version"],
            ),
        )

    def _next_chargeback_id(self) -> str:
        sql = "SELECT MAX(CAST(substr(chargeback_id, 4) AS INTEGER)) FROM chargebacks"
        last = self.conn.execute(sql).fetchone()[0]
        return f"CB-{(last or 0) + 1}"


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (IST, +05:30)")
