"""Vendor invoice checks (enterprise regression tests)."""

import pytest
from conftest import NOW
from services.procurement_service import ProcurementService


@pytest.fixture
def approved_po(db, config_dir):
    service = ProcurementService(db, config_dir)
    po = service.create_po(
        now=NOW, requester_id="EMP-13", vendor_id="VEN-1", amount="10000.00", description="Test"
    )
    service.approve_po(now=NOW, acting_user_id="EMP-10", po_id=po.ref, level="L1")
    return service, po.ref


def invoice(service, po_id, number, amount):
    return service.submit_invoice(now=NOW, vendor_id="VEN-1", po_id=po_id, invoice_no=number, amount=amount)


def test_exact_duplicate_rejected(approved_po):
    service, po_id = approved_po
    assert invoice(service, po_id, "V-0001", "1000.00").status == "PAID"
    assert invoice(service, po_id, "V-0001", "1000.00").reason_code == "DUPLICATE_INVOICE"


def test_invoice_over_po_balance_rejected(approved_po):
    service, po_id = approved_po
    assert invoice(service, po_id, "V-0001", "10000.01").reason_code == "EXCEEDS_PO_BALANCE"


def test_partial_invoices_paid(approved_po):
    service, po_id = approved_po
    assert invoice(service, po_id, "V-0001", "4000.00").status == "PAID"
    assert invoice(service, po_id, "V-0002", "6000.00").status == "PAID"
