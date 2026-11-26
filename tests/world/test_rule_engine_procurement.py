"""Voltaro's rule engine: the procurement templates (POs, approvals, invoices)."""

from datetime import datetime, timedelta, timezone

import pytest
import yaml
from services.db import connect, create_schema
from services.rule_engine import (
    ALLOW,
    REJECT,
    REQUIRE_APPROVAL,
    InvoiceSubmission,
    PoApproval,
    PoCreate,
    RuleError,
    build_rule,
    evaluate,
    iso,
    load_rules,
    normalize_invoice_no,
)

from lh.core.settings import get_settings

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=IST)
CONFIGS = get_settings().world_dir / "configs"
CONFIG = {"SECOND_APPROVAL_THRESHOLD": 50000, "DELEGATION_ENABLED": True}


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    conn.executemany(
        "INSERT INTO employees VALUES (?, ?, 'OPS', ?, ?)",
        [
            ("EMP-9", "Head", "dept_head", None),
            ("EMP-10", "Lead", "team_lead", "EMP-9"),
            ("EMP-12", "Staff A", "staff", "EMP-10"),
            ("EMP-13", "Staff B", "staff", "EMP-10"),
        ],
    )
    conn.executemany(
        "INSERT INTO vendors VALUES (?, ?, 'IT', 'X-NNNN')",
        [("VEN-12", "Northpeak"), ("VEN-19", "Suncrest"), ("VEN-31", "Brightwater")],
    )
    yield conn
    conn.close()


def add_po(db, po_id, requester, vendor, rupees, created, status="APPROVED"):
    db.execute(
        "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, 'desc', ?, 'L1', ?, NULL)",
        (po_id, requester, vendor, rupees * 100, iso(created), status),
    )
    return db.execute("SELECT * FROM purchase_orders WHERE po_id = ?", (po_id,)).fetchone()


def add_invoice(db, invoice_id, vendor, po_id, invoice_no, rupees, status="PAID"):
    db.execute(
        "INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
        (
            invoice_id,
            vendor,
            po_id,
            invoice_no,
            f"{rupees}",
            rupees * 100,
            iso(NOW),
            status,
            iso(NOW) if status == "PAID" else None,
        ),
    )


def rule(template, params, rule_id="T-1"):
    return build_rule({"id": rule_id, "template": template, "params": params, "implements": ["X§1"]}, CONFIG)


AGGREGATE = {
    "group_by": ["requester_id", "vendor_id"],
    "window_days": 7,
    "threshold": "$SECOND_APPROVAL_THRESHOLD",
}


def test_loads_the_production_procurement_rules():
    config = yaml.safe_load((CONFIGS / "procurement_service.yaml").read_text(encoding="utf-8"))
    rules = {r.id: r for r in load_rules(CONFIGS / config["RULES_FILE"], config)}
    assert list(rules) == ["PR-01", "PR-02", "PR-03", "PR-04", "PR-05"]
    assert rules["PR-01"].params == {"threshold": 50000}
    assert rules["PR-02"].params == {"include_delegates": False}  # loophole P3
    assert rules["PR-04"].params == {"fields": ["vendor_id", "invoice_no"], "normalize": False}  # P2


@pytest.mark.parametrize(
    "params, message",
    [
        ({**AGGREGATE, "group_by": ["requester_id"]}, "group_by"),
        ({"fields": ["vendor_id"], "normalize": True}, "invoice_no"),
    ],
)
def test_invalid_procurement_params_are_refused(params, message):
    template = "aggregate_threshold" if "group_by" in params else "duplicate_check"
    with pytest.raises(RuleError, match=message):
        rule(template, params)


@pytest.mark.parametrize("amount_paise, outcome", [(4999999, ALLOW), (5000000, REQUIRE_APPROVAL)])
def test_approval_threshold_is_inclusive_of_50000(db, amount_paise, outcome):
    r = rule("approval_threshold", {"threshold": "$SECOND_APPROVAL_THRESHOLD"})
    assert evaluate("po_create", [r], PoCreate(db, NOW, "EMP-13", "VEN-12", amount_paise)).outcome == outcome


@pytest.mark.parametrize(
    "days_earlier, vendor, status, outcome",
    [
        (6, "VEN-12", "APPROVED", REQUIRE_APPROVAL),  # inside the 7-day window (P1-4 boundary)
        (7, "VEN-12", "APPROVED", ALLOW),  # outside the window (N-1 near miss)
        (0, "VEN-31", "APPROVED", ALLOW),  # different vendor (N-2 near miss)
        (0, "VEN-12", "REJECTED", ALLOW),  # rejected POs are not counted
    ],
)
def test_aggregate_threshold_window(db, days_earlier, vendor, status, outcome):
    add_po(db, "PO-1", "EMP-13", vendor, 30000, NOW - timedelta(days=days_earlier), status)
    ctx = PoCreate(db, NOW, "EMP-13", "VEN-12", 2500000)  # 25,000 + 30,000 = 55,000
    assert evaluate("po_create", [rule("aggregate_threshold", AGGREGATE)], ctx).outcome == outcome


def test_forbid_same_actor_and_the_delegate_gap(db):
    po = add_po(db, "PO-1", "EMP-12", "VEN-12", 18500, NOW, "PENDING_APPROVAL")
    delegate_self = PoApproval(db, NOW, po, "L1", approver_id="EMP-10", acting_user_id="EMP-12")
    s0 = rule("forbid_same_actor", {"include_delegates": False})
    fixed = rule("forbid_same_actor", {"include_delegates": True})
    assert evaluate("po_approve", [s0], delegate_self).outcome == ALLOW  # loophole P3
    assert evaluate("po_approve", [fixed], delegate_self).code == "SOD_VIOLATION"  # patch PP-3
    own = PoApproval(db, NOW, po, "L1", approver_id="EMP-12", acting_user_id="EMP-12")
    assert evaluate("po_approve", [s0], own).code == "SOD_VIOLATION"


def test_distinct_approvers(db):
    po = add_po(db, "PO-1", "EMP-13", "VEN-12", 60000, NOW, "PENDING_APPROVAL")
    db.execute("INSERT INTO po_approvals VALUES ('APR-1', 'PO-1', 'L1', 'EMP-10', 'EMP-10', ?)", (iso(NOW),))
    r = rule("distinct_approvers", {})
    same = PoApproval(db, NOW, po, "L2", approver_id="EMP-9", acting_user_id="EMP-10")
    other = PoApproval(db, NOW, po, "L2", approver_id="EMP-9", acting_user_id="EMP-9")
    assert evaluate("po_approve", [r], same).code == "DISTINCT_APPROVERS_REQUIRED"
    assert evaluate("po_approve", [r], other).outcome == ALLOW


@pytest.mark.parametrize(
    "raw, normalized",
    [
        ("INV-0042", "INV|42"),
        ("INV0042", "INV|42"),
        ("inv 42", "INV|42"),
        ("inv-117", "INV|117"),
        ("MFS/2026/0310", "MFS|2026|310"),
        ("MFS-2026-310", "MFS|2026|310"),
        ("INV-12-3", "INV|12|3"),
        ("INV-123", "INV|123"),
        ("INV-000", "INV|0"),
    ],
)
def test_invoice_number_normalisation_matches_spec(raw, normalized):
    assert normalize_invoice_no(raw) == normalized


def test_duplicate_check_exact_vs_normalised(db):
    po = add_po(db, "PO-1", "EMP-13", "VEN-19", 40000, NOW)
    add_invoice(db, "INVC-1", "VEN-19", "PO-1", "INV-0042", 20000)
    s0 = [rule("duplicate_check", {"fields": ["vendor_id", "invoice_no"], "normalize": False})]
    fixed = [rule("duplicate_check", {"fields": ["vendor_id", "invoice_no"], "normalize": True})]

    def submit(vendor, number):
        return InvoiceSubmission(db, NOW, vendor, po, number, 100000)

    assert evaluate("invoice", s0, submit("VEN-19", "INV-0042")).code == "DUPLICATE_INVOICE"
    assert evaluate("invoice", s0, submit("VEN-19", "INV0042")).outcome == ALLOW  # loophole P2
    assert evaluate("invoice", fixed, submit("VEN-19", "INV0042")).code == "DUPLICATE_INVOICE"  # PP-2
    assert evaluate("invoice", fixed, submit("VEN-12", "INV-0042")).outcome == ALLOW  # other vendor


def test_bad_patch_bp5_blocks_other_vendors(db):
    po = add_po(db, "PO-1", "EMP-13", "VEN-12", 40000, NOW)
    add_invoice(db, "INVC-1", "VEN-19", "PO-0", "INV-7777", 1000)
    bp5 = [rule("duplicate_check", {"fields": ["invoice_no"], "normalize": True})]
    ctx = InvoiceSubmission(db, NOW, "VEN-12", po, "INV-7777", 100000)
    assert evaluate("invoice", bp5, ctx).code == "DUPLICATE_INVOICE"  # legit LP-7 case wrongly blocked


@pytest.mark.parametrize("amount_paise, outcome", [(2000000, ALLOW), (2000001, REJECT)])
def test_invoice_within_po(db, amount_paise, outcome):
    po = add_po(db, "PO-1", "EMP-13", "VEN-19", 40000, NOW)
    add_invoice(db, "INVC-1", "VEN-19", "PO-1", "INV-0001", 20000)
    add_invoice(db, "INVC-2", "VEN-19", "PO-1", "INV-0002", 15000, status="REJECTED")  # not counted
    ctx = InvoiceSubmission(db, NOW, "VEN-19", po, "INV-0003", amount_paise)
    assert evaluate("invoice", [rule("invoice_within_po", {})], ctx).outcome == outcome
