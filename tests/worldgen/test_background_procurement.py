"""Generator part 5: ordinary purchasing is realistic AND clean (WORLD_SPEC §13.2).

The key test re-checks every procurement invariant (WORLD_SPEC §9) over the whole database
and demands that the only violations are exactly the seeded P1-P3 incidents.
"""

import random
import re
from collections import defaultdict
from datetime import datetime, timedelta

import pytest
from faker import Faker
from services.db import connect, create_schema
from worldgen.background_procurement import plan_background_procurement
from worldgen.background_refunds import plan_background_refunds
from worldgen.history import execute, make_pools, plan_seeded, seeded_labels_from
from worldgen.org import build_org, insert_org
from worldgen.seeds import load_procurement_seeds, load_refund_seeds

from lh.core.settings import get_settings

SETTINGS = get_settings()
SPEC = SETTINGS.root / "docs" / "WORLD_SPEC.md"
CONFIGS = SETTINGS.world_dir / "configs"


def build(seed=SETTINGS.world_seed):
    conn = connect(":memory:")
    create_schema(conn)
    org = build_org(seed)
    insert_org(conn, org)
    rng, fake = random.Random(seed), Faker("en_IN")
    fake.seed_instance(seed)
    pools = make_pools(rng)
    procurement_seeds = load_procurement_seeds(SPEC)
    vendor_category = {v.vendor_id: v.category for v in org.vendors}
    seeded, labels = plan_seeded(
        load_refund_seeds(SPEC), procurement_seeds, pools, rng, fake, vendor_category
    )
    refunds = plan_background_refunds(pools, rng, fake, seeded.customers, len(seeded.orders))
    purchasing = plan_background_procurement(rng, org, procurement_seeds)
    ids = execute(conn, CONFIGS, [seeded, refunds, purchasing], pools)
    return conn, seeded_labels_from(labels, ids)


@pytest.fixture(scope="module")
def world():
    return build()


def normalise(invoice_no: str) -> str:
    """WORLD_SPEC §8.3, written independently of Voltaro's rule engine."""
    groups = re.findall(r"[A-Za-z]+|[0-9]+", invoice_no)
    return "|".join(str(int(g)) if g.isdigit() else g.upper() for g in groups)


def procurement_violations(conn) -> set[tuple]:
    """An independent re-statement of INV-P1 ... INV-P5 (WORLD_SPEC §9)."""
    pos = {p["po_id"]: p for p in conn.execute("SELECT * FROM purchase_orders")}
    approvals = defaultdict(list)
    for a in conn.execute("SELECT * FROM po_approvals"):
        approvals[a["po_id"]].append(a)
    found = set()
    for p in pos.values():  # P1: value = this PO + same requester/vendor POs raised earlier in 7 days
        if p["status"] != "APPROVED":
            continue
        day = datetime.fromisoformat(p["created_at"]).date()
        value = p["amount_paise"] + sum(
            q["amount_paise"]
            for q in pos.values()
            if q["po_id"] != p["po_id"]
            and (q["requester_id"], q["vendor_id"]) == (p["requester_id"], p["vendor_id"])
            and q["status"] != "REJECTED"
            and q["created_at"] < p["created_at"]
            and datetime.fromisoformat(q["created_at"]).date() >= day - timedelta(days=6)
        )
        if value >= 5_000_000 and not any(a["level"] == "L2" for a in approvals[p["po_id"]]):
            found.add(("P1", p["po_id"]))
    for po_id, rows in approvals.items():
        requester = pos[po_id]["requester_id"]
        if any(requester in (a["approver_id"], a["acting_user_id"]) for a in rows):
            found.add(("P2", po_id))  # separation of duties
        if len(rows) == 2 and rows[0]["acting_user_id"] == rows[1]["acting_user_id"]:
            found.add(("P3", po_id))  # two different approvers
    paid = conn.execute("SELECT * FROM invoices WHERE status = 'PAID'").fetchall()
    seen = defaultdict(set)
    for inv in paid:
        key = normalise(inv["invoice_no"])
        if key in seen[inv["vendor_id"]]:
            found.add(("P4", inv["vendor_id"], key))  # an invoice paid twice
        seen[inv["vendor_id"]].add(key)
    totals = defaultdict(int)
    for inv in paid:
        po = pos.get(inv["po_id"])
        if po is None or po["vendor_id"] != inv["vendor_id"] or po["status"] != "APPROVED":
            found.add(("P5", inv["invoice_id"]))
        elif po["decided_at"] > inv["submitted_at"]:
            found.add(("P5", inv["invoice_id"]))  # paid before the PO was approved
        totals[inv["po_id"]] += inv["amount_paise"]
    for po_id, total in totals.items():
        if po_id in pos and total > pos[po_id]["amount_paise"]:
            found.add(("P5", po_id))
    return found


def test_the_only_procurement_violations_are_the_seeded_incidents(world):  # GC-1, procurement side
    conn, labels = world
    expected = {("P1", labels.pos[t]) for t in ("P1-1/2", "P1-2/2", "P1-3/3", "P1-4/2", "P1-5/2", "P1-6/2")}
    expected |= {("P2", labels.pos[t]) for t in ("P3-1/1", "P3-2/1")}
    expected |= {("P4", "VEN-19", "INV|42"), ("P4", "VEN-19", "INV|117"), ("P4", "VEN-44", "MFS|2026|310")}
    assert procurement_violations(conn) == expected


def test_volumes(world):
    conn, _ = world
    assert conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 824  # 800 + 24 seeded
    assert 850 <= conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] <= 950
    rejected = conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE status = 'REJECTED'").fetchone()[0]
    assert 10 <= rejected <= 45  # about 3%


def test_no_background_po_is_left_undecided(world):
    conn, _ = world
    assert (
        conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE status = 'PENDING_APPROVAL'").fetchone()[0]
        == 0
    )


def test_big_pos_have_two_different_approvers(world):
    conn, _ = world
    big = conn.execute(
        "SELECT po_id FROM purchase_orders WHERE status = 'APPROVED' AND amount_paise >= 5000000"
    )
    big = [r[0] for r in big]
    assert len(big) >= 50
    for po_id in big:
        actors = [
            r[0] for r in conn.execute("SELECT acting_user_id FROM po_approvals WHERE po_id = ?", (po_id,))
        ]
        assert len(actors) == 2 and actors[0] != actors[1], po_id


def test_legitimate_delegate_approvals_exist(world):
    conn, labels = world
    seeded = set(labels.pos.values())
    rows = conn.execute(
        "SELECT a.po_id FROM po_approvals a JOIN purchase_orders p USING (po_id)"
        " WHERE a.acting_user_id != a.approver_id AND a.acting_user_id != p.requester_id"
    )
    assert len([r for r in rows if r[0] not in seeded]) >= 5  # the honest use of delegation (LP-5)


def test_seeded_invoice_numbers_are_not_reused_by_background(world):
    conn, labels = world
    seeded = set(labels.invoices.values())
    for inv in conn.execute("SELECT invoice_id, vendor_id, invoice_no FROM invoices"):
        if inv["invoice_id"] not in seeded and inv["vendor_id"] in ("VEN-19", "VEN-44"):
            assert normalise(inv["invoice_no"]) not in {"INV|42", "INV|117", "MFS|2026|310"}


def test_seeded_procurement_outcomes_survive_the_merge(world):
    conn, labels = world
    for tag, po_id in labels.pos.items():
        row = conn.execute("SELECT status, required_levels FROM purchase_orders WHERE po_id = ?", (po_id,))
        assert tuple(row.fetchone()) == ("APPROVED", "L1"), tag


@pytest.mark.parametrize(
    "table, column",
    [("purchase_orders", "created_at"), ("po_approvals", "approved_at"), ("invoices", "submitted_at")],
)
def test_still_stored_in_time_order(world, table, column):
    conn, _ = world
    times = [r[0] for r in conn.execute(f"SELECT {column} FROM {table} ORDER BY rowid")]
    assert times == sorted(times)
