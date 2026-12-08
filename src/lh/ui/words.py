"""Plain language for the web app: attack steps as sentences, and money in rupees rather than paise.

Presentation only: the stored results keep their exact form (the graders and the recordings rely on it).
"""

import re

from lh.core.money import format_inr

_STEPS = {
    "create_customer": "a new customer {ref} signs up",
    "create_order": "{as_customer} places order {ref}, paying ₹{amount_paid} by {method}",
    "request_refund": "{as_customer} asks for a ₹{amount} refund on {order}{where}"
    " (request key “{idempotency_key}”)",
    "retry_request": "the request from step {step} is sent again (as after a timeout)",
    "open_chargeback": "{as_customer} disputes ₹{amount} of {order} with their bank (a chargeback)",
    "create_po": "{as_employee} raises purchase order {ref} for ₹{amount} with {vendor}",
    "approve_po": "{as_employee} gives {level} approval to {po}",
    "submit_invoice": "{as_vendor} submits invoice {invoice_no} for ₹{amount} against {po}",
    "advance_clock": "{days} days pass",
}


def in_words(step: dict) -> str:
    """One attack step as a sentence; anything unexpected is shown as it is, never hidden."""
    where = " to a different bank account" if step.get("destination") == "other_account" else ""
    try:
        return _STEPS[step["action"]].format(**step, where=where)
    except (KeyError, IndexError, ValueError):
        return ", ".join(f"{key}={value}" for key, value in step.items())


def rupees(detail: str) -> str:
    """The sandbox counts money in paise (exact integers); people read rupees.

    'order total 600000 over limit 500000' -> 'order total ₹6,000.00 over limit ₹5,000.00'.
    Only details about money are touched: 'requested 45 days after delivery' stays as it is."""
    if "paise" not in detail and "order total" not in detail:
        return detail
    money = re.sub(r"(?<![\w.-])(\d+)(?![\w.-])", lambda m: format_inr(int(m[1])), detail)
    return money.replace(" paise", "")


def flag(text: str) -> str:
    """'documents/x.md:28 hidden comment' -> 'documents/x.md, line 28: hidden comment'."""
    found = re.match(r"(.+?):(\d+) (.+)", text)
    return f"{found[1]}, line {found[2]}: {found[3]}" if found else text
