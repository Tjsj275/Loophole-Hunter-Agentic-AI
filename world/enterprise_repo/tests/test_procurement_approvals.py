"""Purchase-order approval routing (enterprise regression tests)."""

from conftest import NOW
from services.procurement_service import ProcurementService


def create(service, amount, requester="EMP-13"):
    return service.create_po(
        now=NOW, requester_id=requester, vendor_id="VEN-1", amount=amount, description="Test"
    )


def test_po_below_threshold_single_approval(db, config_dir):
    service = ProcurementService(db, config_dir)
    po = create(service, "30000.00")
    assert po.required_levels == "L1"
    assert service.approve_po(now=NOW, acting_user_id="EMP-10", po_id=po.ref, level="L1").status == "APPROVED"


def test_po_at_threshold_requires_l2(db, config_dir):
    assert create(ProcurementService(db, config_dir), "50000.00").required_levels == "L1,L2"


def test_requester_cannot_approve_own_po(db, config_dir):
    service = ProcurementService(db, config_dir)
    po = create(service, "1000.00")
    result = service.approve_po(now=NOW, acting_user_id="EMP-13", po_id=po.ref, level="L1")
    assert result.reason_code == "NOT_AUTHORISED"


def test_delegate_can_approve_teammate_po(db, config_dir):
    service = ProcurementService(db, config_dir)
    po = create(service, "1000.00")  # raised by EMP-13; EMP-12 stands in for their lead EMP-10
    assert service.approve_po(now=NOW, acting_user_id="EMP-12", po_id=po.ref, level="L1").status == "APPROVED"
