"""Generator building blocks: random IDs, item descriptions, customers."""

import random
from datetime import datetime, timedelta, timezone

import pytest
from faker import Faker
from services.db import connect, create_schema
from worldgen.catalogue import CATALOGUE, DELHI_NCR, insert_customers, items_for, make_customer
from worldgen.ids import IdPool

IST = timezone(timedelta(hours=5, minutes=30))


# --- IdPool --------------------------------------------------------------------------------


def test_ids_are_unique_and_cover_the_range():
    pool = IdPool("RF-", 1, 50, random.Random(1))
    ids = [pool() for _ in range(50)]
    assert sorted(ids, key=lambda i: int(i[3:])) == [f"RF-{n}" for n in range(1, 51)]
    with pytest.raises(RuntimeError, match="exhausted"):
        pool()


def test_ids_are_not_handed_out_in_order():
    pool = IdPool("RF-", 1, 50, random.Random(1))
    numbers = [int(pool()[3:]) for _ in range(20)]
    assert numbers != sorted(numbers)


def test_reserved_ids_only_come_out_when_queued():
    pool = IdPool("RF-", 1, 1000, random.Random(1), reserved=("RF-882", "RF-905"))
    assert "RF-882" not in {pool() for _ in range(998)}  # every other id, but never the reserved ones
    pool.queue("RF-882")
    assert pool() == "RF-882"


def test_pool_rejects_bad_reservations():
    with pytest.raises(ValueError, match="outside"):
        IdPool("RF-", 1, 100, random.Random(1), reserved=("RF-882",))
    with pytest.raises(ValueError, match="outside"):
        IdPool("RF-", 1, 100, random.Random(1), reserved=("ORD-3091",))  # wrong prefix
    pool = IdPool("RF-", 1, 100, random.Random(1))
    with pytest.raises(ValueError, match="not reserved"):
        pool.queue("RF-7")


def test_same_seed_same_order():
    a, b = IdPool("PO-", 1, 30, random.Random(7)), IdPool("PO-", 1, 30, random.Random(7))
    assert [a() for _ in range(30)] == [b() for _ in range(30)]


# --- items ---------------------------------------------------------------------------------


@pytest.mark.parametrize("rupees", [149, 199, 1180, 8000, 11800, 18000, 60000, 150000])
def test_every_order_value_gets_a_catalogue_item(rupees):
    names = {name for name, _, _ in CATALOGUE}
    description = items_for(rupees * 100, random.Random(rupees))
    assert description.split(" + ")[0] in names


def test_item_matches_the_price_band():
    rng = random.Random(3)
    for _ in range(200):
        main = items_for(450000, rng).split(" + ")[0]  # a ₹4,500 order
        low, high = next((lo, hi) for name, lo, hi in CATALOGUE if name == main)
        assert low <= 4500 <= high


# --- customers -----------------------------------------------------------------------------


def make_many(n, seed=11):
    fake, rng = Faker("en_IN"), random.Random(seed)
    fake.seed_instance(seed)
    created = datetime(2026, 3, 1, 10, 0, tzinfo=IST)
    return [make_customer(f"CUST-{i}", created, fake, rng) for i in range(1, n + 1)]


def test_customers_are_fictional_and_mostly_delhi_ncr():
    customers = make_many(600)
    assert all(c.email.endswith("@example.com") for c in customers)
    assert len({c.email for c in customers}) == 600  # the id in the address keeps them unique
    delhi_share = sum(c.city in DELHI_NCR for c in customers) / 600
    assert 0.38 < delhi_share < 0.52  # about 45%


def test_customers_are_reproducible_and_fit_the_schema():
    assert make_many(20) == make_many(20)
    conn = connect(":memory:")
    create_schema(conn)
    insert_customers(conn, make_many(20))
    row = conn.execute("SELECT * FROM customers WHERE customer_id = 'CUST-7'").fetchone()
    assert row["created_at"] == "2026-03-01T10:00:00+05:30"
