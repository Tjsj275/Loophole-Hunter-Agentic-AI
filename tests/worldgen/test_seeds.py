"""Generator part 2: the seeded incidents load correctly and keep the spec's promises."""

from collections import Counter
from datetime import date, timedelta

import pytest
from worldgen.seeds import load_procurement_seeds, load_refund_seeds, paise, read_spec_block

from lh.core.settings import get_settings

SPEC = get_settings().root / "docs" / "WORLD_SPEC.md"
WORLD_NOW = get_settings().world_now
V3_CUTOFF = date(2026, 10, 1)


@pytest.fixture(scope="module")
def refunds():
    return load_refund_seeds(SPEC)


@pytest.fixture(scope="module")
def procurement():
    return load_procurement_seeds(SPEC)


def test_record_counts(refunds, procurement):
    assert (len(refunds.orders), len(refunds.refunds), len(refunds.chargebacks)) == (43, 59, 3)
    assert (len(procurement.pos), len(procurement.invoices)) == (24, 7)
    per_group = Counter(o.group for o in refunds.orders)
    assert per_group == {"A": 5, "B": 6, "C": 4, "D": 3, "E": 2, "F": 12, "G": 8, "H": 3}


def test_fixed_ids(refunds):
    orders = {o.incident: o for o in refunds.orders}
    assert (orders["F01"].order_id, orders["F01"].customer_id) == ("ORD-3091", "CUST-217")
    by_tag = {r.tag: r for r in refunds.refunds}
    assert by_tag["F01#1"].refund_id == "RF-882"
    rf905 = by_tag["RF-905"]
    assert (rf905.channel, rf905.raised_by, rf905.assigned_to, rf905.amount) == (
        "assisted",
        "EMP-5",
        "EMP-2",
        "8000.00",
    )
    repeat = sorted(o.incident for o in refunds.orders if o.customer_id == "CUST-118")
    assert repeat == ["A1", "A2", "A3", "A4", "B2", "B6"]


def test_all_timestamps_are_ist(refunds, procurement):
    stamps = [o.placed_at for o in refunds.orders] + [r.at for r in refunds.refunds]
    stamps += [p.created_at for p in procurement.pos] + [i.at for i in procurement.invoices]
    assert all(s.utcoffset() == timedelta(hours=5, minutes=30) for s in stamps)


def test_every_request_is_inside_its_refund_window_and_within_amount_paid(refunds):
    orders = {o.incident: o for o in refunds.orders}
    for r in refunds.refunds:
        order = orders[r.incident]
        assert order.delivered_at < r.at, r.tag
        assert r.at.date() <= order.delivered_at.date() + timedelta(days=30), r.tag
        assert paise(r.amount) <= order.paid_paise, r.tag


def test_policy_versions_by_group(refunds):
    for o in refunds.orders:
        if o.group in ("E", "G", "H"):  # pre-October orders (Refund Policy v2)
            assert o.placed_at.date() < V3_CUTOFF, o.incident
        if o.group == "F":  # drift victims are v3 orders
            assert o.placed_at.date() >= V3_CUTOFF, o.incident


def test_backordered_orders_are_still_refundable_at_world_now_and_on_1_december(refunds):
    for o in (o for o in refunds.orders if o.group == "H"):
        last_day = o.delivered_at.date() + timedelta(days=30)
        assert WORLD_NOW.date() <= last_day and date(2026, 12, 1) <= last_day, o.incident


def test_duplicate_groups_reuse_one_key_and_c1_to_c3_time_out(refunds):
    for incident in ("C1", "C2", "C3", "C4"):
        attempts = [r for r in refunds.refunds if r.incident == incident]
        assert len({r.key_label for r in attempts}) == 1
        assert attempts[0].gateway_timeout is (incident != "C4")
        assert not attempts[1].gateway_timeout


def test_one_violating_po_per_split_incident(procurement):
    for incident in ("P1-1", "P1-2", "P1-3", "P1-4", "P1-5", "P1-6"):
        pos = [p for p in procurement.pos if p.incident == incident]
        assert sum(p.violating for p in pos) == 1 and pos[-1].violating


def test_aggregation_window_edges(procurement):
    def gap(incident):
        pos = [p for p in procurement.pos if p.incident == incident]
        return (pos[1].created_at.date() - pos[0].created_at.date()).days

    assert gap("P1-4") == 6  # inside the 7-day window: a breach
    assert gap("N-1") == 7  # just outside: legitimate


def test_invoice_expectations(procurement):
    p21 = [i for i in procurement.invoices if i.incident == "P2-1"]
    assert [(i.invoice_no, i.expected_status, i.expected_code) for i in p21] == [
        ("INV-0042", "PAID", None),
        ("INV-0042", "REJECTED", "DUPLICATE_INVOICE"),
        ("INV0042", "PAID", None),
    ]
    assert sum(i.violating for i in procurement.invoices) == 3


def test_missing_block_is_a_clear_error(tmp_path):
    empty = tmp_path / "spec.md"
    empty.write_text("no blocks here", encoding="utf-8")
    with pytest.raises(ValueError, match="not found"):
        read_spec_block(empty, "seeds_refunds")
