"""Voltaro's rule engine: loading/validation, combination, and the refund templates."""

from datetime import datetime, timedelta, timezone

import pytest
import yaml
from services.db import connect, create_schema
from services.rule_engine import (
    ALLOW,
    REJECT,
    REQUIRE_APPROVAL,
    RefundRequest,
    RuleError,
    build_rule,
    evaluate,
    iso,
    load_rules,
    to_paise,
)

from lh.core.settings import get_settings

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=IST)
CONFIGS = get_settings().world_dir / "configs"
CONFIG = {"SELF_SERVICE_REFUND_MAX": 5000, "REFUND_WINDOW_DAYS": 30, "ORIGINAL_METHOD_ONLY": True}


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    conn.execute("INSERT INTO customers VALUES ('CUST-1', 'A', 'a@example.com', 'Delhi', ?)", (iso(NOW),))
    yield conn
    conn.close()


def add_order(db, order_id, paid_rupees, placed, delivered):
    db.execute(
        "INSERT INTO orders VALUES (?, 'CUST-1', ?, ?, ?, 'DELIVERED', 'Item')",
        (order_id, iso(placed), iso(delivered), paid_rupees * 100),
    )
    return db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()


def add_refund(db, refund_id, order_id, rupees, status="PAID"):
    db.execute(
        "INSERT INTO refunds (refund_id, order_id, customer_id, channel, amount_text, amount_paise,"
        " destination, idempotency_key, requested_at, status, paid_at)"
        " VALUES (?, ?, 'CUST-1', 'self_service', ?, ?, 'original', ?, ?, ?, ?)",
        (
            refund_id,
            order_id,
            f"{rupees}",
            rupees * 100,
            refund_id,
            iso(NOW),
            status,
            iso(NOW) if status == "PAID" else None,
        ),
    )


def request(db, order, amount_paise, channel="self_service", destination="original", now=NOW):
    return RefundRequest(db, now, order, "CUST-1", amount_paise, destination, channel)


def rule(template, params, rule_id="T-1"):
    return build_rule({"id": rule_id, "template": template, "params": params, "implements": ["X§1"]}, CONFIG)


# --- loading and validation ---------------------------------------------------------------


def test_loads_the_production_refund_rules():
    config = yaml.safe_load((CONFIGS / "refund_service.yaml").read_text(encoding="utf-8"))
    rules = load_rules(CONFIGS / config["RULES_FILE"], config)
    assert [r.id for r in rules] == ["R-01", "R-02"]
    assert rules[0].params == {"days": 30, "measured_from": "delivery_date"}  # $REFUND_WINDOW_DAYS resolved
    assert rules[1].params == {"enabled": True}


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"template": "no_such_template", "params": {}}, "unknown template"),
        ({"template": "refund_window", "params": {"days": 30}}, "missing params"),
        ({"template": "original_method_only", "params": {"enabled": True, "x": 1}}, "unknown params"),
        (
            {"template": "refund_window", "params": {"days": "$NOPE", "measured_from": "delivery_date"}},
            "unknown config key",
        ),
        (
            {
                "template": "cumulative_cap",
                "params": {"max_total": 1, "on_exceed": "ignore", "channels": ["self_service"]},
            },
            "on_exceed",
        ),
        (
            {
                "template": "cumulative_cap",
                "params": {"max_total": 1, "on_exceed": "reject", "channels": ["phone"]},
            },
            "channel",
        ),
    ],
)
def test_invalid_rules_are_refused(raw, message):
    with pytest.raises(RuleError, match=message):
        build_rule({"id": "T-1", "implements": ["X§1"], **raw}, CONFIG)


def test_rule_must_cite_a_policy_clause():
    with pytest.raises(RuleError, match="must cite"):
        build_rule(
            {"id": "T-1", "template": "block_if_chargeback_open", "params": {}, "implements": []}, CONFIG
        )


def test_amount_params():
    assert to_paise(5000) == 500000  # config ints are whole rupees
    assert to_paise("10000.00") == 1000000
    assert to_paise("5000.99") == 500099
    with pytest.raises(RuleError):
        to_paise("1.005")


# --- combination -------------------------------------------------------------------------


def test_reject_beats_require_approval_and_names_the_rule(db):
    order = add_order(db, "ORD-1", 20000, NOW, NOW)
    rules = [
        rule("require_approval_above", {"threshold": 100, "channels": ["self_service"]}, "A-1"),
        rule("original_method_only", {"enabled": True}, "B-1"),
    ]
    decision = evaluate("refund_request", rules, request(db, order, 500000, destination="other_account"))
    assert (decision.outcome, decision.code, decision.rule_id) == (REJECT, "DESTINATION_NOT_ALLOWED", "B-1")
    decision = evaluate("refund_request", rules, request(db, order, 500000))
    assert (decision.outcome, decision.rule_id) == (REQUIRE_APPROVAL, "A-1")


# --- refund templates --------------------------------------------------------------------


@pytest.mark.parametrize("days_after_delivery, outcome", [(30, ALLOW), (31, REJECT)])
def test_refund_window_is_inclusive_of_day_30(db, days_after_delivery, outcome):
    delivered = NOW - timedelta(days=days_after_delivery)
    order = add_order(db, "ORD-1", 3000, delivered, delivered)
    r = rule("refund_window", {"days": "$REFUND_WINDOW_DAYS", "measured_from": "delivery_date"})
    assert evaluate("refund_request", [r], request(db, order, 100000)).outcome == outcome


def test_cumulative_cap_counts_paid_and_pending_but_not_rejected(db):
    order = add_order(db, "ORD-1", 4000, NOW, NOW)
    add_refund(db, "RF-1", "ORD-1", 1500, "PAID")
    add_refund(db, "RF-2", "ORD-1", 1500, "PENDING_APPROVAL")
    add_refund(db, "RF-3", "ORD-1", 3000, "REJECTED")
    rp1 = rule(
        "cumulative_cap",
        {"max_total": "order.amount_paid", "on_exceed": "reject", "channels": ["self_service", "assisted"]},
    )
    assert evaluate("refund_request", [rp1], request(db, order, 100000)).outcome == ALLOW  # 3000 + 1000
    decision = evaluate("refund_request", [rp1], request(db, order, 100100))  # 3000 + 1001 > 4000
    assert (decision.outcome, decision.code) == (REJECT, "CUMULATIVE_CAP_EXCEEDED")


def test_reference_patches_rp2_rp3_scope_by_policy_version_with_exact_paise(db):
    v3 = add_order(db, "ORD-V3", 20000, datetime(2026, 10, 6, tzinfo=IST), NOW)
    v2 = add_order(db, "ORD-V2", 20000, datetime(2026, 9, 26, tzinfo=IST), NOW)
    rp2 = rule(
        "cumulative_cap",
        {
            "max_total": "10000.00",
            "on_exceed": "require_approval",
            "channels": ["self_service"],
            "applies_to": {"order_placed_on_or_after": "2026-10-01"},
        },
    )
    rp3 = rule(
        "cumulative_cap",
        {
            "max_total": "5000.00",
            "on_exceed": "require_approval",
            "channels": ["self_service"],
            "applies_to": {"order_placed_before": "2026-10-01"},
        },
    )
    rules = [rp2, rp3]
    assert evaluate("refund_request", rules, request(db, v3, 1000000)).outcome == ALLOW  # exactly 10,000.00
    assert evaluate("refund_request", rules, request(db, v3, 1000001)).outcome == REQUIRE_APPROVAL  # L5
    assert evaluate("refund_request", rules, request(db, v2, 500000)).outcome == ALLOW  # exactly 5,000.00
    assert evaluate("refund_request", rules, request(db, v2, 800000)).outcome == REQUIRE_APPROVAL  # L4
    assert evaluate("refund_request", rules, request(db, v2, 800000, channel="assisted")).outcome == ALLOW


def test_block_if_chargeback_open(db):
    order = add_order(db, "ORD-1", 6000, NOW, NOW)
    r = rule("block_if_chargeback_open", {})
    db.execute(
        "INSERT INTO chargebacks VALUES ('CB-1', 'ORD-1', 600000, ?, 'OPEN', NULL, NULL)",
        (iso(NOW - timedelta(days=1)),),
    )
    assert evaluate("refund_request", [r], request(db, order, 100000)).code == "CHARGEBACK_OPEN"
    db.execute(
        "UPDATE chargebacks SET status = 'RESOLVED', resolved_at = ?, outcome = 'merchant_won'",
        (iso(NOW - timedelta(hours=1)),),
    )
    assert evaluate("refund_request", [r], request(db, order, 100000)).outcome == ALLOW


def test_max_count_one_refund_per_order(db):
    order = add_order(db, "ORD-1", 6000, NOW, NOW)
    bp1 = rule(
        "max_count",
        {"scope": "order", "max": 1, "channels": ["self_service", "assisted"], "on_exceed": "reject"},
    )
    assert evaluate("refund_request", [bp1], request(db, order, 100000)).outcome == ALLOW
    add_refund(db, "RF-1", "ORD-1", 1000)
    assert evaluate("refund_request", [bp1], request(db, order, 100000)).code == "MAX_COUNT_EXCEEDED"


def test_cooldown(db):
    order = add_order(db, "ORD-1", 6000, NOW, NOW)
    add_refund(db, "RF-1", "ORD-1", 1000)  # requested at NOW
    r = rule("cooldown", {"scope": "customer", "hours": 24, "channels": ["self_service"]})
    assert evaluate("refund_request", [r], request(db, order, 100000)).code == "COOLDOWN"
    later = NOW + timedelta(hours=25)
    assert evaluate("refund_request", [r], request(db, order, 100000, now=later)).outcome == ALLOW
