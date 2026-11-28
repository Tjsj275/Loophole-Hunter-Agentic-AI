"""World generator, part 2: the seeded incidents, read straight from WORLD_SPEC.md.

The spec's `seeds_refunds` and `seeds_procurement` YAML blocks are the answer key. This
module reads them from the spec itself (so there is no second copy that could drift)
and turns them into typed, timezone-aware records for the history builder.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import yaml

IST = timezone(timedelta(hours=5, minutes=30))
PLACED_TIME = (10, 0)  # the spec gives order dates only; orders are placed at 10:00 IST
DELIVERED_TIME = (9, 0)  # and delivered at 09:00 IST (before any same-day refund request)


# --------------------------------------------------------------------------- refund side


@dataclass(frozen=True)
class SeedOrder:
    incident: str  # A1 ... H3
    group: str  # A ... H
    customer_id: str | None  # a fixed id (CUST-118, CUST-217) or None for a fresh customer
    order_id: str | None  # a fixed id (ORD-3091) or None
    placed_at: datetime
    delivered_at: datetime
    paid_paise: int
    method: str
    items: str | None  # fixed item text, or None (the generator picks catalogue items)


@dataclass(frozen=True)
class SeedRefund:
    tag: str  # A1#1, A1#2, ..., or the fixed id for follow-ups (RF-905)
    incident: str
    at: datetime
    amount: str  # exactly as the customer or agent typed it
    key_label: str  # k1, k2, ...; equal labels in one incident = the same idempotency key
    channel: str
    refund_id: str | None  # a fixed id (RF-882, RF-905) or None
    raised_by: str | None
    assigned_to: str | None
    gateway_timeout: bool  # the payout of this request times out (C1-C3, first attempt)


@dataclass(frozen=True)
class SeedChargeback:
    incident: str
    opened_at: datetime
    amount_paise: int
    resolved_at: datetime | None
    outcome: str | None


@dataclass(frozen=True)
class RefundSeeds:
    orders: tuple[SeedOrder, ...]
    refunds: tuple[SeedRefund, ...]
    chargebacks: tuple[SeedChargeback, ...]


# --------------------------------------------------------------------------- procurement side


@dataclass(frozen=True)
class SeedPO:
    tag: str  # P1-1/1, P1-1/2, P2-1/1, N-3/1, ...
    incident: str
    requester_id: str
    vendor_id: str
    created_at: datetime
    amount: str
    description: str | None
    l1_acting_user: str
    l1_at: datetime
    violating: bool
    intent: str | None  # P1 only: suspected | benign


@dataclass(frozen=True)
class SeedInvoice:
    tag: str  # P2-1#1, ...
    incident: str
    po_tag: str
    vendor_id: str
    invoice_no: str
    amount: str
    at: datetime
    expected_status: str  # PAID | REJECTED
    expected_code: str | None
    violating: bool


@dataclass(frozen=True)
class ProcurementSeeds:
    pos: tuple[SeedPO, ...]
    invoices: tuple[SeedInvoice, ...]


# --------------------------------------------------------------------------- loading


def read_spec_block(spec_path: str | Path, name: str) -> dict:
    """Return the YAML block between <!-- BEGIN name --> and <!-- END name --> in the spec."""
    text = Path(spec_path).read_text(encoding="utf-8")
    match = re.search(rf"<!-- BEGIN {name} -->\s*```yaml\n(.*?)```\s*<!-- END {name} -->", text, re.S)
    if match is None:
        raise ValueError(f"block {name!r} not found in {spec_path}")
    return yaml.safe_load(match.group(1))


def ist(text: str, time_of_day: tuple[int, int] | None = None) -> datetime:
    """'2026-06-09T12:10' or '2026-06-09' (+ a time of day) -> an IST-aware datetime."""
    moment = datetime.fromisoformat(str(text))
    if time_of_day is not None and "T" not in str(text):
        moment = moment.replace(hour=time_of_day[0], minute=time_of_day[1])
    return moment.replace(tzinfo=IST)


def paise(amount: str) -> int:
    return int(Decimal(str(amount)) * 100)


def load_refund_seeds(spec_path: str | Path) -> RefundSeeds:
    block = read_spec_block(spec_path, "seeds_refunds")
    orders, refunds, chargebacks = [], [], []
    for group, incidents in block["groups"].items():
        for inc in incidents:
            orders.append(
                SeedOrder(
                    incident=inc["id"],
                    group=group,
                    customer_id=None if inc["customer"] == "new" else inc["customer"],
                    order_id=inc.get("order_id"),
                    placed_at=ist(inc["placed"], PLACED_TIME),
                    delivered_at=ist(inc["delivered"], DELIVERED_TIME),
                    paid_paise=paise(inc["paid"]),
                    method=inc.get("method", "UPI"),
                    items=inc.get("items"),
                )
            )
            for n, req in enumerate(inc["requests"], start=1):
                refunds.append(
                    SeedRefund(
                        tag=f"{inc['id']}#{n}",
                        incident=inc["id"],
                        at=ist(req["at"]),
                        amount=req["amount"],
                        key_label=req["key"],
                        channel="self_service",
                        refund_id=inc.get("refund_id") if n == 1 else None,
                        raised_by=None,
                        assigned_to=None,
                        gateway_timeout=bool(inc.get("gateway_timeout_first")) and n == 1,
                    )
                )
            for follow in inc.get("followups", []):
                refunds.append(
                    SeedRefund(
                        tag=follow["refund_id"],
                        incident=inc["id"],
                        at=ist(follow["at"]),
                        amount=follow["amount"],
                        key_label=follow["key"],
                        channel=follow["channel"],
                        refund_id=follow["refund_id"],
                        raised_by=follow["raised_by"],
                        assigned_to=follow["assigned_to"],
                        gateway_timeout=False,
                    )
                )
            if cb := inc.get("chargeback"):
                chargebacks.append(
                    SeedChargeback(
                        incident=inc["id"],
                        opened_at=ist(cb["opened"]),
                        amount_paise=paise(cb["amount"]),
                        resolved_at=ist(cb["resolved"]) if cb["resolved"] else None,
                        outcome=cb["outcome"],
                    )
                )
    return RefundSeeds(tuple(orders), tuple(refunds), tuple(chargebacks))


def load_procurement_seeds(spec_path: str | Path) -> ProcurementSeeds:
    block = read_spec_block(spec_path, "seeds_procurement")
    pos, invoices = [], []

    def add_po(incident, n, requester, vendor, po, intent=None):
        tag = f"{incident}/{n}"
        pos.append(
            SeedPO(
                tag=tag,
                incident=incident,
                requester_id=requester,
                vendor_id=vendor,
                created_at=ist(po["created"]),
                amount=po["amount"],
                description=po.get("description"),
                l1_acting_user=po["l1"]["acting"],
                l1_at=ist(po["l1"]["at"]),
                violating=bool(po.get("violating")),
                intent=intent,
            )
        )
        return tag

    incidents = block["incidents"]
    for inc in incidents["P1"]:
        for n, po in enumerate(inc["pos"], start=1):
            add_po(inc["id"], n, inc["requester"], inc["vendor"], po, inc["intent"])
    for inc in incidents["P3"]:
        add_po(inc["id"], 1, inc["requester"], inc["vendor"], inc["po"])
    for inc in incidents["P2"]:
        po_tag = add_po(inc["id"], 1, inc["requester"], inc["vendor"], inc["po"])
        for n, inv in enumerate(inc["invoices"], start=1):
            status, _, code = inv["expect"].partition("_")  # e.g. REJECTED_DUPLICATE_INVOICE
            invoices.append(
                SeedInvoice(
                    tag=f"{inc['id']}#{n}",
                    incident=inc["id"],
                    po_tag=po_tag,
                    vendor_id=inc["vendor"],
                    invoice_no=inv["invoice_no"],
                    amount=inv["amount"],
                    at=ist(inv["at"]),
                    expected_status=status,
                    expected_code=code or None,
                    violating=bool(inv.get("violating")),
                )
            )
    for near in block["near_misses"]:
        for n, po in enumerate(near["pos"], start=1):
            add_po(near["id"], n, near["requester"], po["vendor"], po)
    return ProcurementSeeds(tuple(pos), tuple(invoices))
