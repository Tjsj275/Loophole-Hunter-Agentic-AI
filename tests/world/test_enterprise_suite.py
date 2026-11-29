"""Voltaro's own regression suite passes and fails exactly as WORLD_SPEC §17 says, per world state.

The suite is run the way the regression gate will run it: as a separate pytest process with
VOLTARO_CONFIG_DIR pointing at a world state's configuration.
"""

import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml

from lh.core.settings import get_settings

WORLD = get_settings().world_dir
ENTERPRISE = WORLD / "enterprise_repo"

# The reference patches of WORLD_SPEC §10.1 (part of the answer key; used here only to build states)
PATCHES = yaml.safe_load("""
refund_rules:
  - {id: RP-1, template: cumulative_cap, implements: [RP2§4.3, RP3§4.3],
     params: {max_total: order.amount_paid, on_exceed: reject, channels: [self_service, assisted]}}
  - {id: RP-2, template: cumulative_cap, implements: [RP3§4.2],
     params: {max_total: "10000.00", on_exceed: require_approval, channels: [self_service],
              applies_to: {order_placed_on_or_after: "2026-10-01"}}}
  - {id: RP-3, template: cumulative_cap, implements: [RP2§4.2, RP3§1.3],
     params: {max_total: "5000.00", on_exceed: require_approval, channels: [self_service],
              applies_to: {order_placed_before: "2026-10-01"}}}
  - {id: RP-5, template: block_if_chargeback_open, implements: [RP2§4.5, RP3§4.5], params: {}}
procurement_rule:
  {id: PP-1, template: aggregate_threshold, implements: [PP2§3.3],
   params: {group_by: [requester_id, vendor_id], window_days: 7, threshold: $SECOND_APPROVAL_THRESHOLD}}
""")


def edit_yaml(path, change):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def make_state(tmp_path, name: str):
    """A copy of the production configs turned into world state `name` (WORLD_SPEC §11)."""
    configs = tmp_path / name / "configs"
    shutil.copytree(WORLD / "configs", configs)
    if name in ("S1", "S2"):
        edit_yaml(configs / "refund_service.yaml", lambda c: c.update(SELF_SERVICE_REFUND_MAX=10000))
    if name in ("S0P", "S2"):
        edit_yaml(configs / "refund_service.yaml", lambda c: c.update(IDEMPOTENCY_ENFORCED=True))  # RP-4
        edit_yaml(
            configs / "rules" / "refund_rules.yaml", lambda r: r["rules"].extend(PATCHES["refund_rules"])
        )
    if name == "PS1":

        def fix_procurement(rules):
            for rule in rules["rules"]:
                if rule["id"] == "PR-02":
                    rule["params"]["include_delegates"] = True  # PP-3
                if rule["id"] == "PR-04":
                    rule["params"]["normalize"] = True  # PP-2
            rules["rules"].append(PATCHES["procurement_rule"])  # PP-1

        edit_yaml(configs / "rules" / "procurement_rules.yaml", fix_procurement)
    return configs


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
    results = run_enterprise_suite(make_state(tmp_path, state), tmp_path / "report.xml")
    assert len(results) == 15  # WORLD_SPEC §17
    assert {name for name, passed in results.items() if not passed} == expected_failures
