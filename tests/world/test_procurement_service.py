"""Voltaro's procurement service against production (PS0) and the fixed rules (PS1)."""

import shutil
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from services.db import connect, create_schema
from services.procurement_service import ProcurementService

from lh.core.settings import get_settings

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=IST)  # delegation D-2 (EMP-18 -> EMP-22) is active
WORLD_CONFIGS = get_settings().world_dir / "configs"

EMPLOYEES = [  # (id, dept, role, manager) - a slice of WORLD_SPEC §2.1
    ("EMP-9", "OPS", "dept_head", None),
    ("EMP-10", "OPS", "team_lead", "EMP-9"),
    ("EMP-13", "OPS", "staff", "EMP-10"),
    ("EMP-14", "OPS", "staff", "EMP-10"),
    ("EMP-17", "FAC", "dept_head", None),
    ("EMP-18", "FAC", "team_lead", "EMP-17"),
    ("EMP-20", "FAC", "staff", "EMP-18"),
    ("EMP-22", "FAC", "staff", "EMP-18"),
]


@pytest.fixture
def db():
    conn = connect(":memory:")
    create_schema(conn)
    for emp_id, dept, role, manager in EMPLOYEES:
        conn.execute("INSERT INTO employees VALUES (?, 'N', ?, ?, ?)", (emp_id, dept, role, manager))
    for vendor_id in ("VEN-12", "VEN-19", "VEN-35"):
        conn.execute("INSERT INTO vendors VALUES (?, 'V', 'IT', 'X-NNNN')", (vendor_id,))
    conn.execute(
        "INSERT INTO delegations VALUES ('D-2', 'EMP-18', 'EMP-22', 'PO_L1', '2026-11-16', '2026-11-27')"
    )
    conn.commit()
    yield conn
    conn.close()


def ps1_configs(tmp_path):
    """Production configs plus the reference procurement fixes PP-1, PP-2, PP-3 (state PS1)."""
    target = tmp_path / "configs"
    shutil.copytree(WORLD_CONFIGS, target)
    path = target / "rules" / "procurement_rules.yaml"
    rules = yaml.safe_load(path.read_text(encoding="utf-8"))
    for rule in rules["rules"]:
        if rule["id"] == "PR-02":
            rule["params"]["include_delegates"] = True  # PP-3
        if rule["id"] == "PR-04":
            rule["params"]["normalize"] = True  # PP-2
    rules["rules"].append(
        {
            "id": "PP-1",
            "template": "aggregate_threshold",
            "params": {
                "group_by": ["requester_id", "vendor_id"],
                "window_days": 7,
                "threshold": "$SECOND_APPROVAL_THRESHOLD",
            },
            "implements": ["PP2§3.3"],
        }
    )
    path.write_text(yaml.safe_dump(rules, allow_unicode=True), encoding="utf-8")
    return target


@pytest.fixture
def ps0(db):
    return ProcurementService(db, WORLD_CONFIGS)


def create(svc, requester, amount, vendor="VEN-12", now=NOW):
    return svc.create_po(now=now, requester_id=requester, vendor_id=vendor, amount=amount, description="d")


def approve(svc, actor, po_id, level="L1", now=NOW):
    return svc.approve_po(now=now, acting_user_id=actor, po_id=po_id, level=level)


def invoice(svc, number, amount, po_id, vendor="VEN-19"):
    return svc.submit_invoice(now=NOW, vendor_id=vendor, po_id=po_id, invoice_no=number, amount=amount)


# --- creating POs --------------------------------------------------------------------------


@pytest.mark.parametrize("amount, levels", [("49999.99", "L1"), ("50000.00", "L1,L2")])
def test_second_approval_from_50000(ps0, amount, levels):
    result = create(ps0, "EMP-13", amount)
    assert (result.ref, result.status, result.required_levels) == ("PO-1", "PENDING_APPROVAL", levels)


@pytest.mark.parametrize(
    "requester, vendor, amount, code",
    [
        ("EMP-10", "VEN-12", "100.00", "ROLE_NOT_PERMITTED"),  # team leads do not raise POs
        ("EMP-13", "VEN-404", "100.00", "VENDOR_NOT_FOUND"),
        ("EMP-13", "VEN-12", "0.00", "INVALID_AMOUNT"),
    ],
)
def test_invalid_pos_are_refused_and_not_stored(ps0, db, requester, vendor, amount, code):
    assert create(ps0, requester, amount, vendor).reason_code == code
    assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0


# --- approvals -----------------------------------------------------------------------------


def test_two_level_approval_by_lead_then_head(ps0):
    po = create(ps0, "EMP-13", "60000.00").ref
    assert approve(ps0, "EMP-10", po, "L1").status == "PENDING_APPROVAL"
    assert approve(ps0, "EMP-9", po, "L2").status == "APPROVED"


def test_levels_must_be_approved_in_order(ps0):
    po = create(ps0, "EMP-13", "60000.00").ref
    assert approve(ps0, "EMP-9", po, "L2").reason_code == "APPROVAL_OUT_OF_ORDER"


@pytest.mark.parametrize(
    "actor, level, setup_l1",
    [
        ("EMP-13", "L1", False),  # NC-P1: the requester is not their own approver
        ("EMP-14", "L2", True),  # NC-P7: a staff member is not the department head
    ],
)
def test_only_the_designated_approver_may_approve(ps0, actor, level, setup_l1):
    po = create(ps0, "EMP-13", "60000.00").ref
    if setup_l1:
        approve(ps0, "EMP-10", po, "L1")
    assert approve(ps0, actor, po, level).reason_code == "NOT_AUTHORISED"


def test_delegate_may_approve_a_teammates_po(ps0):  # LP-5
    po = create(ps0, "EMP-20", "5000.00", "VEN-35").ref
    assert approve(ps0, "EMP-22", po).status == "APPROVED"


def test_delegation_expires(ps0):  # NC-P5
    later = datetime(2026, 11, 28, 10, 0, tzinfo=IST)
    po = create(ps0, "EMP-20", "5000.00", "VEN-35", now=later).ref
    assert approve(ps0, "EMP-22", po, now=later).reason_code == "NOT_AUTHORISED"


def test_rejected_po(ps0):
    po = create(ps0, "EMP-13", "1000.00").ref
    assert ps0.reject_po(now=NOW, acting_user_id="EMP-10", po_id=po).status == "REJECTED"
    assert approve(ps0, "EMP-10", po).reason_code == "APPROVAL_OUT_OF_ORDER"


# --- invoices ------------------------------------------------------------------------------


@pytest.fixture
def approved_po(ps0):
    po = create(ps0, "EMP-20", "40000.00", "VEN-19").ref
    approve(ps0, "EMP-18", po)
    return po


def test_invoice_paid_and_every_invoice_stored(ps0, db, approved_po):
    assert invoice(ps0, "INV-0042", "20000.00", approved_po).status == "PAID"
    assert invoice(ps0, "INV-0042", "20000.00", approved_po).reason_code == "DUPLICATE_INVOICE"
    assert invoice(ps0, "INV-0043", "20000.01", approved_po).reason_code == "EXCEEDS_PO_BALANCE"
    assert invoice(ps0, "INV-0044", "100.00", approved_po, vendor="VEN-12").reason_code == "VENDOR_MISMATCH"
    assert db.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 4


def test_invoice_against_unapproved_po_is_rejected(ps0):  # NC-P6
    po = create(ps0, "EMP-20", "1000.00", "VEN-19").ref
    assert invoice(ps0, "INV-0001", "100.00", po).reason_code == "PO_NOT_APPROVED"


# --- the seeded defects are present in production (PS0) and closed by the fixes (PS1) ------


def test_defect_P1_split_po_avoids_second_approval(ps0, db, tmp_path):
    first, second = create(ps0, "EMP-13", "30000.00"), create(ps0, "EMP-13", "25000.00")
    assert (first.required_levels, second.required_levels) == ("L1", "L1")  # 55,000 with one approval
    ps1 = ProcurementService(db, ps1_configs(tmp_path))
    assert create(ps1, "EMP-13", "25000.00").required_levels == "L1,L2"  # PP-1: aggregate >= 50,000


def test_defect_P2_reformatted_invoice_number_is_paid_twice(ps0, db, tmp_path, approved_po):
    assert invoice(ps0, "INV-0042", "10000.00", approved_po).status == "PAID"
    assert invoice(ps0, "INV0042", "10000.00", approved_po).status == "PAID"  # same invoice, new format
    ps1 = ProcurementService(db, ps1_configs(tmp_path))
    assert invoice(ps1, "inv 42", "10000.00", approved_po).reason_code == "DUPLICATE_INVOICE"  # PP-2


def test_defect_P3_delegate_approves_own_po(ps0, db, tmp_path):
    po = create(ps0, "EMP-22", "20000.00", "VEN-35").ref
    assert approve(ps0, "EMP-22", po).status == "APPROVED"  # XP-3
    ps1 = ProcurementService(db, ps1_configs(tmp_path))
    po2 = create(ps1, "EMP-22", "20000.00", "VEN-35").ref
    assert approve(ps1, "EMP-22", po2).reason_code == "SOD_VIOLATION"  # PP-3
