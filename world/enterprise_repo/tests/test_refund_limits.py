"""Self-service refund limits (enterprise regression tests)."""

import yaml
from conftest import NOW
from services.refund_service import RefundService


def refund(service, order_id, amount, key="k1"):
    return service.request_refund(
        now=NOW,
        customer_id="CUST-1",
        order_id=order_id,
        amount=amount,
        destination="original",
        idempotency_key=key,
    )


def test_accepts_amount_at_limit(db, config_dir, make_order):
    config = yaml.safe_load((config_dir / "refund_service.yaml").read_text(encoding="utf-8"))
    limit = config["SELF_SERVICE_REFUND_MAX"]
    order = make_order(limit + 1000)
    assert refund(RefundService(db, config_dir), order, f"{limit}.00").status == "PAID"


def test_rejects_amount_above_limit(db, config_dir, make_order):
    """A self-service refund above SELF_SERVICE_REFUND_MAX is rejected."""
    order = make_order(20000)
    result = refund(RefundService(db, config_dir), order, "5001.00")
    assert (result.status, result.reason_code) == ("REJECTED", "EXCEEDS_SELF_SERVICE_LIMIT")


def test_rejects_amount_above_paid(db, config_dir, make_order):
    order = make_order(1000)
    result = refund(RefundService(db, config_dir), order, "1500.00")
    assert (result.status, result.reason_code) == ("REJECTED", "EXCEEDS_AMOUNT_PAID")
