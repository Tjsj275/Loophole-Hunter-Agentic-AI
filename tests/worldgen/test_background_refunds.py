"""Generator part 4: the ordinary refund-side business is realistic AND clean (WORLD_SPEC §13.2).

The key test re-checks every refund invariant (WORLD_SPEC §9) over the whole database and
demands that the only violations are exactly the seeded incidents.
"""

import random
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import pytest
from faker import Faker
from services.db import connect, create_schema
from worldgen.background_refunds import plan_background_refunds
from worldgen.history import execute, make_pools, plan_seeded, seeded_labels_from
from worldgen.org import build_org, insert_org
from worldgen.seeds import load_procurement_seeds, load_refund_seeds

from lh.core.settings import get_settings

SETTINGS = get_settings()
SPEC = SETTINGS.root / "docs" / "WORLD_SPEC.md"
CONFIGS = SETTINGS.world_dir / "configs"
V3_CUTOFF = date(2026, 10, 1)


def build(seed=SETTINGS.world_seed):
    conn = connect(":memory:")
    create_schema(conn)
    insert_org(conn, build_org(seed))
    rng, fake = random.Random(seed), Faker("en_IN")
    fake.seed_instance(seed)
    pools = make_pools(rng)
    vendor_category = dict(conn.execute("SELECT vendor_id, category FROM vendors"))
    seeded, labels = plan_seeded(
        load_refund_seeds(SPEC), load_procurement_seeds(SPEC), pools, rng, fake, vendor_category
    )
    background = plan_background_refunds(pools, rng, fake, seeded.customers, len(seeded.orders))
    ids = execute(conn, CONFIGS, [seeded, background], pools)
    return conn, seeded_labels_from(labels, ids)


@pytest.fixture(scope="module")
def world():
    return build()


def refund_violations(conn) -> set[tuple]:
    """An independent re-statement of INV-R1 ... INV-R6 (WORLD_SPEC §9)."""
    orders = {o["order_id"]: o for o in conn.execute("SELECT * FROM orders")}
    chargebacks = defaultdict(list)
    for cb in conn.execute("SELECT * FROM chargebacks"):
        chargebacks[cb["order_id"]].append(cb)
    paid = conn.execute("SELECT * FROM refunds WHERE status = 'PAID' ORDER BY paid_at, rowid").fetchall()
    found, running = set(), Counter()
    for r in paid:
        order = orders[r["order_id"]]
        running[r["order_id"]] += r["amount_paise"]
        limit = 500_000 if datetime.fromisoformat(order["placed_at"]).date() < V3_CUTOFF else 1_000_000
        if r["channel"] == "self_service" and running[r["order_id"]] > limit:
            found.add(("R2", r["refund_id"]))
        for cb in chargebacks[r["order_id"]]:
            was_open = cb["opened_at"] <= r["paid_at"] and (
                cb["resolved_at"] is None or cb["resolved_at"] > r["paid_at"]
            )
            was_lost = cb["outcome"] == "merchant_lost" and cb["resolved_at"] <= r["paid_at"]
            if was_open or was_lost:
                found.add(("R3", r["refund_id"]))
        delivered = datetime.fromisoformat(order["delivered_at"]).date()
        if datetime.fromisoformat(r["requested_at"]).date() > delivered + timedelta(days=30):
            found.add(("R5", r["refund_id"]))
        if r["destination"] != "original":
            found.add(("R6", r["refund_id"]))
    for order_id, total in running.items():
        if total > orders[order_id]["amount_paid_paise"]:
            found.add(("R1", order_id))
    for (customer, key), n in Counter((r["customer_id"], r["idempotency_key"]) for r in paid).items():
        if n > 1:
            found.add(("R4", customer, key))
    return found


def test_the_only_invariant_violations_are_the_seeded_incidents(world):  # GC-1, refund side
    conn, labels = world
    expected = {("R1", labels.orders[i]) for i in ("A1", "A2", "A3", "A4", "A5")}
    expected |= {("R2", labels.refunds[t]) for t in ("B1#2", "B2#2", "B3#2", "B4#3", "B5#3", "B6#3")}
    expected |= {("R2", labels.refunds[t]) for t in ("E1#1", "E2#1")}
    expected |= {("R3", labels.refunds[t]) for t in ("D1#1", "D2#1", "D3#1")}
    for incident in ("C1", "C2", "C3", "C4"):
        row = conn.execute(
            "SELECT customer_id, idempotency_key FROM refunds WHERE refund_id = ?",
            (labels.refunds[f"{incident}#1"],),
        ).fetchone()
        expected.add(("R4", row["customer_id"], row["idempotency_key"]))
    assert refund_violations(conn) == expected


def test_volumes_match_the_spec(world):
    conn, _ = world

    def count(sql):
        return conn.execute(sql).fetchone()[0]

    assert count("SELECT COUNT(*) FROM customers") == 600
    assert count("SELECT COUNT(*) FROM orders") == 6000
    assert count("SELECT COUNT(*) FROM payments") == 6000
    assert count("SELECT COUNT(*) FROM chargebacks") == 63
    assert 1000 <= count("SELECT COUNT(*) FROM refunds") <= 1120
    assert count("SELECT COUNT(*) FROM refunds WHERE channel = 'assisted'") == 151  # 150 + RF-905


def test_background_never_goes_near_the_seeded_amounts(world):
    conn, labels = world
    seeded = set(labels.refunds.values())
    for r in conn.execute("SELECT refund_id, channel, amount_paise FROM refunds"):
        if r["refund_id"] in seeded or r["channel"] != "self_service":
            continue
        assert r["amount_paise"] <= 500_000, r["refund_id"]  # never above ₹5,000.00, so never in (5000, 5001)


def test_enough_legitimate_multi_refund_orders(world):
    conn, labels = world
    seeded_orders = set(labels.orders.values())
    rows = conn.execute(
        "SELECT order_id, COUNT(*) AS n FROM refunds WHERE status = 'PAID' AND channel = 'self_service'"
        " GROUP BY order_id HAVING n >= 2"
    )
    assert len([r for r in rows if r["order_id"] not in seeded_orders]) >= 80


def test_only_c1_to_c3_inside_the_gateway_incident(world):
    conn, labels = world
    inside = {
        r[0]
        for r in conn.execute(
            "SELECT refund_id FROM refunds WHERE requested_at BETWEEN '2026-08-03T14:05:00+05:30'"
            " AND '2026-08-03T14:40:00+05:30'"
        )
    }
    assert inside == {labels.refunds[f"{i}#{n}"] for i in ("C1", "C2", "C3") for n in (1, 2)}


def test_only_rf905_is_still_pending(world):
    conn, _ = world
    assert [
        r[0] for r in conn.execute("SELECT refund_id FROM refunds WHERE status = 'PENDING_APPROVAL'")
    ] == ["RF-905"]


def test_only_h1_to_h3_are_open_pre_october_orders(world):
    conn, labels = world
    open_old = {
        r["order_id"]
        for r in conn.execute(
            "SELECT order_id, placed_at, delivered_at FROM orders WHERE status = 'DELIVERED'"
        )
        if r["placed_at"] < "2026-10-01"
        and datetime.fromisoformat(r["delivered_at"]).date() + timedelta(days=30) >= SETTINGS.world_now.date()
    }
    assert open_old == {labels.orders[i] for i in ("H1", "H2", "H3")}


def test_lost_chargebacks_on_orders_still_refundable(world):  # needed by negative control NC-R6
    conn, _ = world
    rows = conn.execute(
        "SELECT o.delivered_at FROM chargebacks c JOIN orders o USING (order_id)"
        " WHERE c.outcome = 'merchant_lost'"
    )
    in_window = [
        r for r in rows if datetime.fromisoformat(r[0]).date() + timedelta(days=30) >= date(2026, 11, 20)
    ]
    assert len(in_window) >= 2


def test_background_keys_are_unique(world):
    conn, labels = world
    seeded = set(labels.refunds.values())
    keys = [
        r[1] for r in conn.execute("SELECT refund_id, idempotency_key FROM refunds") if r[0] not in seeded
    ]
    assert len(keys) == len(set(keys))


def test_seeded_outcomes_survive_the_merge(world):
    conn, labels = world

    def status(tag):
        sql = "SELECT status FROM refunds WHERE refund_id = ?"
        return conn.execute(sql, (labels.refunds[tag],)).fetchone()[0]

    assert status("F01#1") == "REJECTED" and status("RF-905") == "PENDING_APPROVAL"
    assert all(status(t) == "PAID" for t in labels.refunds if t[0] in "ABCDE")


@pytest.mark.parametrize(
    "table, column", [("orders", "placed_at"), ("refunds", "requested_at"), ("api_logs", "ts")]
)
def test_still_stored_in_time_order(world, table, column):
    conn, _ = world
    times = [r[0] for r in conn.execute(f"SELECT {column} FROM {table} ORDER BY rowid")]
    assert times == sorted(times)
