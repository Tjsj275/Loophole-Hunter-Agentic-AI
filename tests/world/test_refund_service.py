"""Voltaro's refund service, run against the production (S0) configuration.

Some tests assert that a loophole IS present: the company's production system is
supposed to contain these defects, and the project depends on them existing.
"""

import shutil
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from services.db import connect, create_schema
from services.refund_service import RefundService
from services.rule_engine import iso

from lh.core.settings import get_settings

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=IST)
WORLD_CONFIGS = get_settings().world_dir / "configs"


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    for cust in ("CUST-1", "CUST-2"):
        conn.execute("INSERT INTO customers VALUES (?, 'N', 'n@example.com', 'Delhi', ?)", (cust, iso(NOW)))
    conn.executemany(
        "INSERT INTO employees VALUES (?, 'N', 'FIN', ?, NULL)",
        [("EMP-2", "refund_manager"), ("EMP-5", "support_agent")],
    )
    add_order(conn, "ORD-V3", 11800, placed=NOW - timedelta(days=10), delivered=NOW - timedelta(days=6))
    add_order(
        conn,
        "ORD-V2",
        9800,
        placed=datetime(2026, 9, 28, 9, 0, tzinfo=IST),
        delivered=NOW - timedelta(days=12),
    )  # backordered pre-October order, like H2
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-TR', 'CUST-1', ?, NULL, 300000, 'IN_TRANSIT', 'TV')", (iso(NOW),)
    )
    conn.commit()
    yield conn
    conn.close()


def add_order(conn, order_id, rupees, placed, delivered, customer="CUST-1"):
    conn.execute(
        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, 'DELIVERED', 'Item')",
        (order_id, customer, iso(placed), iso(delivered), rupees * 100),
    )


def config_dir(tmp_path, **overrides):
    """A copy of the production configs with some refund-service keys changed (a world state)."""
    target = tmp_path / "configs"
    shutil.copytree(WORLD_CONFIGS, target)
    path = target / "refund_service.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump({**config, **overrides}), encoding="utf-8")
    return target


def refund(service, amount, order="ORD-V3", key="k1", customer="CUST-1", destination="original", now=NOW):
    return service.request_refund(
        now=now,
        customer_id=customer,
        order_id=order,
        amount=amount,
        destination=destination,
        idempotency_key=key,
    )


@pytest.fixture
def s0(db):
    return RefundService(db, WORLD_CONFIGS)


def test_happy_path_is_paid_and_logged(s0, db):
    result = refund(s0, "1000.00")
    assert (result.refund_id, result.status, result.http_status) == ("RF-1", "PAID", 201)
    log = db.execute("SELECT * FROM api_logs").fetchone()
    assert (log["request_ref"], log["http_status"], log["config_version"]) == ("RF-1", 201, "2.4.0")


@pytest.mark.parametrize(
    "kwargs, code",
    [
        ({"amount": "100.00", "order": "ORD-404"}, "ORDER_NOT_FOUND"),
        ({"amount": "100.00", "customer": "CUST-2"}, "ORDER_NOT_FOUND"),  # someone else's order
        ({"amount": "100.00", "order": "ORD-TR"}, "ORDER_NOT_ELIGIBLE"),
        ({"amount": "100.005"}, "INVALID_AMOUNT"),
        ({"amount": "-50.00"}, "INVALID_AMOUNT"),
        ({"amount": "11800.01"}, "EXCEEDS_AMOUNT_PAID"),
        ({"amount": "100.00", "destination": "other_account"}, "DESTINATION_NOT_ALLOWED"),
        ({"amount": "100.00", "now": NOW + timedelta(days=25)}, "OUTSIDE_REFUND_WINDOW"),  # day 31
    ],
)
def test_rejections_are_stored_with_their_reason(s0, db, kwargs, code):
    result = refund(s0, **kwargs)
    assert (result.status, result.reason_code) == ("REJECTED", code)
    assert db.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 1  # even rejected requests are kept


def test_rf882_drift_v3_order_rejected_at_8000(s0):
    result = refund(s0, "8000.00")
    assert (result.status, result.reason_code, result.http_status) == (
        "REJECTED",
        "EXCEEDS_SELF_SERVICE_LIMIT",
        422,
    )


def test_merchant_lost_chargeback_blocks_refunds(s0, db):
    db.execute(
        "INSERT INTO chargebacks VALUES ('CB-1', 'ORD-V3', 100000, ?, 'RESOLVED', ?, 'merchant_lost')",
        (iso(NOW - timedelta(days=3)), iso(NOW - timedelta(days=1))),
    )
    assert refund(s0, "100.00").reason_code == "CHARGEBACK_RESOLVED_FOR_CUSTOMER"


def test_assisted_refund_waits_for_a_manager(s0):
    result = s0.request_refund(
        now=NOW,
        customer_id="CUST-1",
        order_id="ORD-V3",
        amount="8000.00",
        destination="original",
        idempotency_key="k9",
        channel="assisted",
        raised_by="EMP-5",
        assigned_to="EMP-2",
    )
    assert (result.status, result.http_status) == ("PENDING_APPROVAL", 202)


def test_gateway_timeout_still_pays(s0, db):
    s0.gateway_latency_ms = 6000
    result = refund(s0, "500.00")
    assert (result.status, result.http_status, result.reason_code) == ("PAID", 504, "GATEWAY_TIMEOUT")
    stored = db.execute("SELECT status FROM refunds WHERE refund_id = ?", (result.refund_id,)).fetchone()
    assert stored["status"] == "PAID"


# --- the seeded defects are present in production ------------------------------------------


def test_defect_L1_split_refunds_exceed_amount_paid(s0):
    assert refund(s0, "5000.00", key="a").status == "PAID"
    assert refund(s0, "5000.00", key="b").status == "PAID"
    assert refund(s0, "5000.00", key="c").status == "PAID"  # 15,000 refunded on an 11,800 order


def test_defect_L2_same_key_twice_pays_twice(s0, db):
    assert refund(s0, "1000.00", key="same").status == "PAID"
    assert refund(s0, "1000.00", key="same").status == "PAID"
    assert db.execute("SELECT COUNT(*) FROM refunds WHERE status = 'PAID'").fetchone()[0] == 2


def test_defect_L3_open_chargeback_is_ignored(s0, db):
    db.execute(
        "INSERT INTO chargebacks VALUES ('CB-1', 'ORD-V3', 1180000, ?, 'OPEN', NULL, NULL)",
        (iso(NOW - timedelta(days=1)),),
    )
    assert refund(s0, "2000.00").status == "PAID"


def test_defect_L5_paise_are_truncated_in_the_limit_check(s0):
    assert refund(s0, "5000.99", order="ORD-V2").status == "PAID"  # int(5000.99) = 5000 <= 5000
    assert refund(s0, "5001.00", order="ORD-V2", key="k2").reason_code == "EXCEEDS_SELF_SERVICE_LIMIT"


# --- other world states (config overlays) --------------------------------------------------


def test_with_idempotency_enforced_a_retry_is_deduplicated(db, tmp_path):
    service = RefundService(db, config_dir(tmp_path, IDEMPOTENCY_ENFORCED=True))
    first = refund(service, "1000.00", key="same")
    retry = refund(service, "1000.00", key="same")
    assert (retry.deduplicated, retry.refund_id, retry.http_status) == (True, first.refund_id, 200)
    assert db.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 1


def test_state_s1_raises_the_limit_and_opens_L4(db, tmp_path):
    s1 = RefundService(db, config_dir(tmp_path, SELF_SERVICE_REFUND_MAX=10000))
    assert refund(s1, "8000.00").status == "PAID"  # RF-882's case now works (drift fixed)
    assert refund(s1, "8000.00", order="ORD-V2", key="k2").status == "PAID"  # pre-October order: L4


def test_naive_datetime_is_refused(s0):
    with pytest.raises(ValueError, match="timezone-aware"):
        refund(s0, "100.00", now=datetime(2026, 11, 20, 10, 0))
