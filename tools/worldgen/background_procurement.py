"""World generator, part 5: Voltaro's ordinary purchasing (WORLD_SPEC §13.2).

About 800 honest purchase orders with correct approvals and ~900 vendor invoices. Like the
refund background, it must be clean: no background record may break a procurement
invariant (INV-P1 ... INV-P5), and none may change the outcome of a seeded incident.
"""

import math
import random
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from .background_refunds import HISTORY_END, HISTORY_START, moment
from .history import PO_DESCRIPTIONS, Event, Plan, rupees_text
from .org import Org
from .seeds import ProcurementSeeds

BACKGROUND_POS = 800
LAST_PO_DAY = date(2026, 11, 12)  # leaves time for every background PO to be decided
SECOND_APPROVAL = 5_000_000  # paise: ₹50,000.00 (PP2 §3.2)
AGGREGATION_DAYS = 7  # PP2 §3.3: the same day and the 6 days before
SEED_BUFFER_DAYS = 7  # keep background POs this far from seeded POs of the same requester + vendor
REJECTION_RATE = 0.03
SECOND_INVOICE_RATE = 0.24
RESERVED_NUMBERS = {"VEN-19": {42, 117}, "VEN-44": {310}}  # numbers the seeded P2 incidents use


def plan_background_procurement(rng: random.Random, org: Org, seeded: ProcurementSeeds) -> Plan:
    plan = Plan()
    manager = {e.emp_id: e.manager_id for e in org.employees}
    head = {e.dept: e.emp_id for e in org.employees if e.role == "dept_head"}
    dept = {e.emp_id: e.dept for e in org.employees}
    staff = [e.emp_id for e in org.employees if e.role == "staff"]
    vendors = {v.vendor_id: v for v in org.vendors}

    seeded_pairs = defaultdict(list)  # (requester, vendor) -> seeded creation dates
    for po in seeded.pos:
        seeded_pairs[(po.requester_id, po.vendor_id)].append(po.created_at.date())
    pair_days = defaultdict(list)  # (requester, vendor) -> creation dates of background POs

    def delegate_on(lead: str, day: date) -> str | None:
        for d in org.delegations:
            if d.delegator_id == lead and d.start_date <= day.isoformat() <= d.end_date:
                return d.delegate_id
        return None

    def is_delegating_staff(emp: str, day: date) -> bool:  # §13.2: delegates raise no POs then
        return any(
            d.delegate_id == emp and d.start_date <= day.isoformat() <= d.end_date for d in org.delegations
        )

    def too_close(requester: str, vendor: str, created: datetime) -> bool:
        """True if another PO of the same requester + vendor is within the aggregation window.

        Never placing two such POs close together means no background PO can ever be
        aggregated with another one (INV-P1), whatever the amounts or the order of drawing.
        Seeded POs get a slightly wider berth so no seeded outcome can change.
        """
        day = created.date()
        if any(abs((day - s).days) <= SEED_BUFFER_DAYS for s in seeded_pairs[(requester, vendor)]):
            return True
        return any(abs((day - other).days) < AGGREGATION_DAYS for other in pair_days[(requester, vendor)])

    last_po_moment = datetime.combine(LAST_PO_DAY, time(18, 0), tzinfo=HISTORY_START.tzinfo)
    invoice_counter = defaultdict(int)
    for n in range(1, BACKGROUND_POS + 1):
        while True:  # draw until the PO keeps every procurement rule
            created = _office_time(rng, moment(rng, HISTORY_START, last_po_moment))
            requester = rng.choice(staff)
            vendor = rng.choice(sorted(vendors))
            amount = _po_value(rng)
            if not is_delegating_staff(requester, created.date()) and not too_close(
                requester, vendor, created
            ):
                break
        pair_days[(requester, vendor)].append(created.date())
        ref = f"bg:po:{n}"
        description = PO_DESCRIPTIONS[vendors[vendor].category]
        plan.events.append(
            Event(
                created,
                "po_create",
                ref,
                {
                    "requester_id": requester,
                    "vendor_id": vendor,
                    "amount": rupees_text(amount),
                    "description": description,
                },
            )
        )

        # L1: the requester's team lead, or that lead's delegate (never the requester themself)
        l1_at = created + timedelta(minutes=rng.randint(60, 3 * 24 * 60))
        lead = manager[requester]
        stand_in = delegate_on(lead, l1_at.date())
        l1_actor = stand_in if stand_in and stand_in != requester and rng.random() < 0.5 else lead
        if rng.random() < REJECTION_RATE:
            plan.events.append(Event(l1_at, "po_reject", ref, {"actor": l1_actor}))
            continue
        plan.events.append(Event(l1_at, "po_approve", ref, {"actor": l1_actor, "level": "L1"}))
        decided = l1_at
        if amount >= SECOND_APPROVAL:  # L2: the department head, always a different person
            decided = l1_at + timedelta(minutes=rng.randint(60, 3 * 24 * 60))
            plan.events.append(
                Event(decided, "po_approve", ref, {"actor": head[dept[requester]], "level": "L2"})
            )

        # invoices: after approval, within the PO amount, numbered in the vendor's own format
        parts = _split(rng, amount) if rng.random() < SECOND_INVOICE_RATE else [amount]
        at = decided
        for part in parts:
            at = at + timedelta(days=rng.randint(2, 30), minutes=rng.randint(0, 600))
            if at > HISTORY_END:
                break  # not invoiced yet when the history ends
            number = _next_invoice_number(vendor, vendors[vendor].invoice_format, invoice_counter)
            data = {"vendor_id": vendor, "po_ref": ref, "invoice_no": number, "amount": rupees_text(part)}
            plan.events.append(Event(at, "invoice", f"bg:inv:{n}:{len(plan.events)}", data))
    return plan


def _office_time(rng: random.Random, moment_: datetime) -> datetime:
    """Purchase orders are raised during office hours (09:30-18:30 IST)."""
    minutes = rng.randint(9 * 60 + 30, 18 * 60 + 30)
    return moment_.replace(hour=minutes // 60, minute=minutes % 60, second=0)


def _po_value(rng: random.Random) -> int:
    """Lognormal around ₹18,000, clipped to ₹1,000-₹3,00,000, in whole rupees."""
    rupees = min(max(rng.lognormvariate(math.log(18_000), 0.9), 1_000), 300_000)
    return int(rupees) * 100


def _split(rng: random.Random, amount: int) -> list[int]:
    first = amount * rng.randint(30, 70) // 100
    return [first, amount - first]


def _next_invoice_number(vendor: str, invoice_format: str, counter: dict) -> str:
    """The vendor's next invoice number, skipping the numbers the seeded incidents use."""
    counter[vendor] += 1
    while counter[vendor] in RESERVED_NUMBERS.get(vendor, set()):
        counter[vendor] += 1
    return invoice_format.replace("YYYY", "2026").replace("NNNN", f"{counter[vendor]:04d}")
