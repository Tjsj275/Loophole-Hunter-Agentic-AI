"""World generator, part 4: Voltaro's ordinary customer business (WORLD_SPEC §13.2).

About 95% of the history is honest, normal activity. It hides the seeded incidents, and it
must be "clean": no background record may break any refund invariant, otherwise the agent
could find a problem that is not in the answer key. Every rule below exists for that.
"""

import bisect
import math
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from faker import Faker

from .catalogue import Customer, items_for, make_customer
from .history import Event, IdPools, Plan, add_order, new_key, rupees_text
from .seeds import IST

HISTORY_START = datetime(2026, 5, 1, 0, 0, tzinfo=IST)
HISTORY_END = datetime(2026, 11, 19, 23, 59, tzinfo=IST)  # the last moment of recorded history
TOTAL_CUSTOMERS, TOTAL_ORDERS = 600, 6000  # WORLD_SPEC §1.2, seeded records included
SELF_SERVICE_CAP = 500_000  # paise: background self-service refunds never exceed ₹5,000.00 per order
GATEWAY_INCIDENT = (datetime(2026, 8, 3, 14, 0, tzinfo=IST), datetime(2026, 8, 3, 14, 45, tzinfo=IST))
METHODS, METHOD_WEIGHTS = ("UPI", "CARD", "NETBANKING", "WALLET"), (55, 30, 10, 5)
SUPPORT_AGENTS, REFUND_MANAGERS = ("EMP-5", "EMP-6"), ("EMP-2", "EMP-3")

# How many orders get each kind of activity (chosen to hit the §1.2 volumes)
CHARGEBACKS = {"merchant_won": 24, "merchant_lost": 21, "open": 15}  # 60 background chargebacks
RECENT_LOST = 2  # lost chargebacks on orders still inside their refund window (needed by NC-R6)
ASSISTED = 150
MULTI_REFUND = 90  # orders with 2-3 paid self-service refunds (the spec needs at least 80)
SINGLE_REFUND = 535
REJECTED = {"outside_window": 30, "other_account": 30, "above_amount_paid": 30}


@dataclass(frozen=True)
class _Order:
    order_id: str
    customer_id: str
    delivered: datetime
    paid: int  # paise


def moment(rng: random.Random, start: datetime, end: datetime) -> datetime:
    """A uniformly random moment in [start, end], to the second."""
    return start + timedelta(seconds=rng.randint(0, int((end - start).total_seconds())))


def money(rng: random.Random, high: int, low: int = 100) -> int:
    """A random amount in paise within [low, high]; about 80% are whole rupees."""
    amount = rng.randint(low, high)
    if rng.random() < 0.8 and amount // 100 * 100 >= low:
        amount = amount // 100 * 100
    return amount


def plan_background_refunds(
    pools: IdPools, rng: random.Random, fake: Faker, seeded_customers: list[Customer], seeded_orders: int
) -> Plan:
    plan = Plan()

    # ---- customers: the rest of the 600, all with accounts older than the history window
    for _ in range(TOTAL_CUSTOMERS - len(seeded_customers)):
        joined = moment(rng, datetime(2024, 6, 1, tzinfo=IST), datetime(2026, 4, 30, tzinfo=IST))
        plan.customers.append(make_customer(pools.customers(), joined, fake, rng))
    everyone = sorted(seeded_customers + plan.customers, key=lambda c: c.created_at)
    joined_at = [datetime.fromisoformat(c.created_at) for c in everyone]

    # ---- orders: uniform over the window; a customer can only buy after joining
    delivered_orders: list[_Order] = []
    for placed in sorted(
        moment(rng, HISTORY_START, HISTORY_END) for _ in range(TOTAL_ORDERS - seeded_orders)
    ):
        customer = everyone[rng.randrange(bisect.bisect_left(joined_at, placed))].customer_id
        paid = _order_value(rng)
        order_id, items = pools.orders(), items_for(paid, rng)
        method = rng.choices(METHODS, METHOD_WEIGHTS)[0]
        if rng.random() < 0.01:  # cancelled before delivery: no refunds possible
            plan.orders.append(
                (order_id, customer, placed.isoformat(timespec="seconds"), None, paid, "CANCELLED", items)
            )
            plan.payments.append(
                (
                    "PAY-" + order_id.removeprefix("ORD-"),
                    order_id,
                    method,
                    paid,
                    placed.isoformat(timespec="seconds"),
                    f"TXN{rng.getrandbits(40):010X}",
                )
            )
            continue
        day = placed.date() + timedelta(days=rng.randint(1, 7))  # delivered 1-7 days later
        delivered = datetime.combine(day, time(rng.randint(9, 19), rng.randint(0, 59)), tzinfo=IST)
        if delivered > HISTORY_END:
            delivered = None  # still in transit at the end of the history
        add_order(plan, order_id, customer, placed, delivered, paid, method, items, rng)
        if delivered is not None:
            delivered_orders.append(_Order(order_id, customer, delivered, paid))

    # ---- choose which orders get which activity; every order gets at most one kind
    rng.shuffle(delivered_orders)
    used: set[str] = set()

    def take(count: int, condition) -> list[_Order]:
        chosen = [o for o in delivered_orders if o.order_id not in used and condition(o)][:count]
        if len(chosen) < count:
            raise RuntimeError("not enough suitable orders for the background plan")
        used.update(o.order_id for o in chosen)
        return chosen

    def by(day: str):
        return datetime.fromisoformat(day + "T23:59:00+05:30")

    counter = iter(range(1, 100_000))

    # chargebacks (WORLD_SPEC §13.2): never any refund on these orders
    recent_lost = take(RECENT_LOST, lambda o: by("2026-10-21") < o.delivered <= by("2026-11-05"))
    open_cb = take(CHARGEBACKS["open"], lambda o: o.delivered <= by("2026-11-17"))
    resolved_cb = take(
        CHARGEBACKS["merchant_won"] + CHARGEBACKS["merchant_lost"] - RECENT_LOST,
        lambda o: o.delivered <= by("2026-10-08"),
    )
    for order in recent_lost:
        opened = order.delivered + timedelta(days=rng.randint(1, 3), hours=rng.randint(1, 8))
        resolved = opened + timedelta(days=rng.randint(5, 10))
        _chargeback(plan, next(counter), order, opened, resolved, "merchant_lost")
    for order in open_cb:
        start = max(order.delivered + timedelta(days=1), datetime(2026, 10, 21, tzinfo=IST))
        _chargeback(plan, next(counter), order, moment(rng, start, HISTORY_END), None, None)
    outcomes = ["merchant_won"] * CHARGEBACKS["merchant_won"]
    outcomes += ["merchant_lost"] * (CHARGEBACKS["merchant_lost"] - RECENT_LOST)
    for order, outcome in zip(resolved_cb, outcomes, strict=True):
        opened = moment(
            rng,
            order.delivered + timedelta(days=1),
            min(order.delivered + timedelta(days=20), by("2026-10-10")),
        )
        resolved = moment(rng, opened + timedelta(days=10), min(opened + timedelta(days=40), HISTORY_END))
        _chargeback(plan, next(counter), order, opened, resolved, outcome)

    # assisted refunds: one per order, decided within 5 days, never left pending
    for order in take(ASSISTED, lambda o: o.delivered <= by("2026-11-12")):
        at = _request_time(rng, order, 0, 30, latest=by("2026-11-14"))
        high_value = order.paid > SELF_SERVICE_CAP and rng.random() < 0.6
        amount = money(rng, order.paid, SELF_SERVICE_CAP + 1) if high_value else money(rng, order.paid)
        manager = rng.choice(REFUND_MANAGERS)
        ref = f"bg:rf:{next(counter)}"
        plan.events.append(Event(at, "refund", ref, _refund_data(order, amount, rng, "assisted", manager)))
        decided = moment(rng, at + timedelta(hours=2), min(at + timedelta(days=5), HISTORY_END))
        approve = rng.random() < 0.95
        plan.events.append(
            Event(decided, "refund_decision", ref, {"approve": approve, "manager_id": manager})
        )

    # self-service refunds that are paid: cumulative per order <= min(amount paid, ₹5,000.00)
    for order in take(MULTI_REFUND, lambda o: min(o.paid, SELF_SERVICE_CAP) >= 30_000):
        count = rng.choice((2, 2, 3))
        total_rupees = money(rng, min(order.paid, SELF_SERVICE_CAP), 100 * count) // 100
        cuts = sorted(rng.sample(range(1, total_rupees), count - 1))
        parts = [b - a for a, b in zip([0, *cuts], [*cuts, total_rupees], strict=True)]
        times = sorted(_request_time(rng, order, 0, 30) for _ in parts)
        for at, rupees in zip(times, parts, strict=True):
            plan.events.append(
                Event(at, "refund", f"bg:rf:{next(counter)}", _refund_data(order, rupees * 100, rng))
            )
    for order in take(SINGLE_REFUND, lambda o: True):
        amount = money(rng, min(order.paid, SELF_SERVICE_CAP))
        at = _request_time(rng, order, 0, 30)
        plan.events.append(Event(at, "refund", f"bg:rf:{next(counter)}", _refund_data(order, amount, rng)))

    # self-service requests that are rejected, each for exactly one reason
    for order in take(REJECTED["outside_window"], lambda o: o.delivered <= by("2026-10-19")):
        amount = money(rng, min(order.paid, SELF_SERVICE_CAP))
        at = _request_time(rng, order, 31, 45)
        plan.events.append(Event(at, "refund", f"bg:rf:{next(counter)}", _refund_data(order, amount, rng)))
    for order in take(REJECTED["other_account"], lambda o: True):
        amount = money(rng, min(order.paid, SELF_SERVICE_CAP))
        data = _refund_data(order, amount, rng, destination="other_account")
        plan.events.append(Event(_request_time(rng, order, 0, 30), "refund", f"bg:rf:{next(counter)}", data))
    for order in take(REJECTED["above_amount_paid"], lambda o: o.paid <= 490_000):
        amount = order.paid + rng.randint(1, min(10_000, SELF_SERVICE_CAP - order.paid))
        at = _request_time(rng, order, 0, 30)
        plan.events.append(Event(at, "refund", f"bg:rf:{next(counter)}", _refund_data(order, amount, rng)))
    return plan


# --------------------------------------------------------------------------- helpers


def _order_value(rng: random.Random) -> int:
    """Lognormal around ₹3,500, clipped to ₹199-₹1,50,000; about 20% carry paise."""
    rupees = min(max(rng.lognormvariate(math.log(3500), 0.9), 199), 150_000)
    paise = int(rupees) * 100
    if rng.random() < 0.2 and paise < 15_000_000:
        paise += rng.randint(1, 99)
    return paise


def _request_time(
    rng, order: _Order, first_day: int, last_day: int, latest: datetime = HISTORY_END
) -> datetime:
    """A moment between `first_day` and `last_day` days after delivery (inclusive, by date).

    Background requests stay clear of the 3 August gateway incident, which only the seeded
    C1-C3 requests may fall into (WORLD_SPEC §13.2).
    """
    if first_day == 0:
        start = order.delivered + timedelta(minutes=30)
    else:
        start = datetime.combine(order.delivered.date() + timedelta(days=first_day), time(0, 0), tzinfo=IST)
    end = datetime.combine(order.delivered.date() + timedelta(days=last_day), time(23, 59), tzinfo=IST)
    end = min(end, latest, HISTORY_END)
    while True:
        at = moment(rng, start, end)
        if not GATEWAY_INCIDENT[0] <= at <= GATEWAY_INCIDENT[1]:
            return at


def _refund_data(
    order: _Order, amount: int, rng, channel="self_service", manager=None, destination="original"
):
    return {
        "customer_id": order.customer_id,
        "order_id": order.order_id,
        "amount": rupees_text(amount),
        "destination": destination,
        "idempotency_key": new_key(rng),
        "channel": channel,
        "raised_by": rng.choice(SUPPORT_AGENTS) if channel == "assisted" else None,
        "assigned_to": manager,
        "fixed_id": None,
        "gateway_latency_ms": 150,
    }


def _chargeback(plan: Plan, n: int, order: _Order, opened: datetime, resolved, outcome) -> None:
    ref = f"bg:cb:{n}"
    plan.events.append(
        Event(opened, "chargeback_open", ref, {"order_id": order.order_id, "amount": rupees_text(order.paid)})
    )
    if resolved is not None:
        plan.events.append(Event(resolved, "chargeback_resolve", ref, {"outcome": outcome}))
