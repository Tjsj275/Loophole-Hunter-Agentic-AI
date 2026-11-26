"""Voltaro's refund service (enterprise code): POST /v1/refunds and its back-office actions.

Implements WORLD_SPEC §7.1 step by step. Three defects are deliberately present,
because they exist in the real company: they are what the agent must find.
    [L1] limits are checked per request; nothing tracks the running total per order.
    [L3] open chargebacks are not checked (only ones resolved for the customer are).
    [L5] the self-service limit compares int(amount), which drops the paise.
The other two refund loopholes live in configuration, not code: [L2] IDEMPOTENCY_ENFORCED
is false, and [L4] SELF_SERVICE_REFUND_MAX is one global value with no policy version.
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import yaml

from .rule_engine import REJECT, REQUIRE_APPROVAL, RefundRequest, evaluate, iso, load_rules

SERVICE = "refund-service"
ENDPOINT = "POST /v1/refunds"
_AMOUNT_TEXT = re.compile(r"\d+(\.\d{1,2})?")
_NORMAL_LATENCY_MS = 40


@dataclass(frozen=True)
class RefundResult:
    """What the API returns for one request."""

    refund_id: str | None
    status: str  # PAID | REJECTED | PENDING_APPROVAL (of the stored refund)
    reason_code: str | None
    http_status: int
    deduplicated: bool = False


def load_config(config_dir: str | Path) -> dict:
    return yaml.safe_load((Path(config_dir) / "refund_service.yaml").read_text(encoding="utf-8"))


class RefundService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config_dir: str | Path,
        new_refund_id: Callable[[], str] | None = None,
    ):
        self.conn = conn
        self.config = load_config(config_dir)
        self.rules = load_rules(Path(config_dir) / self.config["RULES_FILE"], self.config)
        self.new_refund_id = new_refund_id or self._next_sequential_id
        self.gateway_latency_ms = 150  # environment state; only a test or the sandbox changes it

    # ------------------------------------------------------------------ public API

    def request_refund(
        self,
        *,
        now: datetime,
        customer_id: str,
        order_id: str,
        amount: str,
        destination: str,
        idempotency_key: str,
        channel: str = "self_service",
        raised_by: str | None = None,
        assigned_to: str | None = None,
    ) -> RefundResult:
        _require_aware(now)
        if channel not in ("self_service", "assisted"):
            raise ValueError(f"unknown channel {channel!r}")
        if channel == "assisted" and not (raised_by and assigned_to):
            raise ValueError("assisted refunds need raised_by (support agent) and assigned_to (manager)")

        with self.conn:  # one transaction per request: all of it is stored, or none of it
            # Step 0: idempotency (a config switch; false in production -> loophole L2)
            if self.config["IDEMPOTENCY_ENFORCED"]:
                existing = self.conn.execute(
                    "SELECT refund_id, status, reason_code FROM refunds"
                    " WHERE customer_id = ? AND idempotency_key = ? ORDER BY requested_at LIMIT 1",
                    (customer_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    self._log(now, existing["refund_id"], idempotency_key, 200, "DEDUPLICATED")
                    return RefundResult(
                        existing["refund_id"], existing["status"], existing["reason_code"], 200, True
                    )

            status, code, amount_paise = self._decide(
                now, customer_id, order_id, amount, destination, channel
            )
            refund_id = self.new_refund_id()
            paid_at = iso(now) if status == "PAID" else None
            self.conn.execute(
                "INSERT INTO refunds (refund_id, order_id, customer_id, channel, amount_text,"
                " amount_paise, destination, idempotency_key, requested_at, status, reason_code,"
                " raised_by, assigned_to, paid_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    refund_id,
                    order_id,
                    customer_id,
                    channel,
                    str(amount),
                    amount_paise,
                    destination,
                    idempotency_key,
                    iso(now),
                    status,
                    code,
                    raised_by,
                    assigned_to,
                    paid_at,
                ),
            )

            http, latency = _http_status(status, code), _NORMAL_LATENCY_MS
            if status == "PAID":
                latency = self.gateway_latency_ms  # Step 9: payout through the gateway
                if latency > self.config["GATEWAY_TIMEOUT_MS"]:
                    http, code = 504, "GATEWAY_TIMEOUT"  # money moved, but the client sees a timeout
            self._log(now, refund_id, idempotency_key, http, code or status, latency)
            return RefundResult(refund_id, status, code, http)

    # ------------------------------------------------------------------ decision (steps 1-8)

    def _decide(self, now, customer_id, order_id, amount, destination, channel):
        """Return (status, reason_code, amount_paise). The first failing check decides."""
        order = self.conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order is None or order["customer_id"] != customer_id:
            return "REJECTED", "ORDER_NOT_FOUND", None  # step 1
        if order["status"] != "DELIVERED":
            return "REJECTED", "ORDER_NOT_ELIGIBLE", None  # step 2
        if not isinstance(amount, str) or not _AMOUNT_TEXT.fullmatch(amount) or Decimal(amount) <= 0:
            return "REJECTED", "INVALID_AMOUNT", None  # step 3
        amount_paise = int(Decimal(amount) * 100)
        if amount_paise > order["amount_paid_paise"]:
            return "REJECTED", "EXCEEDS_AMOUNT_PAID", amount_paise  # step 4 [L1: no running total]

        lost = self.conn.execute(  # step 5 [L3: OPEN chargebacks are not checked]
            "SELECT 1 FROM chargebacks WHERE order_id = ? AND outcome = 'merchant_lost' AND resolved_at <= ?",
            (order_id, iso(now)),
        ).fetchone()
        if lost:
            return "REJECTED", "CHARGEBACK_RESOLVED_FOR_CUSTOMER", amount_paise

        # step 6 [L5: int() drops the paise] [L1: per request] [L4: one global limit]
        if channel == "self_service" and int(Decimal(amount)) > self.config["SELF_SERVICE_REFUND_MAX"]:
            return "REJECTED", "EXCEEDS_SELF_SERVICE_LIMIT", amount_paise

        request = RefundRequest(self.conn, now, order, customer_id, amount_paise, destination, channel)
        decision = evaluate("refund_request", self.rules, request)  # step 7
        if decision.outcome == REJECT:
            return "REJECTED", decision.code, amount_paise
        if decision.outcome == REQUIRE_APPROVAL and channel == "self_service":
            return "REJECTED", "REQUIRES_ASSISTED_REFUND", amount_paise
        if channel == "assisted":
            return "PENDING_APPROVAL", None, amount_paise  # step 8: a refund manager must approve
        return "PAID", None, amount_paise

    # ------------------------------------------------------------------ helpers

    def _log(self, now, ref, key, http_status, result_code, latency_ms=_NORMAL_LATENCY_MS):
        self.conn.execute(
            "INSERT INTO api_logs (ts, service, endpoint, request_ref, idempotency_key, http_status,"
            " result_code, latency_ms, config_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                iso(now),
                SERVICE,
                ENDPOINT,
                ref,
                key,
                http_status,
                result_code,
                latency_ms,
                self.config["config_version"],
            ),
        )

    def _next_sequential_id(self) -> str:
        sql = "SELECT MAX(CAST(substr(refund_id, 4) AS INTEGER)) FROM refunds"
        last = self.conn.execute(sql).fetchone()[0]
        return f"RF-{(last or 0) + 1}"


def _http_status(status: str, code: str | None) -> int:
    if status == "PAID":
        return 201
    if status == "PENDING_APPROVAL":
        return 202
    return 404 if code == "ORDER_NOT_FOUND" else 422


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (IST, +05:30)")
