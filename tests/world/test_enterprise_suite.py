"""Voltaro's own regression suite passes and fails exactly as WORLD_SPEC §17 says, per world state."""

import pytest
from evalkit.ground_truth import build_state

from lh.gates.regression import run_enterprise_suite

STALE = "tests/test_refund_limits.py::test_rejects_amount_above_limit"  # hard-codes 5001


@pytest.mark.parametrize(
    "state, expected_failures",
    [("S0", set()), ("S1", {STALE}), ("S0P", set()), ("S2", {STALE}), ("PS1", set())],
)
def test_enterprise_suite_matches_spec(tmp_path, state, expected_failures):
    results = run_enterprise_suite(build_state(state, tmp_path / state))
    assert len(results) == 15  # WORLD_SPEC §17
    assert {name for name, passed in results.items() if not passed} == expected_failures
