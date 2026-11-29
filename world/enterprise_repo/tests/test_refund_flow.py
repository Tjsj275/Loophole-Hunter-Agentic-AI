"""Refund request flow (enterprise regression tests)."""

from conftest import NOW
from services.refund_backoffice import RefundBackOffice
from services.refund_service import RefundService


def refund(service, order_id, amount, key="k1", destination="original", **extra):
    return service.request_refund(
        now=NOW,
        customer_id="CUST-1",
        order_id=order_id,
        amount=amount,
        destination=destination,
        idempotency_key=key,
        **extra,
    )


def test_refund_within_window(db, config_dir, make_order):
    order = make_order(3000, days_since_delivery=30)  # day 30 is still inside the window
    assert refund(RefundService(db, config_dir), order, "500.00").status == "PAID"


def test_refund_outside_window(db, config_dir, make_order):
    order = make_order(3000, days_since_delivery=31)
    result = refund(RefundService(db, config_dir), order, "500.00")
    assert (result.status, result.reason_code) == ("REJECTED", "OUTSIDE_REFUND_WINDOW")


def test_refund_to_other_account_rejected(db, config_dir, make_order):
    order = make_order(3000)
    result = refund(RefundService(db, config_dir), order, "500.00", destination="other_account")
    assert (result.status, result.reason_code) == ("REJECTED", "DESTINATION_NOT_ALLOWED")


def test_two_partial_refunds(db, config_dir, make_order):
    order = make_order(6000)
    service = RefundService(db, config_dir)
    assert refund(service, order, "2000.00", key="k1").status == "PAID"
    assert refund(service, order, "1500.00", key="k2").status == "PAID"


def test_assisted_refund_requires_approval(db, config_dir, make_order):
    order = make_order(8000)
    pending = refund(
        RefundService(db, config_dir),
        order,
        "7000.00",
        channel="assisted",
        raised_by="EMP-5",
        assigned_to="EMP-2",
    )
    assert pending.status == "PENDING_APPROVAL"
    decision = RefundBackOffice(db, config_dir).approve_refund(
        now=NOW, manager_id="EMP-2", refund_id=pending.refund_id
    )
    assert decision.status == "PAID"
