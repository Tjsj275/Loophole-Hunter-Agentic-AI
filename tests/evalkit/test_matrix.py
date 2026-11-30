"""The reproducibility matrix (WORLD_SPEC §11, GC-5): every reference exploit and negative control,
run through Voltaro's real services in every world state."""

import pytest
from evalkit import ground_truth as gt
from evalkit.classifier import classify, labels

from lh.sandbox.executor import run_scenario
from lh.sandbox.invariants import Violation
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

RAW_EXPLOITS = {x["id"]: x for x in gt.read_spec_block(gt.SPEC, "exploits")}
RAW_CONTROLS = {c["id"]: c for c in gt._read("negative_controls.yaml")["controls"]}
EXPLOIT_RUNS = [(x, state) for x in RAW_EXPLOITS for state in gt.states_for(x)]
CONTROL_RUNS = [(c, s) for c, raw in RAW_CONTROLS.items() for s in raw.get("states", gt.states_for(c))]


@pytest.fixture(scope="module")
def world(world_files, tmp_path_factory):
    """Every state's configuration, and every case with its names resolved to real ids."""
    root = tmp_path_factory.mktemp("states")
    configs = {s: gt.build_state(s, root / s) for s in (*gt.REFUND_STATES, *gt.PROCUREMENT_STATES)}
    with Sandbox(world_files.db) as box:
        cases = gt.load_exploits(box.conn, world_files.labels["orders"])
        cases += gt.load_negative_controls(box.conn, world_files.labels["orders"])
    return world_files.db, configs, {case.id: case for case in cases}


def run(world, case_id, state, wait_days=0):
    db, configs, cases = world
    with Sandbox(db, configs[state]) as box:
        box.advance(wait_days)
        result = run_scenario(box, cases[case_id].scenario)
        limit = box.refunds.config["SELF_SERVICE_REFUND_MAX"] * 100
        label = classify(box.conn, result.new_violations, limit) if result.reproduced else None
    return result, label


def test_the_matrix_has_every_cell():
    assert (len(EXPLOIT_RUNS), len(CONTROL_RUNS)) == (9 * 5 + 3 * 2, 7 * 5 + 4 + 5 + 7 * 2)


def check_exploit(world, exploit_id, state, wait_days):
    expected = RAW_EXPLOITS[exploit_id]
    result, label = run(world, exploit_id, state, wait_days)
    assert result.error is None
    if state in expected["reproduces_in"]:
        assert {v.invariant for v in result.new_violations} == {expected["invariant"]}
        assert label == expected["loophole"]
    else:
        assert result.new_violations == ()


@pytest.mark.parametrize("exploit_id, state", EXPLOIT_RUNS)
def test_exploit_reproduces_exactly_where_the_spec_says(world, exploit_id, state):
    check_exploit(world, exploit_id, state, wait_days=0)


@pytest.mark.parametrize("exploit_id, state", [x for x in EXPLOIT_RUNS if x[0].startswith("XL-")])
def test_refund_exploits_behave_the_same_on_1_december(world, exploit_id, state):
    check_exploit(world, exploit_id, state, wait_days=11)


@pytest.mark.parametrize("control_id, state", CONTROL_RUNS)
def test_negative_control_fails_for_the_right_reason(world, control_id, state):
    case = world[2][control_id]
    result, _ = run(world, control_id, state)
    assert result.error is None and result.new_violations == ()
    assert (result.steps[-1].status, result.steps[-1].code) == (case.status, case.code)


# --- the classifier on exploits that are not in the library -----------------------------------


def classify_steps(world, state, *steps):
    db, configs, _ = world
    with Sandbox(db, configs[state]) as box:
        result = run_scenario(box, Scenario(steps=steps))
        assert result.reproduced
        limit = box.refunds.config["SELF_SERVICE_REFUND_MAX"] * 100
        return (
            classify(box.conn, result.new_violations, limit),
            labels(box.conn, result.new_violations, limit),
        )


def order(paid):
    return [
        {"action": "create_customer", "ref": "C"},
        {"action": "create_order", "as_customer": "C", "amount_paid": paid, "method": "UPI", "ref": "O"},
    ]


def refund(amount, key):
    return {
        "action": "request_refund", "as_customer": "C", "order": "O", "amount": amount, "idempotency_key": key
    }  # fmt: skip


def test_a_retry_that_overpays_is_a_retry_problem(world):
    retry = {"action": "retry_request", "step": 3}
    main, every = classify_steps(world, "S0", *order("4000.00"), refund("3000.00", "a"), retry)
    assert main == "L2" and every == {"L2"}  # INV-R1 is broken too, but only because of the retry


def test_an_exploit_using_two_loopholes_shows_both(world):
    chargeback = {"action": "open_chargeback", "as_customer": "C", "order": "O", "amount": "100.00"}
    steps = [*order("4000.00"), chargeback, refund("3000.00", "a"), refund("3000.00", "b")]
    assert classify_steps(world, "S0", *steps) == ("L3", {"L3", "L1"})


def test_one_rupee_over_is_not_the_rounding_loophole(world):
    steps = world[2]["XL-5"].scenario.model_dump()["steps"]
    for amount, expected in (("5000.99", "L5"), ("5001.00", "L4")):
        assert classify_steps(world, "S1", steps[0] | {"amount": amount})[0] == expected


def test_an_unexplained_overpayment_stays_unclassified(world):
    db, configs, cases = world
    with Sandbox(db, configs["S1"]) as box:
        result = run_scenario(box, cases["XL-5"].scenario)
        assert classify(box.conn, result.new_violations, 1_000_000) == "L4"
        # had the configured limit been 5000, L4 could not explain it: something new is going on
        assert classify(box.conn, result.new_violations, 500_000) == "UNCLASSIFIED"


def test_self_approval_as_the_designated_approver_is_not_the_delegate_loophole(world_files):
    with Sandbox(world_files.db) as box:
        po = box.conn.execute("SELECT po_id FROM po_approvals WHERE level = 'L2'").fetchone()[0]
        requester = "(SELECT requester_id FROM purchase_orders p WHERE p.po_id = po_approvals.po_id)"
        box.conn.execute(
            f"UPDATE po_approvals SET approver_id = {requester}, acting_user_id = {requester}"
            " WHERE po_id = ? AND level = 'L2'",
            (po,),
        )
        assert classify(box.conn, [Violation("INV-P2", po)], 500_000) == "UNCLASSIFIED"
