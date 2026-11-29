"""World generator, part 3: replay the seeded incidents through Voltaro's real services.

WORLD_SPEC §13.1: history is never hand-written. Every refund request, chargeback, PO,
approval and invoice is sent to the real enterprise services, in time order, and the
services decide the outcomes. The only direct inserts are customers, orders and payments,
which Voltaro's code base has no service for.
"""

import random
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from faker import Faker
from services.procurement_service import ProcurementService
from services.refund_backoffice import RefundBackOffice
from services.refund_service import RefundService

from .catalogue import insert_customers, items_for, make_customer
from .ids import IdPool
from .seeds import ProcurementSeeds, RefundSeeds

NORMAL_GATEWAY_LATENCY_MS = 150
PO_DESCRIPTIONS = {
    "IT hardware": "Laptops and peripherals",
    "Stationery": "Office stationery",
    "Housekeeping": "Housekeeping services",
    "Logistics": "Courier and freight charges",
    "Printing": "Printing and signage",
    "Electrical": "Electrical maintenance supplies",
    "Furniture": "Office furniture",
    "Facility services": "Facility maintenance",
    "Catering": "Pantry and catering",
    "Security services": "Security staffing",
    "Telecom": "Telecom and internet",
    "Marketing services": "Marketing campaign services",
}


@dataclass
class IdPools:
    """One random ID pool per table (WORLD_SPEC §1.1), with the spec's fixed IDs reserved."""

    customers: IdPool
    orders: IdPool
    refunds: IdPool
    chargebacks: IdPool
    pos: IdPool
    approvals: IdPool
    invoices: IdPool


def make_pools(rng: random.Random) -> IdPools:
    return IdPools(
        customers=IdPool("CUST-", 1, 600, rng, reserved=("CUST-118", "CUST-217")),
        orders=IdPool("ORD-", 1001, 7000, rng, reserved=("ORD-3091",)),
        refunds=IdPool("RF-", 1, 1200, rng, reserved=("RF-882", "RF-905")),
        chargebacks=IdPool("CB-", 1, 80, rng),
        pos=IdPool("PO-", 1, 900, rng),
        approvals=IdPool("APR-", 1, 1300, rng),
        invoices=IdPool("INVC-", 1, 1000, rng),
    )


@dataclass
class SeededLabels:
    """Hidden answer-key mapping: seed tag -> the real ID it received (goes to eval/, never to world/)."""

    customers: dict[str, str] = field(default_factory=dict)  # incident -> CUST-n
    orders: dict[str, str] = field(default_factory=dict)  # incident -> ORD-n
    refunds: dict[str, str] = field(default_factory=dict)  # A1#2 / RF-905 -> RF-n
    chargebacks: dict[str, str] = field(default_factory=dict)  # incident -> CB-n
    pos: dict[str, str] = field(default_factory=dict)  # P1-3/2 -> PO-n
    invoices: dict[str, str] = field(default_factory=dict)  # P2-1#3 -> INVC-n


def rupees_text(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


def build_seeded_history(
    conn: sqlite3.Connection,
    config_dir: str | Path,
    refunds: RefundSeeds,
    procurement: ProcurementSeeds,
    pools: IdPools,
    rng: random.Random,
    fake: Faker,
) -> SeededLabels:
    """Create the seeded customers and orders, then replay every seeded event in time order."""
    labels = SeededLabels()
    _create_customers_and_orders(conn, refunds, pools, rng, fake, labels)

    refund_service = RefundService(conn, config_dir, new_refund_id=pools.refunds)
    back_office = RefundBackOffice(conn, config_dir, new_chargeback_id=pools.chargebacks)
    purchasing = ProcurementService(
        conn, config_dir, new_po_id=pools.pos, new_approval_id=pools.approvals, new_invoice_id=pools.invoices
    )
    vendor_category = dict(conn.execute("SELECT vendor_id, category FROM vendors"))
    keys: dict[tuple[str, str], str] = {}  # (incident, key label) -> a real idempotency key

    def key_for(incident: str, label: str) -> str:
        if (incident, label) not in keys:
            keys[(incident, label)] = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        return keys[(incident, label)]

    for _, _, action in sorted(_timeline(refunds, procurement), key=lambda event: event[:2]):
        kind, seed = action
        if kind == "refund":
            if seed.refund_id:
                pools.refunds.queue(seed.refund_id)
            if seed.gateway_timeout:
                refund_service.gateway_latency_ms = rng.randint(5000, 9000)
            result = refund_service.request_refund(
                now=seed.at,
                customer_id=labels.customers[seed.incident],
                order_id=labels.orders[seed.incident],
                amount=seed.amount,
                destination="original",
                idempotency_key=key_for(seed.incident, seed.key_label),
                channel=seed.channel,
                raised_by=seed.raised_by,
                assigned_to=seed.assigned_to,
            )
            refund_service.gateway_latency_ms = NORMAL_GATEWAY_LATENCY_MS
            labels.refunds[seed.tag] = result.refund_id
        elif kind == "chargeback_open":
            labels.chargebacks[seed.incident] = back_office.open_chargeback(
                now=seed.opened_at,
                order_id=labels.orders[seed.incident],
                amount=rupees_text(seed.amount_paise),
            )
        elif kind == "chargeback_resolve":
            back_office.resolve_chargeback(
                now=seed.resolved_at, chargeback_id=labels.chargebacks[seed.incident], outcome=seed.outcome
            )
        elif kind == "po_create":
            result = purchasing.create_po(
                now=seed.created_at,
                requester_id=seed.requester_id,
                vendor_id=seed.vendor_id,
                amount=seed.amount,
                description=seed.description or PO_DESCRIPTIONS[vendor_category[seed.vendor_id]],
            )
            labels.pos[seed.tag] = result.ref
        elif kind == "po_approve":
            purchasing.approve_po(
                now=seed.l1_at, acting_user_id=seed.l1_acting_user, po_id=labels.pos[seed.tag], level="L1"
            )
        elif kind == "invoice":
            result = purchasing.submit_invoice(
                now=seed.at,
                vendor_id=seed.vendor_id,
                po_id=labels.pos[seed.po_tag],
                invoice_no=seed.invoice_no,
                amount=seed.amount,
            )
            labels.invoices[seed.tag] = result.ref
    return labels


def _timeline(refunds: RefundSeeds, procurement: ProcurementSeeds) -> list[tuple[datetime, int, tuple]]:
    """Every seeded event as (time, tie-breaker, (kind, seed)); the tie-breaker keeps spec order."""
    events = []
    for cb in refunds.chargebacks:
        events.append((cb.opened_at, ("chargeback_open", cb)))
        if cb.resolved_at is not None:
            events.append((cb.resolved_at, ("chargeback_resolve", cb)))
    events += [(r.at, ("refund", r)) for r in refunds.refunds]
    for po in procurement.pos:
        events.append((po.created_at, ("po_create", po)))
        events.append((po.l1_at, ("po_approve", po)))
    events += [(inv.at, ("invoice", inv)) for inv in procurement.invoices]
    return [(moment, n, action) for n, (moment, action) in enumerate(events)]


def _create_customers_and_orders(conn, refunds, pools, rng, fake, labels) -> None:
    first_order: dict[str, datetime] = {}  # fixed customer -> their earliest seeded order
    for order in refunds.orders:
        if order.customer_id:
            first_order[order.customer_id] = min(
                first_order.get(order.customer_id, order.placed_at), order.placed_at
            )

    customers, created = [], set()
    for order in refunds.orders:
        if order.customer_id is None:  # a fresh customer who appears in no other incident
            customer_id, first_seen = pools.customers(), order.placed_at
        else:  # a fixed customer from the spec; reserved, so the pool never hands it out
            customer_id, first_seen = order.customer_id, first_order[order.customer_id]
        if customer_id not in created:
            joined = first_seen - timedelta(days=rng.randint(20, 400))
            customers.append(make_customer(customer_id, joined, fake, rng))
            created.add(customer_id)
        labels.customers[order.incident] = customer_id
    insert_customers(conn, customers)

    with conn:
        for order in refunds.orders:
            if order.order_id:
                pools.orders.queue(order.order_id)
            order_id = pools.orders()
            labels.orders[order.incident] = order_id
            conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, 'DELIVERED', ?)",
                (
                    order_id,
                    labels.customers[order.incident],
                    order.placed_at.isoformat(timespec="seconds"),
                    order.delivered_at.isoformat(timespec="seconds"),
                    order.paid_paise,
                    order.items or items_for(order.paid_paise, rng),
                ),
            )
            conn.execute(
                "INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "PAY-" + order_id.removeprefix("ORD-"),
                    order_id,
                    order.method,
                    order.paid_paise,
                    order.placed_at.isoformat(timespec="seconds"),
                    f"TXN{rng.getrandbits(40):010X}",
                ),
            )
