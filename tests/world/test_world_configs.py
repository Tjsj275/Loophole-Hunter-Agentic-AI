"""The production (S0) config files parse and match WORLD_SPEC §5 exactly."""

import pytest
import yaml

from lh.core.settings import get_settings

CONFIGS = get_settings().world_dir / "configs"

RULE_FILES = {
    "refund_service.yaml": ["R-01", "R-02"],
    "procurement_service.yaml": ["PR-01", "PR-02", "PR-03", "PR-04", "PR-05"],
}


def load(relative_path: str) -> dict:
    return yaml.safe_load((CONFIGS / relative_path).read_text(encoding="utf-8"))


def test_refund_service_s0_values():
    cfg = load("refund_service.yaml")
    assert cfg["config_version"] == "2.4.0"
    assert cfg["SELF_SERVICE_REFUND_MAX"] == 5000  # the seeded drift: RP3 says 10,000
    assert cfg["REFUND_WINDOW_DAYS"] == 30
    assert cfg["ORIGINAL_METHOD_ONLY"] is True
    assert cfg["IDEMPOTENCY_ENFORCED"] is False  # loophole L2
    assert cfg["GATEWAY_TIMEOUT_MS"] == 3000


def test_procurement_service_s0_values():
    cfg = load("procurement_service.yaml")
    assert cfg["config_version"] == "1.7.2"
    assert cfg["SECOND_APPROVAL_THRESHOLD"] == 50000
    assert cfg["DELEGATION_ENABLED"] is True


@pytest.mark.parametrize("service_file, expected_ids", RULE_FILES.items())
def test_rule_files_are_well_formed(service_file, expected_ids):
    service = load(service_file)
    rules_path = CONFIGS / service["RULES_FILE"]
    assert rules_path.exists(), f"RULES_FILE points to a missing file: {rules_path}"
    rules = load(service["RULES_FILE"])["rules"]
    assert [r["id"] for r in rules] == expected_ids
    for rule in rules:
        assert set(rule) == {"id", "template", "params", "implements"}
        assert rule["implements"], f"{rule['id']} must cite the policy clause it implements"


@pytest.mark.parametrize("service_file", RULE_FILES)
def test_every_config_reference_resolves(service_file):
    service = load(service_file)
    for rule in load(service["RULES_FILE"])["rules"]:
        for value in rule["params"].values():
            if isinstance(value, str) and value.startswith("$"):
                assert value[1:] in service, f"{rule['id']} refers to unknown key {value}"


def test_seeded_defect_params_are_present():
    procurement = {r["id"]: r for r in load("rules/procurement_rules.yaml")["rules"]}
    assert procurement["PR-02"]["params"]["include_delegates"] is False  # loophole P3
    assert procurement["PR-04"]["params"]["normalize"] is False  # loophole P2


def test_alerts():
    alerts = {a["id"]: a for a in load("monitoring/alerts.yaml")["alerts"]}
    assert set(alerts) == {"refund_near_limit", "refund_gateway_latency"}
    assert alerts["refund_near_limit"]["threshold_inr"] == 4500
    assert "SELF_SERVICE_REFUND_MAX" in alerts["refund_near_limit"]["note"]  # the hidden dependency
