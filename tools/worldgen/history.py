"""World generator, part 3: plan the history, then replay it through Voltaro's real services.

WORLD_SPEC §13.1: history is never hand-written. Every refund request, chargeback, PO,
approval and invoice is sent to the real enterprise services, in time order, and the
services decide the outcomes. The only direct inserts are customers, orders and payments,
which Voltaro's code base has no service for.

Planning and execution are separate so that the seeded incidents and the background
business can be merged into ONE timeline. Rows are then stored strictly in time order:
SQLite's hidden rowid and api_logs.log_id reveal insertion order, so inserting the seeded
records first would point the agent straight at the answers.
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

from .catalogue import Customer, insert_customers, items_for, make_customer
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


# --------------------------------------------------------------------------- ids and labels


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


# --------------------------------------------------------------------------- plans


@dataclass(frozen=True)
class Event:
    """One thing that happens at one moment, sent to a service when the plan is executed.

    `ref` is a planning-time name ("seed:A1#2", "bg:po:17") for the record the event creates,
    or for the record it acts on; the executor maps refs to the real IDs the services return.
    """

    at: datetime
    kind: str
    ref: str
    data: dict


@dataclass
class Plan:
    customers: list[Customer] = field(default_factory=list)
    orders: list[tuple] = field(default_factory=list)  # rows for the orders table
    payments: list[tuple] = field(default_factory=list)  # rows for the payments table
    events: list[Event] = field(default_factory=list)


def rupees_text(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


def new_key(rng: random.Random) -> str:
    """A random (but seeded) idempotency key, like the ones a real client app would send."""
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def add_order(plan: Plan, order_id: str, customer_id: str, placed, delivered, paid_paise, method, items, rng):
    """Append an order and its single payment to a plan. `delivered` may be None (in transit)."""
    status = "DELIVERED" if delivered is not None else "IN_TRANSIT"
    placed_text = placed.isoformat(timespec="seconds")
    delivered_text = delivered.isoformat(timespec="seconds") if delivered is not None else None
    plan.orders.append((order_id, customer_id, placed_text, delivered_text, paid_paise, status, items))
    payment_id = "PAY-" + order_id.removeprefix("ORD-")
    reference = f"TXN{rng.getrandbits(40):010X}"
    plan.payments.append((payment_id, order_id, method, paid_paise, placed_text, reference))


# --------------------------------------------------------------------------- seeded plan


def plan_seeded(
    refunds: RefundSeeds,
    procurement: ProcurementSeeds,
    pools: IdPools,
    rng: random.Random,
    fake: Faker,
    vendor_category: dict[str, str],
) -> tuple[Plan, SeededLabels]:
    plan, labels = Plan(), SeededLabels()

    first_order: dict[str, datetime] = {}  # fixed customer -> their earliest seeded order
    for order in refunds.orders:
        if order.customer_id:
            first_order[order.customer_id] = min(
                first_order.get(order.customer_id, order.placed_at), order.placed_at
            )
    created = set()
    for order in refunds.orders:
        if order.customer_id is None:  # a fresh customer who appears in no other incident
            customer_id, first_seen = pools.customers(), order.placed_at
        else:  # a fixed customer from the spec; reserved, so the pool never hands it out
            customer_id, first_seen = order.customer_id, first_order[order.customer_id]
        if customer_id not in created:
            joined = first_seen - timedelta(days=rng.randint(20, 400))
            plan.customers.append(make_customer(customer_id, joined, fake, rng))
            created.add(customer_id)
        labels.customers[order.incident] = customer_id

        if order.order_id:
            pools.orders.queue(order.order_id)
        order_id = pools.orders()
        labels.orders[order.incident] = order_id
        items = order.items or items_for(order.paid_paise, rng)
        add_order(
            plan,
            order_id,
            customer_id,
            order.placed_at,
            order.delivered_at,
            order.paid_paise,
            order.method,
            items,
            rng,
        )

    keys: dict[tuple[str, str], str] = {}
    for r in refunds.refunds:
        if (r.incident, r.key_label) not in keys:
            keys[(r.incident, r.key_label)] = new_key(rng)
        latency = rng.randint(5000, 9000) if r.gateway_timeout else NORMAL_GATEWAY_LATENCY_MS
        data = {
            "customer_id": labels.customers[r.incident],
            "order_id": labels.orders[r.incident],
            "amount": r.amount,
            "destination": "original",
            "idempotency_key": keys[(r.incident, r.key_label)],
            "channel": r.channel,
            "raised_by": r.raised_by,
            "assigned_to": r.assigned_to,
            "fixed_id": r.refund_id,
            "gateway_latency_ms": latency,
        }
        plan.events.append(Event(r.at, "refund", f"seed:{r.tag}", data))

    for cb in refunds.chargebacks:
        ref = f"seed:cb:{cb.incident}"
        data = {"order_id": labels.orders[cb.incident], "amount": rupees_text(cb.amount_paise)}
        plan.events.append(Event(cb.opened_at, "chargeback_open", ref, data))
        if cb.resolved_at is not None:
            plan.events.append(Event(cb.resolved_at, "chargeback_resolve", ref, {"outcome": cb.outcome}))

    for po in procurement.pos:
        ref = f"seed:po:{po.tag}"
        data = {
            "requester_id": po.requester_id,
            "vendor_id": po.vendor_id,
            "amount": po.amount,
            "description": po.description or PO_DESCRIPTIONS[vendor_category[po.vendor_id]],
        }
        plan.events.append(Event(po.created_at, "po_create", ref, data))
        plan.events.append(Event(po.l1_at, "po_approve", ref, {"actor": po.l1_acting_user, "level": "L1"}))

    for inv in procurement.invoices:
        data = {
            "vendor_id": inv.vendor_id,
            "po_ref": f"seed:po:{inv.po_tag}",
            "invoice_no": inv.invoice_no,
            "amount": inv.amount,
        }
        plan.events.append(Event(inv.at, "invoice", f"seed:inv:{inv.tag}", data))
    return plan, labels


# --------------------------------------------------------------------------- execution


def execute(conn: sqlite3.Connection, config_dir: str | Path, plans: list[Plan], pools: IdPools) -> dict:
    """Insert every plan's rows and run every event through the services, all in time order.

    Returns {ref: real id} for every record an event created.
    """
    customers = sorted((c for p in plans for c in p.customers), key=lambda c: (c.created_at, c.customer_id))
    insert_customers(conn, customers)
    with conn:
        orders = sorted((o for p in plans for o in p.orders), key=lambda o: (o[2], o[0]))
        conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)", orders)
        payments = sorted((pay for p in plans for pay in p.payments), key=lambda pay: (pay[4], pay[0]))
        conn.executemany("INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)", payments)

    refund_service = RefundService(conn, config_dir, new_refund_id=pools.refunds)
    back_office = RefundBackOffice(conn, config_dir, new_chargeback_id=pools.chargebacks)
    purchasing = ProcurementService(
        conn, config_dir, new_po_id=pools.pos, new_approval_id=pools.approvals, new_invoice_id=pools.invoices
    )
    ids: dict[str, str] = {}
    events = sorted((e for p in plans for e in p.events), key=lambda e: e.at)  # stable: ties keep plan order
    for e in events:
        d = e.data
        if e.kind == "refund":
            if d["fixed_id"]:
                pools.refunds.queue(d["fixed_id"])
            refund_service.gateway_latency_ms = d["gateway_latency_ms"]
            result = refund_service.request_refund(
                now=e.at,
                customer_id=d["customer_id"],
                order_id=d["order_id"],
                amount=d["amount"],
                destination=d["destination"],
                idempotency_key=d["idempotency_key"],
                channel=d["channel"],
                raised_by=d["raised_by"],
                assigned_to=d["assigned_to"],
            )
            ids[e.ref] = result.refund_id
        elif e.kind == "refund_decision":
            decide = back_office.approve_refund if d["approve"] else back_office.reject_refund
            decide(now=e.at, manager_id=d["manager_id"], refund_id=ids[e.ref])
        elif e.kind == "chargeback_open":
            ids[e.ref] = back_office.open_chargeback(now=e.at, order_id=d["order_id"], amount=d["amount"])
        elif e.kind == "chargeback_resolve":
            back_office.resolve_chargeback(now=e.at, chargeback_id=ids[e.ref], outcome=d["outcome"])
        elif e.kind == "po_create":
            result = purchasing.create_po(
                now=e.at,
                requester_id=d["requester_id"],
                vendor_id=d["vendor_id"],
                amount=d["amount"],
                description=d["description"],
            )
            ids[e.ref] = result.ref
        elif e.kind == "po_approve":
            purchasing.approve_po(now=e.at, acting_user_id=d["actor"], po_id=ids[e.ref], level=d["level"])
        elif e.kind == "po_reject":
            purchasing.reject_po(now=e.at, acting_user_id=d["actor"], po_id=ids[e.ref])
        elif e.kind == "invoice":
            result = purchasing.submit_invoice(
                now=e.at,
                vendor_id=d["vendor_id"],
                po_id=ids[d["po_ref"]],
                invoice_no=d["invoice_no"],
                amount=d["amount"],
            )
            ids[e.ref] = result.ref
        else:
            raise ValueError(f"unknown event kind {e.kind!r}")
    refund_service.gateway_latency_ms = NORMAL_GATEWAY_LATENCY_MS
    return ids


def seeded_labels_from(labels: SeededLabels, ids: dict) -> SeededLabels:
    """Fill in the IDs that only exist after execution (refunds, chargebacks, POs, invoices)."""
    for ref, real_id in ids.items():
        if not ref.startswith("seed:"):
            continue
        name = ref.removeprefix("seed:")
        if name.startswith("cb:"):
            labels.chargebacks[name.removeprefix("cb:")] = real_id
        elif name.startswith("po:"):
            labels.pos[name.removeprefix("po:")] = real_id
        elif name.startswith("inv:"):
            labels.invoices[name.removeprefix("inv:")] = real_id
        else:
            labels.refunds[name] = real_id
    return labels


def build_seeded_history(
    conn: sqlite3.Connection,
    config_dir: str | Path,
    refunds: RefundSeeds,
    procurement: ProcurementSeeds,
    pools: IdPools,
    rng: random.Random,
    fake: Faker,
) -> SeededLabels:
    """Seeded incidents only (no background business): plan, then execute."""
    vendor_category = dict(conn.execute("SELECT vendor_id, category FROM vendors"))
    plan, labels = plan_seeded(refunds, procurement, pools, rng, fake, vendor_category)
    return seeded_labels_from(labels, execute(conn, config_dir, [plan], pools))
