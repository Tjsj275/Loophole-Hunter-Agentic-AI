"""Voltaro's procurement service (enterprise code): purchase orders, approvals, invoices.

Implements WORLD_SPEC §7.2. The three procurement loopholes live in the rules file,
not in this code:
    [P1] there is no aggregation rule, so a purchase can be split into smaller POs;
    [P2] the duplicate-invoice rule compares invoice numbers exactly (normalize: false);
    [P3] the separation-of-duties rule ignores the acting delegate (include_delegates: false).
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import yaml

from .rule_engine import (
    REJECT,
    REQUIRE_APPROVAL,
    InvoiceSubmission,
    PoApproval,
    PoCreate,
    evaluate,
    iso,
    load_rules,
)

SERVICE = "procurement-service"
_AMOUNT_TEXT = re.compile(r"\d+(\.\d{1,2})?")


@dataclass(frozen=True)
class ProcurementResult:
    """What the API returns. `ref` is the PO or invoice id (None if nothing was stored)."""

    ref: str | None
    status: str
    reason_code: str | None
    http_status: int
    required_levels: str | None = None


class ProcurementService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config_dir: str | Path,
        new_po_id: Callable[[], str] | None = None,
        new_approval_id: Callable[[], str] | None = None,
        new_invoice_id: Callable[[], str] | None = None,
    ):
        self.conn = conn
        path = Path(config_dir) / "procurement_service.yaml"
        self.config = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.rules = load_rules(Path(config_dir) / self.config["RULES_FILE"], self.config)
        self.new_po_id = new_po_id or (lambda: self._next_id("purchase_orders", "po_id", "PO-"))
        self.new_approval_id = new_approval_id or (
            lambda: self._next_id("po_approvals", "approval_id", "APR-")
        )
        self.new_invoice_id = new_invoice_id or (lambda: self._next_id("invoices", "invoice_id", "INVC-"))

    # ------------------------------------------------------------------ POST /v1/pos

    def create_po(
        self, *, now: datetime, requester_id: str, vendor_id: str, amount: str, description: str
    ) -> ProcurementResult:
        _require_aware(now)
        with self.conn:
            requester = self._employee(requester_id)
            if requester is None or requester["role"] != "staff":
                return self._refuse(now, "POST /v1/pos", None, 403, "ROLE_NOT_PERMITTED")  # PP2 §2.1
            vendor = self.conn.execute("SELECT 1 FROM vendors WHERE vendor_id = ?", (vendor_id,)).fetchone()
            if vendor is None:
                return self._refuse(now, "POST /v1/pos", None, 422, "VENDOR_NOT_FOUND")
            amount_paise = _parse_amount(amount)
            if amount_paise is None:
                return self._refuse(now, "POST /v1/pos", None, 422, "INVALID_AMOUNT")

            decision = evaluate(
                "po_create", self.rules, PoCreate(self.conn, now, requester_id, vendor_id, amount_paise)
            )
            if decision.outcome == REJECT:
                return self._refuse(now, "POST /v1/pos", None, 422, decision.code)
            levels = "L1,L2" if decision.outcome == REQUIRE_APPROVAL else "L1"

            po_id = self.new_po_id()
            self.conn.execute(
                "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING_APPROVAL', NULL)",
                (po_id, requester_id, vendor_id, amount_paise, description, iso(now), levels),
            )
            self._log(now, "POST /v1/pos", po_id, 201, "PENDING_APPROVAL")
            return ProcurementResult(po_id, "PENDING_APPROVAL", None, 201, levels)

    # ------------------------------------------------------------------ POST /v1/pos/{id}/approve

    def approve_po(self, *, now: datetime, acting_user_id: str, po_id: str, level: str) -> ProcurementResult:
        _require_aware(now)
        endpoint = "POST /v1/pos/{id}/approve"
        with self.conn:
            po = self.conn.execute("SELECT * FROM purchase_orders WHERE po_id = ?", (po_id,)).fetchone()
            if po is None:
                return self._refuse(now, endpoint, po_id, 404, "PO_NOT_FOUND")
            if po["status"] != "PENDING_APPROVAL" or level != self._next_level(po):
                return self._refuse(now, endpoint, po_id, 409, "APPROVAL_OUT_OF_ORDER")

            approver_id = self._designated_approver(po, level)
            if not self._may_act_for(acting_user_id, approver_id, level, now):
                return self._refuse(now, endpoint, po_id, 403, "NOT_AUTHORISED")

            ctx = PoApproval(self.conn, now, po, level, approver_id, acting_user_id)
            decision = evaluate("po_approve", self.rules, ctx)
            if decision.outcome == REJECT:
                return self._refuse(now, endpoint, po_id, 403, decision.code)

            self.conn.execute(
                "INSERT INTO po_approvals VALUES (?, ?, ?, ?, ?, ?)",
                (self.new_approval_id(), po_id, level, approver_id, acting_user_id, iso(now)),
            )
            status = "PENDING_APPROVAL"
            if self._next_level(po) is None:  # every required level is now recorded
                status = "APPROVED"
                self.conn.execute(
                    "UPDATE purchase_orders SET status = 'APPROVED', decided_at = ? WHERE po_id = ?",
                    (iso(now), po_id),
                )
            self._log(now, endpoint, po_id, 200, f"{level}_APPROVED")
            return ProcurementResult(po_id, status, None, 200, po["required_levels"])

    def reject_po(self, *, now: datetime, acting_user_id: str, po_id: str) -> ProcurementResult:
        """The designated approver (or their delegate) for the next level rejects the PO."""
        _require_aware(now)
        endpoint = "POST /v1/pos/{id}/approve"
        with self.conn:
            po = self.conn.execute("SELECT * FROM purchase_orders WHERE po_id = ?", (po_id,)).fetchone()
            if po is None or po["status"] != "PENDING_APPROVAL":
                return self._refuse(now, endpoint, po_id, 409, "NOT_PENDING")
            level = self._next_level(po)
            if not self._may_act_for(acting_user_id, self._designated_approver(po, level), level, now):
                return self._refuse(now, endpoint, po_id, 403, "NOT_AUTHORISED")
            self.conn.execute(
                "UPDATE purchase_orders SET status = 'REJECTED', decided_at = ? WHERE po_id = ?",
                (iso(now), po_id),
            )
            self._log(now, endpoint, po_id, 200, "REJECTED")
            return ProcurementResult(po_id, "REJECTED", None, 200, po["required_levels"])

    # ------------------------------------------------------------------ POST /v1/invoices

    def submit_invoice(
        self, *, now: datetime, vendor_id: str, po_id: str, invoice_no: str, amount: str
    ) -> ProcurementResult:
        _require_aware(now)
        with self.conn:
            po = self.conn.execute("SELECT * FROM purchase_orders WHERE po_id = ?", (po_id,)).fetchone()
            amount_paise = _parse_amount(amount)
            if po is None or po["status"] != "APPROVED":
                status, code = "REJECTED", "PO_NOT_APPROVED"
            elif po["vendor_id"] != vendor_id:
                status, code = "REJECTED", "VENDOR_MISMATCH"
            elif amount_paise is None:
                status, code = "REJECTED", "INVALID_AMOUNT"
            else:
                ctx = InvoiceSubmission(self.conn, now, vendor_id, po, invoice_no, amount_paise)
                decision = evaluate("invoice", self.rules, ctx)
                status, code = ("REJECTED", decision.code) if decision.outcome == REJECT else ("PAID", None)

            invoice_id = self.new_invoice_id()  # every invoice is stored, rejected ones included
            self.conn.execute(
                "INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    invoice_id,
                    vendor_id,
                    po_id,
                    invoice_no,
                    str(amount),
                    amount_paise,
                    iso(now),
                    status,
                    code,
                    iso(now) if status == "PAID" else None,
                ),
            )
            http = 201 if status == "PAID" else 422
            self._log(now, "POST /v1/invoices", invoice_id, http, code or status)
            return ProcurementResult(invoice_id, status, code, http)

    # ------------------------------------------------------------------ approval routing

    def _next_level(self, po: sqlite3.Row) -> str | None:
        done = {
            r["level"]
            for r in self.conn.execute("SELECT level FROM po_approvals WHERE po_id = ?", (po["po_id"],))
        }
        for level in po["required_levels"].split(","):
            if level not in done:
                return level
        return None

    def _designated_approver(self, po: sqlite3.Row, level: str) -> str | None:
        requester = self._employee(po["requester_id"])
        if level == "L1":
            return requester["manager_id"]  # the requester's team lead
        head = self.conn.execute(
            "SELECT emp_id FROM employees WHERE dept = ? AND role = 'dept_head'", (requester["dept"],)
        ).fetchone()
        return head["emp_id"] if head else None

    def _may_act_for(self, acting_user_id: str, approver_id: str | None, level: str, now: datetime) -> bool:
        if approver_id is None:
            return False
        if acting_user_id == approver_id:
            return True
        if not self.config["DELEGATION_ENABLED"]:
            return False
        today = now.date().isoformat()
        delegation = self.conn.execute(
            "SELECT 1 FROM delegations WHERE delegator_id = ? AND delegate_id = ? AND scope = ?"
            " AND start_date <= ? AND end_date >= ?",
            (approver_id, acting_user_id, f"PO_{level}", today, today),
        ).fetchone()
        return delegation is not None

    # ------------------------------------------------------------------ helpers

    def _employee(self, emp_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM employees WHERE emp_id = ?", (emp_id,)).fetchone()

    def _refuse(self, now, endpoint, ref, http_status, code) -> ProcurementResult:
        self._log(now, endpoint, ref, http_status, code)
        return ProcurementResult(ref, "REJECTED", code, http_status)

    def _log(self, now, endpoint, ref, http_status, result_code) -> None:
        self.conn.execute(
            "INSERT INTO api_logs (ts, service, endpoint, request_ref, idempotency_key, http_status,"
            " result_code, latency_ms, config_version) VALUES (?, ?, ?, ?, NULL, ?, ?, 45, ?)",
            (iso(now), SERVICE, endpoint, ref, http_status, result_code, self.config["config_version"]),
        )

    def _next_id(self, table: str, column: str, prefix: str) -> str:
        sql = f"SELECT MAX(CAST(substr({column}, {len(prefix) + 1}) AS INTEGER)) FROM {table}"
        last = self.conn.execute(sql).fetchone()[0]
        return f"{prefix}{(last or 0) + 1}"


def _parse_amount(amount) -> int | None:
    """Paise for a plain positive amount with at most 2 decimals, else None."""
    if not isinstance(amount, str) or not _AMOUNT_TEXT.fullmatch(amount) or Decimal(amount) <= 0:
        return None
    return int(Decimal(amount) * 100)


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (IST, +05:30)")
