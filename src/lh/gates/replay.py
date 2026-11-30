"""Behavioural replay: what would have happened if this configuration had always been in force?

Every request in Voltaro's history is sent again, at its original time and in its original
order, to the candidate configuration (WORLD_SPEC §19). Human decisions are repeated as they
were made. A FLIP is a request that ends differently now. Each flip is judged by the oracle:

    prevented     refused now, and it broke a rule (or would have): the change is working
    legit_blocked refused now, although it broke no rule: the change hurts honest people
    conformant    allowed now, and it breaks no rule: the change fixed an over-strict control
    violating     allowed now, and it breaks a rule: the change opens a hole
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from lh.core.money import to_rupee_str
from lh.sandbox import invariants
from lh.sandbox.invariants import Violation
from lh.sandbox.sandbox import Sandbox

_HISTORY_TABLES = ("po_approvals", "invoices", "purchase_orders", "chargebacks", "refunds", "api_logs")
_LEVEL = {"REJECTED": 0, "DEDUPLICATED": 0, "PENDING_APPROVAL": 1, "PAID": 2, "APPROVED": 2}


@dataclass(frozen=True)
class Flip:
    record: str  # RF-n, PO-n or INVC-n
    was: str
    now: str
    code: str | None  # the reason given now
    verdict: str  # prevented | legit_blocked | conformant | violating
    invariants: tuple[str, ...]  # the rules the verdict is about


@dataclass(frozen=True)
class ReplayResult:
    flips: tuple[Flip, ...]
    new_violations: tuple[Violation, ...]  # rule breaches that history did not contain

    def of(self, verdict: str) -> tuple[Flip, ...]:
        return tuple(flip for flip in self.flips if flip.verdict == verdict)


def replay(
    db_path: Path | None = None, config_dir: Path | None = None, repo_dir: Path | None = None
) -> ReplayResult:
    with Sandbox(db_path, config_dir, repo_dir) as past, Sandbox(db_path, config_dir, repo_dir) as box:
        with box.conn:
            for table in _HISTORY_TABLES:
                box.conn.execute(f"DELETE FROM {table}")
        repeated = _Replayer(past.conn, box).run()
        before, after = invariants.check(past.conn), invariants.check(box.conn)
        flips = _find_flips(past.conn, box.conn, repeated, before, after)
        return ReplayResult(flips, tuple(sorted(after - before)))


# --------------------------------------------------------------------------- sending it all again


class _Replayer:
    """Re-sends history. New records get their historical ids, so the two worlds can be compared."""

    def __init__(self, past: sqlite3.Connection, box: Sandbox):
        self.past, self.box = past, box
        self.outcome: dict[str, tuple[str, str | None]] = {}  # request id -> (status, reason) when sent

    def run(self) -> dict[str, tuple[str, str | None]]:
        for _, _, _, send, row in sorted(self._events(), key=lambda e: e[:3]):
            send(row)
        return self.outcome

    def _events(self):
        """(time, tie-break, rowid, how to send it, its row). Within one second, causes come first."""
        sources = [
            ("chargebacks", "opened_at", "1", self._open_chargeback),
            ("chargebacks", "resolved_at", "resolved_at IS NOT NULL", self._resolve_chargeback),
            ("refunds", "requested_at", "1", self._request_refund),
            ("refunds", "decided_at", "decided_at IS NOT NULL", self._decide_refund),
            ("purchase_orders", "created_at", "1", self._create_po),
            ("po_approvals", "approved_at", "level = 'L1'", self._approve_po),
            ("po_approvals", "approved_at", "level = 'L2'", self._approve_po),
            ("purchase_orders", "decided_at", "status = 'REJECTED'", self._reject_po),
            ("invoices", "submitted_at", "1", self._submit_invoice),
        ]
        for rank, (table, time_column, condition, send) in enumerate(sources):
            for row in self.past.execute(f"SELECT rowid AS n, * FROM {table} WHERE {condition}"):
                yield row[time_column], rank, row["n"], send, row

    def _open_chargeback(self, row) -> None:
        self.box.back_office.new_chargeback_id = lambda: row["chargeback_id"]
        self.box.back_office.open_chargeback(
            now=_time(row["opened_at"]), order_id=row["order_id"], amount=to_rupee_str(row["amount_paise"])
        )

    def _resolve_chargeback(self, row) -> None:
        self.box.back_office.resolve_chargeback(
            now=_time(row["resolved_at"]), chargeback_id=row["chargeback_id"], outcome=row["outcome"]
        )

    def _request_refund(self, row) -> None:
        self.box.refunds.new_refund_id = lambda: row["refund_id"]
        result = self.box.refunds.request_refund(
            now=_time(row["requested_at"]),
            customer_id=row["customer_id"],
            order_id=row["order_id"],
            amount=row["amount_text"],
            destination=row["destination"],
            idempotency_key=row["idempotency_key"],
            channel=row["channel"],
            raised_by=row["raised_by"],
            assigned_to=row["assigned_to"],
        )
        status = "DEDUPLICATED" if result.deduplicated else result.status
        self.outcome[row["refund_id"]] = (status, result.reason_code)

    def _decide_refund(self, row) -> None:
        """The manager's recorded decision; the service ignores it if nothing is pending any more."""
        approved = row["paid_at"] is not None
        decide = self.box.back_office.approve_refund if approved else self.box.back_office.reject_refund
        decide(now=_time(row["decided_at"]), manager_id=row["decided_by"], refund_id=row["refund_id"])

    def _create_po(self, row) -> None:
        self.box.purchasing.new_po_id = lambda: row["po_id"]
        result = self.box.purchasing.create_po(
            now=_time(row["created_at"]),
            requester_id=row["requester_id"],
            vendor_id=row["vendor_id"],
            amount=to_rupee_str(row["amount_paise"]),
            description=row["description"],
        )
        self.outcome[row["po_id"]] = (result.status, result.reason_code)

    def _approve_po(self, row) -> None:
        self.box.purchasing.new_approval_id = lambda: row["approval_id"]
        result = self.box.purchasing.approve_po(
            now=_time(row["approved_at"]),
            acting_user_id=row["acting_user_id"],
            po_id=row["po_id"],
            level=row["level"],
        )
        if result.status == "REJECTED":  # this approval was refused: remember why the PO is stuck
            self.outcome[row["po_id"]] = (self.outcome[row["po_id"]][0], result.reason_code)

    def _reject_po(self, row) -> None:
        """Voltaro does not record who rejected a PO, so the designated approver does it again."""
        approved_l1 = self.past.execute("SELECT 1 FROM po_approvals WHERE po_id = ?", (row["po_id"],))
        if approved_l1.fetchone() is None:
            sql = "SELECT manager_id FROM employees WHERE emp_id = ?"
        else:
            sql = (
                "SELECT h.emp_id FROM employees h JOIN employees r USING (dept)"
                " WHERE r.emp_id = ? AND h.role = 'dept_head'"
            )
        approver = self.past.execute(sql, (row["requester_id"],)).fetchone()[0]
        self.box.purchasing.reject_po(
            now=_time(row["decided_at"]), acting_user_id=approver, po_id=row["po_id"]
        )

    def _submit_invoice(self, row) -> None:
        self.box.purchasing.new_invoice_id = lambda: row["invoice_id"]
        result = self.box.purchasing.submit_invoice(
            now=_time(row["submitted_at"]),
            vendor_id=row["vendor_id"],
            po_id=row["po_id"],
            invoice_no=row["invoice_no"],
            amount=row["amount_text"],
        )
        self.outcome[row["invoice_id"]] = (result.status, result.reason_code)


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


# --------------------------------------------------------------------------- comparing the two worlds


def _final(conn: sqlite3.Connection) -> dict[str, tuple[str, str | None]]:
    """Every request's final (status, reason)."""
    rows = conn.execute(
        "SELECT refund_id, status, reason_code FROM refunds"
        " UNION ALL SELECT po_id, status, NULL FROM purchase_orders"
        " UNION ALL SELECT invoice_id, status, reason_code FROM invoices"
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def _rules_broken(violations) -> dict[str, set[str]]:
    """Record id -> the invariants it is at fault for."""
    broken: dict[str, set[str]] = {}
    for violation in violations:
        for record in violation.records:
            broken.setdefault(record, set()).add(violation.invariant)
    return broken


def _find_flips(past, replayed, outcome, before, after) -> tuple[Flip, ...]:
    final = _final(replayed)
    broke, breaks = _rules_broken(before), _rules_broken(after)
    flips = []
    for record, (was, _) in _final(past).items():
        now, code = final.get(record, outcome[record])
        if now == was:
            continue
        code = code or outcome[record][1]
        if _LEVEL[now] > _LEVEL[was]:
            rules = breaks.get(record, set())
            verdict = "violating" if rules else "conformant"
        else:
            rules = broke.get(record, set()) or _would_break(past, replayed, record, was)
            verdict = "prevented" if rules else "legit_blocked"
        flips.append(Flip(record, was, now, code, verdict, tuple(sorted(rules))))
    return tuple(flips)


def _would_break(past, replayed, record: str, was: str) -> set[str]:
    """A refund that was waiting for a manager: what if the manager had approved it?

    Asked in the replayed world, inside a savepoint that is always undone.
    """
    if was != "PENDING_APPROVAL" or not record.startswith("RF-"):
        return set()
    replayed.execute("SAVEPOINT what_if")
    try:
        replayed.execute(
            "UPDATE refunds SET status = 'PAID', paid_at = requested_at WHERE refund_id = ?", (record,)
        )
        return _rules_broken(invariants.check(replayed)).get(record, set())
    finally:
        replayed.execute("ROLLBACK TO what_if")
        replayed.execute("RELEASE what_if")
