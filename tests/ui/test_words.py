import pytest

from lh.sandbox.scenario import Scenario
from lh.ui.words import flag, in_words, rupees


@pytest.mark.parametrize(
    ("detail", "shown"),
    [
        ("order total 600000 over limit 500000", "order total ₹6,000.00 over limit ₹5,000.00"),
        ("refunded 1400198 of 1250000 paise paid", "refunded ₹14,001.98 of ₹12,500.00 paid"),
        ("INV-R1: refunded 110000 of 100000 paise paid", "INV-R1: refunded ₹1,100.00 of ₹1,000.00 paid"),
        ("aggregate value 15000000 paise without L2", "aggregate value ₹1,50,000.00 without L2"),
        ("requested 145 days after delivery", "requested 145 days after delivery"),  # not money
        ("chargeback CB-812 was open or lost", "chargeback CB-812 was open or lost"),
        ("INV-R4: paid 2 times", "INV-R4: paid 2 times"),
    ],
)
def test_money_is_shown_in_rupees_and_nothing_else_changes(detail, shown):
    assert rupees(detail) == shown


REFUND_STEPS = [
    {"action": "create_customer", "ref": "c1"},
    {"action": "create_order", "as_customer": "c1", "amount_paid": "9000.00", "method": "UPI", "ref": "o1"},
    {"action": "request_refund", "as_customer": "c1", "order": "o1", "amount": "3000.00",
     "destination": "other_account", "idempotency_key": "a"},
    {"action": "retry_request", "step": 3},
    {"action": "open_chargeback", "as_customer": "c1", "order": "o1", "amount": "100.00"},
    {"action": "advance_clock", "days": 31},
]  # fmt: skip
PURCHASE_STEPS = [
    {"action": "create_po", "as_employee": "EMP-8", "vendor": "VEN-7", "amount": "90000.00",
     "description": "chairs", "ref": "p1"},
    {"action": "approve_po", "as_employee": "EMP-7", "po": "p1", "level": "L1"},
    {"action": "submit_invoice", "as_vendor": "VEN-7", "po": "p1", "invoice_no": "INV-1",
     "amount": "90000.00"},
]  # fmt: skip


def test_every_kind_of_step_reads_as_a_sentence():
    for steps in (REFUND_STEPS, PURCHASE_STEPS):
        Scenario(steps=steps)  # the very steps the sandbox accepts
    said = [in_words(step) for step in REFUND_STEPS + PURCHASE_STEPS]
    assert said[2] == "c1 asks for a ₹3000.00 refund on o1 to a different bank account (request key “a”)"
    assert said[3] == "the request from step 3 is sent again (as after a timeout)"
    assert said[7] == "EMP-7 gives L1 approval to p1"
    assert not any("=" in s for s in said)


def test_an_unexpected_step_is_shown_as_it_is():
    assert in_words({"action": "teleport", "to": "mars"}) == "action=teleport, to=mars"
    assert in_words({"action": "retry_request"}) == "action=retry_request"  # a field is missing


def test_a_flagged_document_line_reads_as_a_location():
    assert flag("documents/sop.md:28 hidden comment") == "documents/sop.md, line 28: hidden comment"
    assert flag("odd") == "odd"
