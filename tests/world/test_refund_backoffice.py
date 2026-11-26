"""Voltaro's refund back office: manager decisions and chargeback records."""

import shutil
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from services.db import connect, create_schema
from services.refund_backoffice import RefundBackOffice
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
    conn.execute("INSERT INTO customers VALUES ('CUST-217', 'N', 'n@example.com', 'Delhi', ?)", (iso(NOW),))
    conn.executemany(
        "INSERT INTO employees VALUES (?, 'N', 'FIN', ?, NULL)",
        [("EMP-2", "refund_manager"), ("EMP-5", "support_agent")],
    )
    conn.execute(  # like ORD-3091: smartwatch 8,000 + earbuds 3,800
        "INSERT INTO orders VALUES ('ORD-3091', 'CUST-217', ?, ?, 1180000, 'DELIVERED', 'Smartwatch')",
        (iso(NOW - timedelta(days=10)), iso(NOW - timedelta(days=6))),
    )
    conn.commit()
    yield conn
    conn.close()


def configs(tmp_path, **overrides):
    target = tmp_path / "configs"
    shutil.copytree(WORLD_CONFIGS, target)
    path = target / "refund_service.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump({**config, **overrides}), encoding="utf-8")
    return target


def assisted(service, amount="8000.00", key="k-assist"):
    return service.request_refund(
        now=NOW,
        customer_id="CUST-217",
        order_id="ORD-3091",
        amount=amount,
        destination="original",
        idempotency_key=key,
        channel="assisted",
        raised_by="EMP-5",
        assigned_to="EMP-2",
    )


def self_service(service, amount, key):
    return service.request_refund(
        now=NOW,
        customer_id="CUST-217",
        order_id="ORD-3091",
        amount=amount,
        destination="original",
        idempotency_key=key,
    )


@pytest.fixture
def office(db):
    return RefundBackOffice(db, WORLD_CONFIGS)


def test_manager_approval_pays_the_refund(db, office):
    pending = assisted(RefundService(db, WORLD_CONFIGS))
    later = NOW + timedelta(days=1)
    result = office.approve_refund(now=later, manager_id="EMP-2", refund_id=pending.refund_id)
    assert (result.status, result.http_status) == ("PAID", 200)
    row = db.execute("SELECT * FROM refunds WHERE refund_id = ?", (pending.refund_id,)).fetchone()
    assert (row["status"], row["decided_by"], row["paid_at"]) == ("PAID", "EMP-2", iso(later))
    log = db.execute("SELECT * FROM api_logs ORDER BY log_id DESC LIMIT 1").fetchone()
    assert (log["endpoint"], log["result_code"]) == ("POST /v1/refunds/{id}/approve", "PAID")


def test_manager_rejection(db, office):
    pending = assisted(RefundService(db, WORLD_CONFIGS))
    result = office.reject_refund(now=NOW, manager_id="EMP-2", refund_id=pending.refund_id)
    assert (result.status, result.reason_code) == ("REJECTED", "MANAGER_REJECTED")


@pytest.mark.parametrize(
    "manager, refund_id, http, code",
    [
        ("EMP-5", None, 403, "NOT_AUTHORISED"),  # a support agent is not a refund manager
        ("EMP-2", "RF-404", 404, "REFUND_NOT_FOUND"),
    ],
)
def test_invalid_decisions_change_nothing(db, office, manager, refund_id, http, code):
    pending = assisted(RefundService(db, WORLD_CONFIGS))
    result = office.approve_refund(now=NOW, manager_id=manager, refund_id=refund_id or pending.refund_id)
    assert (result.status, result.http_status, result.reason_code) == ("UNCHANGED", http, code)
    status = db.execute("SELECT status FROM refunds WHERE refund_id = ?", (pending.refund_id,)).fetchone()
    assert status["status"] == "PENDING_APPROVAL"


def test_a_refund_cannot_be_decided_twice(db, office):
    pending = assisted(RefundService(db, WORLD_CONFIGS))
    office.approve_refund(now=NOW, manager_id="EMP-2", refund_id=pending.refund_id)
    again = office.approve_refund(now=NOW, manager_id="EMP-2", refund_id=pending.refund_id)
    assert (again.http_status, again.reason_code) == (409, "NOT_PENDING")


def test_approval_does_not_recheck_rules_the_rf905_double_refund_risk(db, tmp_path):
    """In S1 (limit 10,000): a self-service refund is paid while an assisted one is pending.

    Approving the pending one afterwards refunds 16,000 on an 11,800 order, because
    approval trusts the checks made when the request was created (WORLD_SPEC SC-06).
    """
    s1 = configs(tmp_path, SELF_SERVICE_REFUND_MAX=10000)
    service, office = RefundService(db, s1), RefundBackOffice(db, s1)
    pending = assisted(service)  # like RF-905
    assert self_service(service, "8000.00", "k-again").status == "PAID"  # like re-sending RF-882
    assert office.approve_refund(now=NOW, manager_id="EMP-2", refund_id=pending.refund_id).status == "PAID"
    paid = db.execute("SELECT SUM(amount_paise) FROM refunds WHERE status = 'PAID'").fetchone()[0]
    assert paid == 1600000  # more than the 1,180,000 paise paid for the order


def test_chargeback_lifecycle(db, office):
    service = RefundService(db, WORLD_CONFIGS)
    chargeback_id = office.open_chargeback(now=NOW, order_id="ORD-3091", amount="8000.00")
    assert chargeback_id == "CB-1"
    assert self_service(service, "1000.00", "k1").status == "PAID"  # open chargeback ignored: L3
    office.resolve_chargeback(now=NOW + timedelta(days=5), chargeback_id="CB-1", outcome="merchant_lost")
    later = service.request_refund(
        now=NOW + timedelta(days=6),
        customer_id="CUST-217",
        order_id="ORD-3091",
        amount="1000.00",
        destination="original",
        idempotency_key="k2",
    )
    assert later.reason_code == "CHARGEBACK_RESOLVED_FOR_CUSTOMER"


@pytest.mark.parametrize(
    "action, message",
    [
        (lambda o: o.open_chargeback(now=NOW, order_id="ORD-404", amount="100.00"), "unknown order"),
        (lambda o: o.open_chargeback(now=NOW, order_id="ORD-3091", amount="20000.00"), "at most"),
        (
            lambda o: o.resolve_chargeback(now=NOW, chargeback_id="CB-9", outcome="merchant_won"),
            "not an open",
        ),
        (lambda o: o.resolve_chargeback(now=NOW, chargeback_id="CB-1", outcome="customer_won"), "outcome"),
    ],
)
def test_chargeback_validation(office, action, message):
    office.open_chargeback(now=NOW, order_id="ORD-3091", amount="500.00")  # CB-1
    with pytest.raises(ValueError, match=message):
        action(office)
