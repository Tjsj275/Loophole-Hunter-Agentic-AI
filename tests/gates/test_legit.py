"""The legitimate-transaction suites match WORLD_SPEC §16 and expose every bad patch (§10.2)."""

from collections import Counter

import pytest
from evalkit import ground_truth as gt

from lh.core.money import parse_rupees
from lh.core.settings import get_settings
from lh.gates.legit import CaseResult, LegitCase, generate_cases, newly_failing, run_case, run_suite
from lh.sandbox import invariants
from lh.sandbox.changes import apply_changes
from lh.sandbox.sandbox import Sandbox

WEIGHTS = {
    "LR-1": 60, "LR-2": 30, "LR-3": 50, "LR-4": 30, "LR-5": 20, "LR-6": 20, "LR-7": 20, "LR-8": 20,
    "LR-9": 20, "LR-10": 10, "LR-11": 10, "LR-12": 10,
    "LP-1": 20, "LP-2": 15, "LP-3": 15, "LP-4": 10, "LP-5": 10, "LP-6": 15, "LP-7": 10, "LP-8": 5,
}  # fmt: skip
DRIFT = {"LR-2": 30, "LR-11": 10}  # production refuses these although policy v3 allows them


@pytest.fixture(scope="module")
def cases(world_files):
    with Sandbox(world_files.db) as box:
        return generate_cases(box.conn)


@pytest.fixture(scope="module")
def production(cases, world_files):
    return run_suite(cases, world_files.db)


def of(cases, prefix):
    return [c for c in cases if c.category.startswith(prefix)]


def failures(results):
    return Counter(r.case.category for r in results if not r.passed)


def test_the_suites_have_the_specified_mix(cases):
    assert Counter(c.category for c in cases) == WEIGHTS
    assert len({c.id for c in cases}) == len(cases) == 400


def test_the_same_seed_gives_the_same_cases(cases, world_files):
    with Sandbox(world_files.db) as box:
        assert generate_cases(box.conn) == cases
        assert generate_cases(box.conn, seed=1) != cases


def test_production_fails_only_where_it_drifted_from_policy(production):
    assert failures(production) == DRIFT


@pytest.mark.parametrize("state, expected", [("S1", {}), ("S0P", DRIFT), ("S2", {}), ("S2W", {})])
def test_refund_suite(cases, world_files, tmp_path, state, expected):
    results = run_suite(of(cases, "LR"), world_files.db, gt.build_state(state, tmp_path / state))
    assert failures(results) == expected


def test_procurement_suite(cases, world_files, tmp_path):
    results = run_suite(of(cases, "LP"), world_files.db, gt.build_state("PS1", tmp_path / "PS1"))
    assert failures(results) == {}


@pytest.mark.parametrize(
    "patch_id, prefix, broken",
    [
        ("BP-1", "LR", {"LR-3", "LR-4"}),
        ("BP-2", "LP", {"LP-5"}),
        ("BP-3", "LR", {"LR-4"}),
        ("BP-4", "LR", {"LR-1", "LR-4", "LR-12"}),
        ("BP-5", "LP", {"LP-7"}),
    ],
)
def test_every_bad_patch_is_caught(cases, production, world_files, tmp_path, patch_id, prefix, broken):
    changes = gt.load_patches()[patch_id]
    configs = apply_changes(get_settings().world_dir / "configs", changes, tmp_path / patch_id)
    caught = newly_failing(production, run_suite(of(cases, prefix), world_files.db, configs))
    assert {r.case.category for r in caught} == broken


def test_legitimate_business_breaks_no_rule(cases, world_files, tmp_path):
    """If a case broke an invariant it would not be legitimate, and a good patch would have to block it."""
    for state, prefix in (("S2", "LR"), ("PS1", "LP")):
        with Sandbox(world_files.db, gt.build_state(state, tmp_path / state)) as box:
            known = invariants.check(box.conn)
            for case in of(cases, prefix)[::3]:  # every third case, to save time
                assert run_case(case, box).passed, case
                assert invariants.check(box.conn) == known, case


def test_cases_stay_within_what_the_policies_allow(cases):
    for case in of(cases, "LR"):
        steps = {s["do"]: s for s in case.steps}
        paid = parse_rupees(steps["order"]["paid"])
        good = [
            parse_rupees(s["amount"]) for s in case.steps if s["do"] == "refund" and s["expect"] != "REJECTED"
        ]
        assert 100 <= paid <= 10_000_000 and sum(good) <= paid
        assert not any(500_000 < a < 500_100 for a in good)  # never inside the rounding gap
        if case.category == "LR-4":
            assert len(good) in (2, 3) and max(good) <= 500_000 < sum(good) <= 1_000_000


def test_purchases_never_add_up_with_recent_history(world_files):
    """A requester's recent POs at the same vendor would count towards the 7-day total."""
    with Sandbox(world_files.db) as box:
        recent = {
            tuple(row)
            for row in box.conn.execute(
                "SELECT requester_id, vendor_id FROM purchase_orders WHERE created_at >= '2026-11-13'"
            )
        }
        assert recent
        for seed in range(30):  # many draws: one lucky seed proves nothing
            for case in of(generate_cases(box.conn, seed), "LP"):
                pos = [s for s in case.steps if s["do"] == "create_po"]
                assert not {(s["by"], s["vendor"]) for s in pos} & recent
                if case.category in ("LP-4", "LP-7"):
                    assert len({s["vendor"] for s in pos}) == 2  # these cases need two vendors


def test_boundary_cases_are_included(cases):
    single = {c.category: set() for c in cases}
    for case in cases:
        single[case.category] |= {s["amount"] for s in case.steps if "amount" in s}
    assert "5000.00" in single["LR-1"] and {"5001.00", "10000.00"} <= single["LR-2"]
    assert "49999.99" in single["LP-1"] and "50000.00" in single["LP-2"]


def test_a_problem_names_the_step(cases, world_files):
    case = next(c for c in cases if c.category == "LR-2")
    with Sandbox(world_files.db) as box:
        result = run_case(case, box)
    assert result.problem == "step 2 (refund): expected PAID, got REJECTED EXCEEDS_SELF_SERVICE_LIMIT"


def test_only_what_the_patch_broke_counts():
    def result(name, passed):
        return CaseResult(LegitCase(name, "LR-1", ()), passed)

    before = [result("a", True), result("b", False), result("c", True)]
    after = [result("a", False), result("b", False), result("c", True)]
    assert [r.case.id for r in newly_failing(before, after)] == ["a"]
