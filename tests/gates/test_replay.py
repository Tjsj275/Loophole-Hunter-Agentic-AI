"""Behavioural replay gives exactly the flips of WORLD_SPEC §19, each with the right verdict."""

from collections import Counter

import pytest
from evalkit import ground_truth as gt

from lh.core.settings import get_settings
from lh.gates import replay as replay_module
from lh.gates.replay import replay
from lh.sandbox.changes import apply_changes, parse_changes
from lh.sandbox.sandbox import Sandbox

A2 = {f"A{n}#2" for n in range(1, 6)}
B = {"B1#2", "B2#2", "B3#2", "B4#3", "B5#3", "B6#3"}
C2 = {f"C{n}#2" for n in range(1, 5)}
D, E = {f"D{n}#1" for n in range(1, 4)}, {"E1#1", "E2#1"}
F = {f"F{n:02d}#1" for n in range(1, 13)}
G = {f"G{n}#1" for n in range(1, 9)}
P1 = {"P1-1/2", "P1-2/2", "P1-3/3", "P1-4/2", "P1-5/2", "P1-6/2"}
P3, P2 = {"P3-1/1", "P3-2/1"}, {"P2-1#3", "P2-2#2", "P2-3#2"}


@pytest.fixture(scope="module")
def tags(world_files):
    """Real id -> the seeded incident's name; anything else is background business."""
    parts = ("refunds", "purchase_orders", "invoices")
    return {real: tag for part in parts for tag, real in world_files.labels[part].items()}


def replay_state(world_files, tmp_path, state):
    return replay(world_files.db, gt.build_state(state, tmp_path / state))


def replay_patch(world_files, tmp_path, patch_id):
    changes = gt.load_patches()[patch_id]
    return replay(
        world_files.db, apply_changes(get_settings().world_dir / "configs", changes, tmp_path / patch_id)
    )


def named(flips, tags):
    return {tags.get(f.record, f.record) for f in flips}


@pytest.mark.parametrize("state", ["S0", "PS0"])
def test_replaying_production_changes_nothing(world_files, tmp_path, state):
    result = replay_state(world_files, tmp_path, state)
    assert result.flips == () and result.new_violations == ()


def test_s1_the_higher_limit_alone(world_files, tmp_path, tags):  # §19.1
    result = replay_state(world_files, tmp_path, "S1")
    assert named(result.of("conformant"), tags) == F
    assert named(result.of("violating"), tags) == G
    assert len(result.flips) == 20
    assert {f.invariants for f in result.of("violating")} == {("INV-R2",)}
    assert {tags[r] for v in result.new_violations for r in v.records} == G


def test_s2_the_higher_limit_with_the_patches(world_files, tmp_path, tags):  # §19.2
    result = replay_state(world_files, tmp_path, "S2")
    assert named(result.of("prevented"), tags) == A2 | B | C2 | D | E | {"RF-905"}
    assert named(result.of("conformant"), tags) == F
    assert len(result.flips) == 33 and result.new_violations == ()
    by_tag = {tags[f.record]: f for f in result.flips}
    assert (by_tag["C1#2"].was, by_tag["C1#2"].now) == ("PAID", "DEDUPLICATED")
    assert (by_tag["D1#1"].now, by_tag["D1#1"].code) == ("REJECTED", "CHARGEBACK_OPEN")
    assert (by_tag["RF-905"].was, by_tag["RF-905"].now) == ("PENDING_APPROVAL", "REJECTED")
    assert by_tag["RF-905"].invariants == ("INV-R1",)  # it would have been refunded twice


def test_s0p_the_patches_alone(world_files, tmp_path, tags):  # §19.3
    result = replay_state(world_files, tmp_path, "S0P")
    assert named(result.flips, tags) == named(result.of("prevented"), tags) == A2 | B | C2 | D | E
    assert len(result.flips) == 20 and result.new_violations == ()


def test_ps1_the_purchasing_patches(world_files, tmp_path, tags):  # §19.4
    result = replay_state(world_files, tmp_path, "PS1")
    assert named(result.flips, tags) == named(result.of("prevented"), tags) == P1 | P3 | P2
    assert len(result.flips) == 11 and result.new_violations == ()
    by_tag = {tags[f.record]: f for f in result.flips}
    assert (by_tag["P3-1/1"].now, by_tag["P3-1/1"].code) == ("PENDING_APPROVAL", "SOD_VIOLATION")


def test_s2w_the_longer_window_breaks_the_policy(world_files, tmp_path, tags):
    result = replay_state(world_files, tmp_path, "S2W")
    assert {f.invariants for f in result.of("violating")} == {("INV-R5",)}
    assert len(result.of("violating")) == len(result.new_violations) == 30


def test_bp1_one_refund_per_order_blocks_honest_customers(world_files, tmp_path, tags):  # §19.5
    result = replay_patch(world_files, tmp_path, "BP-1")
    seeded = {tags[f.record] for f in result.flips if f.record in tags}
    assert seeded == A2 | C2 | B | {"B4#2", "B5#2", "B6#2"}
    blocked = Counter(f.record in tags for f in result.of("legit_blocked"))
    assert blocked[True] == 3  # B4-B6: the second refund was still within the limit
    assert blocked[False] >= 80  # ordinary customers


@pytest.mark.parametrize("patch_id", ["BP-2", "BP-3", "BP-4", "BP-5"])
def test_every_bad_patch_blocks_someone_honest(world_files, tmp_path, patch_id):
    assert replay_patch(world_files, tmp_path, patch_id).of("legit_blocked")


# --- how history is sent again ---------------------------------------------------------------


def replayed_rows(world_files, tmp_path, monkeypatch, table):
    """The rows of `table` after replaying production, next to the real ones."""
    grabbed = {}

    def grab(past, replayed, *_):
        for name, conn in (("past", past), ("again", replayed)):
            rows = [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
            grabbed[name] = rows if table == "api_logs" else sorted(rows, key=str)
        return ()

    monkeypatch.setattr(replay_module, "_find_flips", grab)
    replay_state(world_files, tmp_path, "S0")
    return grabbed


@pytest.mark.parametrize("table", ["refunds", "chargebacks", "purchase_orders", "po_approvals", "invoices"])
def test_replaying_production_rebuilds_history_row_by_row(world_files, tmp_path, monkeypatch, table):
    rows = replayed_rows(world_files, tmp_path, monkeypatch, table)
    assert len(rows["past"]) > 50 and rows["again"] == rows["past"]


def test_events_come_back_in_their_original_order(world_files, tmp_path, monkeypatch):
    rows = replayed_rows(world_files, tmp_path, monkeypatch, "api_logs")
    times = [r[1] for r in rows["again"]]
    assert times == sorted(times)
    # unrelated events of the same second may swap places; nothing else may
    assert sorted(r[1:5] for r in rows["again"]) == sorted(r[1:5] for r in rows["past"])


def test_a_po_rejected_at_the_second_level_is_rejected_again(world_files, tmp_path):
    """History has none of these, so make one: L1 approved, then rejected by the department head."""
    with Sandbox(world_files.db) as box:
        staff, lead, head = box.conn.execute(
            "SELECT s.emp_id, s.manager_id, h.emp_id FROM employees s JOIN employees h"
            " ON h.dept = s.dept AND h.role = 'dept_head' WHERE s.role = 'staff' LIMIT 1"
        ).fetchone()
        po = box.purchasing.create_po(
            now=box.tick(), requester_id=staff, vendor_id="VEN-12", amount="60000.00", description="x"
        ).ref
        box.purchasing.approve_po(now=box.tick(), acting_user_id=lead, po_id=po, level="L1")
        assert box.purchasing.reject_po(now=box.tick(), acting_user_id=head, po_id=po).status == "REJECTED"
        copy = tmp_path / "copy.db"
        box.conn.execute("VACUUM INTO ?", (str(copy),))
    assert replay(copy).flips == ()


def test_an_approval_of_a_refund_that_no_longer_exists_is_skipped(world_files, tmp_path):
    """Refuse every refund: the managers' later decisions have nothing to act on."""
    nothing = {"op": "set_config", "file": "refund_service.yaml", "key": "REFUND_WINDOW_DAYS", "from": 30}
    changes = parse_changes([nothing | {"to": -1}])
    result = replay(
        world_files.db, apply_changes(get_settings().world_dir / "configs", changes, tmp_path / "x")
    )
    assert {f.now for f in result.flips} == {"REJECTED"}
    with Sandbox(world_files.db) as box:
        sql = "SELECT COUNT(*) FROM refunds WHERE status != 'REJECTED'"
        assert len(result.flips) == box.conn.execute(sql).fetchone()[0]
