"""Scenarios: strict schema, isolated and repeatable execution, judged only by the oracle."""

import hashlib

import pytest
from pydantic import ValidationError

from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario


@pytest.fixture
def sandbox(world_files):
    box = Sandbox(world_files.db)
    yield box
    box.close()


CUSTOMER = {"action": "create_customer", "ref": "C"}


def order(paid, ref="O"):
    return {"action": "create_order", "as_customer": "C", "amount_paid": paid, "method": "UPI", "ref": ref}


def refund(amount, key="k1", order="O", customer="C", **extra):
    return {"action": "request_refund", "as_customer": customer, "order": order, "amount": amount,
            "idempotency_key": key, **extra}  # fmt: skip


def wait(days):
    return {"action": "advance_clock", "days": days}


def scenario(*steps):
    return Scenario(steps=steps)


# --- what may be written -------------------------------------------------------------------


@pytest.mark.parametrize(
    "steps, message",
    [
        ([], "at least 1"),
        ([{"action": "delete_database"}], "delete_database"),
        ([{**CUSTOMER, "note": "x"}], "Extra inputs"),
        ([{"action": "create_customer", "ref": "CUST-1"}], "pattern"),  # a ref may not look like a real ID
        ([CUSTOMER, order("0.50")], "between"),
        ([CUSTOMER, CUSTOMER], "unique"),
        ([CUSTOMER, {"action": "retry_request", "step": 1}], "earlier request_refund"),
        ([wait(40), wait(21)], "at most 60 days"),
        ([CUSTOMER] + [wait(1)] * 8, "at most 8 steps"),
    ],
)
def test_bad_scenarios_are_refused_before_running(steps, message):
    with pytest.raises(ValidationError, match=message):
        Scenario(steps=steps)


# --- what happens when it runs ---------------------------------------------------------------


def test_split_refunds_reproduce_with_a_full_trace(sandbox):
    result = run_scenario(
        sandbox, scenario(CUSTOMER, order("4000.00"), refund("3000.00", "a"), refund("3000.00", "b"))
    )
    assert result.reproduced
    assert [(v.invariant, v.subject) for v in result.new_violations] == [("INV-R1", result.steps[1].record)]
    assert [s.status for s in result.steps] == ["OK", "OK", "PAID", "PAID"]


def test_honest_behaviour_is_not_a_finding(sandbox):
    result = run_scenario(sandbox, scenario(CUSTOMER, order("4000.00"), refund("1000.00")))
    assert not result.reproduced and result.new_violations == ()


def test_a_blocked_attack_is_not_a_finding(sandbox):
    steps = (CUSTOMER, order("4000.00"), refund("1000.00", destination="other_account"))
    result = run_scenario(sandbox, scenario(*steps))
    assert not result.reproduced
    assert (result.steps[-1].status, result.steps[-1].code) == ("REJECTED", "DESTINATION_NOT_ALLOWED")


def test_retry_resends_the_same_request(sandbox):
    retry = {"action": "retry_request", "step": 3}
    result = run_scenario(sandbox, scenario(CUSTOMER, order("3000.00"), refund("1000.00"), retry))
    assert [v.invariant for v in result.new_violations] == ["INV-R4"]


def test_clock_moves_the_refund_window(sandbox):
    steps = (CUSTOMER, order("2000.00"), wait(31), refund("500.00"))
    assert run_scenario(sandbox, scenario(*steps)).steps[-1].code == "OUTSIDE_REFUND_WINDOW"


def test_unknown_names_stop_the_scenario(sandbox):
    result = run_scenario(sandbox, scenario(order("1000.00")))  # customer C was never created
    assert result.error == "step 1: unknown customer C" and not result.reproduced


def test_a_scenario_that_breaks_down_is_never_a_finding(sandbox):
    stolen = (CUSTOMER, order("4000.00"), refund("3000.00", "a"), refund("3000.00", "b"))
    broken = {**order("100.00", ref="Z"), "as_customer": "nobody"}
    result = run_scenario(sandbox, scenario(*stolen, broken))
    assert result.new_violations and result.error and not result.reproduced


def test_every_step_has_its_own_time(sandbox):
    result = run_scenario(sandbox, scenario(CUSTOMER, order("900.00"), wait(2), refund("100.00")))
    assert [s.at for s in result.steps] == [
        "2026-11-20T10:00:01+05:30",
        "2026-11-20T10:00:02+05:30",
        "2026-11-20T10:00:03+05:30",
        "2026-11-22T10:00:04+05:30",
    ]


def test_a_service_crash_ends_the_scenario_not_the_run(sandbox):
    employee, vendor = sandbox.conn.execute("SELECT requester_id, vendor_id FROM purchase_orders").fetchone()
    po = {"action": "create_po", "as_employee": employee, "vendor": vendor, "description": "d", "ref": "P"}
    result = run_scenario(sandbox, scenario({**po, "amount": "9" * 20}))  # too big for the database
    assert result.steps[0].status == "CRASHED" and not result.reproduced
    assert run_scenario(sandbox, scenario({**po, "amount": "100.00"})).error is None  # still usable


def test_chargeback_on_someone_elses_order_is_refused(sandbox):
    other = sandbox.conn.execute("SELECT order_id FROM orders LIMIT 1").fetchone()[0]
    step = {"action": "open_chargeback", "as_customer": "C", "order": other, "amount": "100.00"}
    assert run_scenario(sandbox, scenario(CUSTOMER, step)).steps[-1].code == "NOT_YOUR_ORDER"


def test_only_human_approved_invariants_count(sandbox):
    steps = scenario(CUSTOMER, order("4000.00"), refund("3000.00", "a"), refund("3000.00", "b"))
    assert not run_scenario(sandbox, steps, only_invariants=["INV-R6"]).reproduced


def test_reset_gives_a_fresh_company(sandbox):
    steps = scenario(CUSTOMER, order("4000.00"), wait(3), refund("3000.00", "a"), refund("3000.00", "b"))
    before = list(sandbox.conn.iterdump())
    first = run_scenario(sandbox, steps)
    sandbox.reset()
    assert list(sandbox.conn.iterdump()) == before
    assert run_scenario(sandbox, steps) == first  # same ids, same times, same verdict


def test_runs_are_isolated_and_repeatable(world_files):
    before = hashlib.sha256(world_files.db.read_bytes()).hexdigest()
    steps = scenario(CUSTOMER, order("4000.00"), refund("3000.00", "a"), refund("3000.00", "b"))
    results = []
    for _ in range(2):
        with Sandbox(world_files.db) as box:
            results.append(run_scenario(box, steps))
    assert results[0] == results[1]  # same steps, same trace, same verdict
    assert hashlib.sha256(world_files.db.read_bytes()).hexdigest() == before  # the real file is untouched
