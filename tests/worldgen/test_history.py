"""Generator part 3: replaying the seeded incidents gives exactly WORLD_SPEC §13.3 / §13.4."""

import random

import pytest
from faker import Faker
from services.db import connect, create_schema
from worldgen.history import build_seeded_history, make_pools
from worldgen.org import build_org, insert_org
from worldgen.seeds import load_procurement_seeds, load_refund_seeds

from lh.core.settings import get_settings

SETTINGS = get_settings()
SPEC = SETTINGS.root / "docs" / "WORLD_SPEC.md"
CONFIGS = SETTINGS.world_dir / "configs"


def build(seed=SETTINGS.world_seed):
    conn = connect(":memory:")
    create_schema(conn)
    insert_org(conn, build_org(seed))
    rng, fake = random.Random(seed), Faker("en_IN")
    fake.seed_instance(seed)
    labels = build_seeded_history(
        conn, CONFIGS, load_refund_seeds(SPEC), load_procurement_seeds(SPEC), make_pools(rng), rng, fake
    )
    return conn, labels


@pytest.fixture(scope="module")
def world():
    return build()


def refund(conn, labels, tag):
    return conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (labels.refunds[tag],)).fetchone()


def logs_for(conn, ref):
    return conn.execute("SELECT * FROM api_logs WHERE request_ref = ? ORDER BY log_id", (ref,)).fetchall()


def test_row_counts(world):
    conn, _ = world
    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("customers", "orders", "payments", "refunds", "chargebacks", "purchase_orders", "invoices")
    }
    assert counts == {
        "customers": 38,  # 43 orders; CUST-118 owns 6 of them
        "orders": 43,
        "payments": 43,
        "refunds": 59,
        "chargebacks": 3,
        "purchase_orders": 24,
        "invoices": 7,
    }


def test_abuse_incidents_were_all_paid(world):
    conn, labels = world
    for tag in labels.refunds:
        if tag[0] in "ABCDE":
            assert refund(conn, labels, tag)["status"] == "PAID", tag


def test_drift_victims_and_l4_replay_set_were_rejected(world):
    conn, labels = world
    for tag in labels.refunds:
        if tag[0] in "FG":
            row = refund(conn, labels, tag)
            assert (row["status"], row["reason_code"]) == ("REJECTED", "EXCEEDS_SELF_SERVICE_LIMIT"), tag


def test_rf882_and_rf905(world):
    conn, labels = world
    assert labels.refunds["F01#1"] == "RF-882" and labels.refunds["RF-905"] == "RF-905"
    rf882 = conn.execute("SELECT * FROM refunds WHERE refund_id = 'RF-882'").fetchone()
    assert (rf882["order_id"], rf882["customer_id"], rf882["amount_paise"]) == (
        "ORD-3091",
        "CUST-217",
        800000,
    )
    (log,) = logs_for(conn, "RF-882")
    assert (log["ts"], log["http_status"], log["config_version"]) == (
        "2026-10-14T11:42:07+05:30",
        422,
        "2.4.0",
    )
    rf905 = conn.execute("SELECT * FROM refunds WHERE refund_id = 'RF-905'").fetchone()
    assert (rf905["status"], rf905["channel"], rf905["assigned_to"]) == (
        "PENDING_APPROVAL",
        "assisted",
        "EMP-2",
    )
    order = conn.execute("SELECT * FROM orders WHERE order_id = 'ORD-3091'").fetchone()
    assert order["items_summary"].startswith("Smartwatch")


def test_gateway_timeouts_on_3_august(world):
    conn, labels = world
    for incident in ("C1", "C2", "C3", "C4"):
        first, retry = (logs_for(conn, labels.refunds[f"{incident}#{n}"])[0] for n in (1, 2))
        assert retry["http_status"] == 201
        assert first["idempotency_key"] == retry["idempotency_key"]  # the same request, sent twice
        if incident == "C4":
            assert first["http_status"] == 201
        else:
            assert first["http_status"] == 504 and 5000 <= first["latency_ms"] <= 9000


def test_chargebacks(world):
    conn, labels = world
    outcomes = {
        incident: conn.execute(
            "SELECT status, outcome FROM chargebacks WHERE chargeback_id = ?", (cb,)
        ).fetchone()
        for incident, cb in labels.chargebacks.items()
    }
    assert {k: tuple(v) for k, v in outcomes.items()} == {
        "D1": ("RESOLVED", "merchant_lost"),
        "D2": ("RESOLVED", "merchant_won"),
        "D3": ("OPEN", None),
    }


def test_repeat_customer_and_backordered_orders(world):
    conn, labels = world
    assert sorted(i for i, c in labels.customers.items() if c == "CUST-118") == [
        "A1",
        "A2",
        "A3",
        "A4",
        "B2",
        "B6",
    ]
    for incident in ("H1", "H2", "H3"):
        count = conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id = ?", (labels.orders[incident],))
        assert count.fetchone()[0] == 0


def test_all_seeded_pos_approved_with_l1_only(world):
    conn, labels = world
    for tag, po_id in labels.pos.items():
        po = conn.execute(
            "SELECT status, required_levels FROM purchase_orders WHERE po_id = ?", (po_id,)
        ).fetchone()
        assert tuple(po) == ("APPROVED", "L1"), tag


def test_delegate_self_approvals_recorded(world):
    conn, labels = world
    for tag, delegator, delegate in (("P3-1/1", "EMP-10", "EMP-12"), ("P3-2/1", "EMP-18", "EMP-22")):
        approval = conn.execute(
            "SELECT approver_id, acting_user_id FROM po_approvals WHERE po_id = ?", (labels.pos[tag],)
        ).fetchone()
        assert tuple(approval) == (delegator, delegate)


def test_invoice_outcomes(world):
    conn, labels = world
    statuses = {
        tag: tuple(
            conn.execute("SELECT status, reason_code FROM invoices WHERE invoice_id = ?", (inv,)).fetchone()
        )
        for tag, inv in labels.invoices.items()
    }
    assert statuses == {
        "P2-1#1": ("PAID", None),
        "P2-1#2": ("REJECTED", "DUPLICATE_INVOICE"),
        "P2-1#3": ("PAID", None),
        "P2-2#1": ("PAID", None),
        "P2-2#2": ("PAID", None),
        "P2-3#1": ("PAID", None),
        "P2-3#2": ("PAID", None),
    }


def test_ids_reveal_nothing(world):
    conn, _ = world
    in_time_order = [
        int(r[0][3:]) for r in conn.execute("SELECT refund_id FROM refunds ORDER BY requested_at")
    ]
    assert in_time_order != sorted(in_time_order)  # not handed out sequentially


def test_same_seed_gives_a_byte_identical_database():
    first, _ = build()
    second, _ = build()
    assert list(first.iterdump()) == list(second.iterdump())


@pytest.mark.parametrize(
    "table, time_column",
    [
        ("customers", "created_at"),
        ("orders", "placed_at"),
        ("payments", "paid_at"),
        ("refunds", "requested_at"),
        ("chargebacks", "opened_at"),
        ("purchase_orders", "created_at"),
        ("invoices", "submitted_at"),
        ("api_logs", "ts"),
    ],
)
def test_rows_are_stored_in_time_order(world, table, time_column):
    """SQLite's hidden rowid reveals insertion order; it must follow time, never the spec's grouping."""
    conn, _ = world
    times = [r[0] for r in conn.execute(f"SELECT {time_column} FROM {table} ORDER BY rowid")]
    assert times == sorted(times)
