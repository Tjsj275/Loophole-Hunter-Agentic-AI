"""Investigate one refund: what happened, should it have been allowed, why not, what now? (SC-06)

Every fact is a claim with a citation (a database query, a document quote or a config value) and
is checked by the evidence ledger before it is reported. The policy is applied by code, version
by version, exactly as the oracle does; the model is not asked for its opinion.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from lh.core.money import format_inr
from lh.knowledge.evidence import Claim, ConfigValue, DatabaseQuery, DocumentQuote, Ledger
from lh.knowledge.graph import KnowledgeGraph
from lh.sandbox.invariants import (
    POLICY_V3_FROM,
    REFUND_WINDOW_DAYS,
    SELF_SERVICE_LIMIT_V2,
    SELF_SERVICE_LIMIT_V3,
)


@dataclass
class Investigation:
    refund_id: str
    found: bool
    eligible: bool | None = None
    checks: list[str] = field(default_factory=list)  # the policy checks, one per line
    root_cause: str | None = None
    pending: list[str] = field(default_factory=list)  # other requests waiting on the same order
    similar: list[str] = field(default_factory=list)  # other refunds refused for the same wrong reason
    risk: str | None = None
    recommendation: str | None = None
    fix: dict | None = None  # the config change that would remove the root cause
    facts: list[dict] = field(default_factory=list)  # claims and their verified status


def investigate(refund_id: str, db_path: Path, graph: KnowledgeGraph) -> Investigation:
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return _investigate(conn, refund_id, db_path, graph)
    finally:
        conn.close()


def policy_check(conn: sqlite3.Connection, refund: sqlite3.Row) -> tuple[bool, list[str], int]:
    """Would the policy in force for this order have allowed this refund? (RP2/RP3 §4)"""
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (refund["order_id"],)).fetchone()
    v3 = order["placed_at"][:10] >= POLICY_V3_FROM
    limit = SELF_SERVICE_LIMIT_V3 if v3 else SELF_SERVICE_LIMIT_V2
    policy = "RP3" if v3 else "RP2"
    asked = date.fromisoformat(refund["requested_at"][:10])
    days = (asked - date.fromisoformat(order["delivered_at"][:10])).days if order["delivered_at"] else None
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) FROM refunds WHERE order_id = ? AND status = 'PAID'"
        " AND requested_at < ?",
        (order["order_id"], refund["requested_at"]),
    ).fetchone()[0]
    blocked = conn.execute(
        "SELECT 1 FROM chargebacks WHERE order_id = ? AND opened_at <= ? AND (resolved_at IS NULL"
        " OR resolved_at > ? OR outcome = 'merchant_lost')",
        (order["order_id"], refund["requested_at"], refund["requested_at"]),
    ).fetchone()
    amount = refund["amount_paise"] or 0
    results = [
        (f"order placed {order['placed_at'][:10]}: {policy} applies (RP3§1.2-1.3)", True),
        (
            f"requested on day {days} after delivery (limit {REFUND_WINDOW_DAYS}, {policy}§4.4)",
            days is not None and days <= REFUND_WINDOW_DAYS,
        ),
        (
            f"to the {refund['destination']} payment method ({policy}§4.1)",
            refund["destination"] == "original",
        ),
        (
            f"{format_inr(amount + refunded)} in total of {format_inr(order['amount_paid_paise'])}"
            f" paid ({policy}§4.3)",
            amount + refunded <= order["amount_paid_paise"],
        ),
        (f"no open or lost chargeback ({policy}§4.5)", blocked is None),
    ]
    if refund["channel"] == "self_service":
        results.append(
            (
                f"{format_inr(amount + refunded)} within the self-service limit {format_inr(limit)}"
                f" ({policy}§4.2)",
                amount + refunded <= limit,
            )
        )
    return all(ok for _, ok in results), [f"{'OK' if ok else 'NO'}: {text}" for text, ok in results], limit


def _investigate(conn, refund_id: str, db_path: Path, graph: KnowledgeGraph) -> Investigation:
    refund = conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if refund is None:
        return Investigation(refund_id, found=False)
    result = Investigation(refund_id, found=True)
    result.eligible, result.checks, limit = policy_check(conn, refund)
    order_id = refund["order_id"]
    claims = [
        Claim(
            text=f"{refund_id} asked for {refund['amount_text']} on {order_id} and was {refund['status']}"
            f" ({refund['reason_code']})",
            citations=(
                DatabaseQuery(
                    sql="SELECT amount_text, status, reason_code FROM refunds"
                    f" WHERE refund_id = '{refund_id}'",
                    expected=[[refund["amount_text"], refund["status"], refund["reason_code"]]],
                ),
            ),
        ),
        Claim(
            text=f"exactly one customer payment on {order_id}",
            citations=(
                DatabaseQuery(
                    sql=f"SELECT COUNT(*) FROM payments WHERE order_id = '{order_id}'", expected=[[1]]
                ),
            ),
        ),
    ]
    paid = conn.execute(
        "SELECT COUNT(*) FROM refunds WHERE order_id = ? AND status = 'PAID'", (order_id,)
    ).fetchone()[0]
    claims.append(
        Claim(
            text=f"{paid} refunds already paid on {order_id}",
            citations=(
                DatabaseQuery(
                    sql=f"SELECT COUNT(*) FROM refunds WHERE order_id = '{order_id}' AND status = 'PAID'",
                    expected=[[paid]],
                ),
            ),
        )
    )

    config = graph.configs["refund_service.yaml"]["SELF_SERVICE_REFUND_MAX"]
    if result.eligible and refund["reason_code"] == "EXCEEDS_SELF_SERVICE_LIMIT" and config * 100 < limit:
        result.root_cause = (
            f"SELF_SERVICE_REFUND_MAX is {config} in refund_service.yaml, but the policy for this order "
            f"allows {format_inr(limit)}; the update decided in MN-0922 was never made"
        )
        result.fix = {
            "op": "set_config",
            "file": "refund_service.yaml",
            "key": "SELF_SERVICE_REFUND_MAX",
            "from": config,
            "to": limit // 100,
        }
        claims += [
            Claim(
                text=f"the configured limit is {config}",
                citations=(
                    ConfigValue(file="refund_service.yaml", key="SELF_SERVICE_REFUND_MAX", value=config),
                ),
            ),
            Claim(
                text="policy v3 allows up to ₹10,000.00",
                citations=(DocumentQuote(ref="RP3§4.2", quote="up to a total of ₹10,000.00 per order"),),
            ),
            Claim(
                text="the config update was assigned and due before 1 October",
                citations=(
                    DocumentQuote(
                        ref="MN-0922§2",
                        quote="update refund-service config SELF_SERVICE_REFUND_MAX before 1 October",
                    ),
                ),
            ),
        ]

    pending = conn.execute(
        "SELECT refund_id, amount_paise, assigned_to, requested_at FROM refunds WHERE order_id = ?"
        " AND status = 'PENDING_APPROVAL' AND refund_id != ?",
        (order_id, refund_id),
    ).fetchall()
    result.pending = [
        f"{p['refund_id']} ({format_inr(p['amount_paise'])}, assigned to {p['assigned_to']},"
        f" waiting since {p['requested_at'][:10]})"
        for p in pending
    ]
    if pending:
        claims.append(
            Claim(
                text=f"{pending[0]['refund_id']} is waiting for approval on the same order",
                citations=(
                    DatabaseQuery(
                        sql=f"SELECT status FROM refunds WHERE refund_id = '{pending[0]['refund_id']}'",
                        expected=[["PENDING_APPROVAL"]],
                    ),
                ),
            )
        )
        both = (refund["amount_paise"] or 0) + pending[0]["amount_paise"]
        paid_total = conn.execute(
            "SELECT amount_paid_paise FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()[0]
        if both > paid_total:
            result.risk = (
                f"resubmitting {refund_id} and approving {pending[0]['refund_id']}"
                f" would refund {format_inr(both)}"
                f" on {format_inr(paid_total)} paid, and today's controls would not stop it"
            )

    if result.root_cause:
        for other in conn.execute(
            "SELECT * FROM refunds WHERE reason_code = 'EXCEEDS_SELF_SERVICE_LIMIT' AND refund_id != ?"
            " ORDER BY requested_at",
            (refund_id,),
        ):
            if policy_check(conn, other)[0]:
                result.similar.append(other["refund_id"])

    if result.eligible:
        action = (
            f"a refund manager approves {pending[0]['refund_id']} only"
            if pending
            else ("the refund is raised again as an assisted refund for a refund manager to approve")
        )
        result.recommendation = (
            f"{action} (a human action; the agent never pays out). Do not also resubmit {refund_id}. "
            "Fix the configuration through a change assessment."
        )
    ledger = Ledger(graph, db_path=db_path)
    result.facts = [{"claim": c.text, "status": ledger.verify(c).status} for c in claims]
    return result
