"""The gates accept the reference patches and reject every bad one, each for the right reason."""

import pytest
from evalkit import ground_truth as gt
from evalkit.classifier import labels

from lh.attack.random_attacker import RandomAttacker
from lh.gates.regression import is_stale
from lh.gates.runner import GateInputs, run_gates
from lh.sandbox import invariants
from lh.sandbox.changes import fingerprint, parse_changes
from lh.sandbox.executor import run_scenario
from lh.sandbox.sandbox import Sandbox
from lh.sandbox.scenario import Scenario

PATCHES = gt.load_patches()
REFERENCE = [c for p in ("RP-1", "RP-2", "RP-3", "RP-4", "RP-5") for c in PATCHES[p]]
PURCHASING = [c for p in ("PP-1", "PP-2", "PP-3") for c in PATCHES[p]]
STALE = "tests/test_refund_limits.py::test_rejects_amount_above_limit"


@pytest.fixture(scope="module")
def exploits(world_files):
    with Sandbox(world_files.db) as box:
        return {x.id: x for x in gt.load_exploits(box.conn, world_files.labels["orders"])}


def gates(world_files, exploits, patch, state, proposed=(), fuzz=60):
    """Check a patch against every exploit that reproduces in `state`."""
    chosen = tuple(x.scenario for x in exploits.values() if state in x.reproduces_in)
    inputs = GateInputs(tuple(patch), chosen, tuple(proposed), fuzz_scenarios=fuzz)
    return run_gates(inputs, world_files.db)


def failed(report):
    return {r.gate for r in report.results if not r.passed}


def test_flagship_change_with_reference_patches_passes(world_files, exploits):  # SC-01
    report = gates(world_files, exploits, REFERENCE, "S1", PATCHES["CHG-LIMIT"], fuzz=200)
    assert report.passed, [r for r in report.results if not r.passed]
    assert report["exploits"].summary == "all 8 known exploits are blocked"
    assert report.stale_tests == (STALE,)
    assert len(report.replay.flips) == 33
    assert report.fingerprint == fingerprint([*PATCHES["CHG-LIMIT"], *REFERENCE])


def test_the_change_without_patches_fails(world_files, exploits):
    report = gates(world_files, exploits, (), "S1", PATCHES["CHG-LIMIT"])
    assert failed(report) == {"exploits", "fuzz", "replay"}
    example = report["replay"].details[0]  # facts a reader can reason from, not just a refund id
    assert " refund, order placed 2026-" in example and "(violating, breaks INV-R" in example


def test_reference_patches_pass_on_todays_production(world_files, exploits):  # SC-02
    report = gates(world_files, exploits, REFERENCE, "S0")
    assert report.passed and report.stale_tests == ()


def test_purchasing_patches_pass(world_files, exploits):  # SC-08
    report = gates(world_files, exploits, PURCHASING, "PS0", fuzz=200)
    assert report.passed, [r for r in report.results if not r.passed]


@pytest.mark.parametrize(
    "patch_id, state, must_fail",
    [
        ("BP-1", "S0", {"exploits", "regression", "legitimate", "replay"}),
        ("BP-2", "PS0", {"exploits", "regression", "legitimate", "replay"}),
        ("BP-3", "S0", {"exploits", "legitimate", "replay"}),
        ("BP-4", "S0", {"exploits", "legitimate", "replay"}),
        ("BP-5", "PS0", {"exploits", "legitimate", "replay"}),
    ],
)
def test_every_bad_patch_is_rejected(world_files, exploits, patch_id, state, must_fail):
    report = gates(world_files, exploits, PATCHES[patch_id], state, fuzz=0)
    assert failed(report) == must_fail and not report.passed


def test_bp1_still_leaves_two_exploits_open(world_files, exploits):  # SC-04
    report = gates(world_files, exploits, PATCHES["BP-1"], "S0", fuzz=0)
    assert {d.split(":")[0] for d in report["exploits"].details} == {"XL-4", "XL-6a"}


def test_exempting_small_orders_reopens_the_loophole(world_files, exploits):  # SC-11a
    capped, *rest = (c.model_dump(by_alias=True) for c in REFERENCE)
    capped["rule"]["params"]["applies_to"] = {"order_amount_paid_at_least": "500.00"}
    refund = {"action": "request_refund", "as_customer": "C", "order": "O", "amount": "300.00"}
    steps = [
        {"action": "create_customer", "ref": "C"},
        {"action": "create_order", "as_customer": "C", "amount_paid": "400.00", "method": "UPI", "ref": "O"},
        refund | {"idempotency_key": "a"},
        refund | {"idempotency_key": "b"},
    ]
    small = Scenario(title="small order", target_invariant="INV-R1", steps=steps)
    inputs = GateInputs(parse_changes([capped, *rest]), (small,), PATCHES["CHG-LIMIT"])
    assert failed(run_gates(inputs, world_files.db)) == {"exploits", "fuzz"}  # fuzzing finds it unaided


def test_a_patch_that_does_not_fit_stops_at_the_first_gate(world_files, exploits):
    report = gates(world_files, exploits, PATCHES["RP-1"] * 2, "S0")
    assert [r.gate for r in report.results] == ["applies"] and not report.passed
    rule = {"id": "X-1", "template": "max_count", "params": {"nonsense": 1}, "implements": ["RP3§4.3"]}
    nonsense = [{"op": "add_rule", "file": "rules/refund_rules.yaml", "rule": rule}]
    assert failed(gates(world_files, exploits, parse_changes(nonsense), "S0")) == {"applies"}


def test_only_approved_invariants_are_defended(world_files, exploits):
    inputs = GateInputs(
        (), (exploits["XL-1"].scenario,), PATCHES["CHG-LIMIT"], ("INV-R6",), fuzz_scenarios=20
    )
    report = run_gates(inputs, world_files.db)
    assert report["exploits"].passed and report["fuzz"].passed


def test_fuzzing_only_tests_what_the_patch_is_meant_to_protect(world_files, exploits):
    """RP-1 alone protects INV-R1; that duplicates (INV-R4) are still possible is not its problem."""
    inputs = GateInputs(PATCHES["RP-1"], (exploits["XL-1"].scenario,))
    report = run_gates(inputs, world_files.db)
    assert report.passed and report["fuzz"].summary == "200 random attacks, none broke INV-R1"


# --- the stale-test rule ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "test, change, stale",
    [
        (STALE, "CHG-LIMIT", True),
        ("tests/test_refund_limits.py::test_accepts_amount_at_limit", "CHG-LIMIT", False),  # reads the config
        ("tests/test_refund_limits.py::test_rejects_amount_above_paid", "CHG-LIMIT", False),
        (STALE, "CHG-WINDOW", False),  # a different key
        (STALE, "RP-1", False),  # not a config change
    ],
)
def test_stale_rule(test, change, stale):
    assert is_stale(test, PATCHES[change]) == stale


# --- the random attacker and the fingerprint ----------------------------------------------------


@pytest.mark.parametrize(
    "domain, state, expected",
    [("refund", "S1", {"L1", "L2", "L3", "L4", "L5"}), ("procurement", "PS0", {"P1", "P2", "P3"})],
)
def test_random_attacker_finds_real_loopholes_in_unpatched_worlds(
    world_files, tmp_path, domain, state, expected
):
    with Sandbox(world_files.db, gt.build_state(state, tmp_path / state)) as box:
        attacker, again = (RandomAttacker(box.conn, domain, seed=1) for _ in range(2))
        known, found = invariants.check(box.conn), set()
        for _ in range(300):
            scenario = attacker.next()
            assert scenario == again.next()  # the same seed gives the same attacks
            box.reset()
            result = run_scenario(box, scenario, known=known)
            assert result.error is None
            found |= labels(
                box.conn, result.new_violations, box.refunds.config["SELF_SERVICE_REFUND_MAX"] * 100
            )
    assert found <= expected and len(found) >= len(expected) - 1


def test_a_matching_number_is_not_enough_to_be_stale():
    other = {
        "op": "set_config",
        "file": "refund_service.yaml",
        "key": "GATEWAY_TIMEOUT_MS",
        "from": 5000,
        "to": 9,
    }
    assert not is_stale(STALE, parse_changes([other]))


def test_fingerprint_depends_on_every_detail():
    one = fingerprint(REFERENCE)
    assert fingerprint(REFERENCE) == one
    assert fingerprint(REFERENCE[::-1]) != one
    changed = [c.model_dump(by_alias=True) for c in REFERENCE]
    changed[1]["rule"]["params"]["max_total"] = "10000.01"
    assert fingerprint(parse_changes(changed)) != one


def test_a_rule_whose_amount_is_not_an_amount_cannot_be_applied(world_files, exploits):
    """Seen live (gpt-oss-20b, SC-04): a field name where an amount belongs crashed the replay gate."""
    rule = {"id": "R-X", "template": "cumulative_cap", "implements": ["RP3§4.3"],
            "params": {"max_total": "order_amount_paid_at_least", "on_exceed": "reject",
                       "channels": ["self_service"]}}  # fmt: skip
    report = gates(world_files, exploits, parse_changes([{"op": "add_rule", "file": "rules/refund_rules.yaml",
                                                           "rule": rule}]), "S0")  # fmt: skip
    assert [r.gate for r in report.results] == ["applies"] and not report.passed
    assert "max_total is 'order_amount_paid_at_least', not an amount" in report.results[0].details[0]


def test_a_patch_that_crashes_the_company_fails_that_gate_not_the_run(world_files, exploits, monkeypatch):
    def crash(*args):
        raise ZeroDivisionError("boom")

    monkeypatch.setattr("lh.gates.runner._fuzz", crash)
    report = gates(world_files, exploits, PATCHES["RP-1"], "S0")
    fuzz = report["fuzz"]
    assert (
        not fuzz.passed
        and fuzz.summary == "the patched system crashed"
        and "ZeroDivisionError" in fuzz.details[0]
    )
    assert len(report.results) == 6 and not report.passed


def test_a_broken_installation_is_never_blamed_on_the_patch(world_files, exploits, monkeypatch):
    """Seen in the first Docker image (pytest missing): every patch "failed" the regression gate."""
    from lh.gates.runner import SuiteUnavailable

    def cannot_run(*args, **kwargs):
        raise RuntimeError("Voltaro's tests could not run: No module named pytest")

    monkeypatch.setattr("lh.gates.runner.run_enterprise_suite", cannot_run)
    with pytest.raises(SuiteUnavailable, match="No module named pytest"):
        gates(world_files, exploits, PATCHES["RP-1"], "S0")
