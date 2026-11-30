"""Voltaro's own regression suite passes and fails exactly as WORLD_SPEC §17 says, per world state.

The suite is run the way the regression gate will run it: as a separate pytest process with
VOLTARO_CONFIG_DIR pointing at a world state's configuration.
"""

import os
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
from evalkit.ground_truth import build_state

from lh.core.settings import get_settings

ENTERPRISE = get_settings().world_dir / "enterprise_repo"


def run_enterprise_suite(configs, report) -> dict[str, bool]:
    """Run Voltaro's tests against `configs`; return {test name: passed}."""
    command = [
        sys.executable, "-m", "pytest", "-c", str(ENTERPRISE / "pytest.ini"), "--rootdir", str(ENTERPRISE),
        f"--junitxml={report}", str(ENTERPRISE / "tests"),
    ]  # fmt: skip
    subprocess.run(command, env={**os.environ, "VOLTARO_CONFIG_DIR": str(configs)}, capture_output=True)
    cases = ET.parse(report).getroot().iter("testcase")
    return {case.get("name"): case.find("failure") is None and case.find("error") is None for case in cases}


STALE = "test_rejects_amount_above_limit"  # hard-codes 5001, so it breaks once the limit is raised


@pytest.mark.parametrize(
    "state, expected_failures",
    [("S0", set()), ("S1", {STALE}), ("S0P", set()), ("S2", {STALE}), ("PS1", set())],
)
def test_enterprise_suite_matches_spec(tmp_path, state, expected_failures):
    results = run_enterprise_suite(build_state(state, tmp_path / state), tmp_path / "report.xml")
    assert len(results) == 15  # WORLD_SPEC §17
    assert {name for name, passed in results.items() if not passed} == expected_failures
