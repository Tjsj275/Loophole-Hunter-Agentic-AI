"""manifest.yaml and glossary.yaml: well-formed, and every reference points at something real."""

import re

import yaml

from lh.core.settings import get_settings

WORLD = get_settings().world_dir
CONFIGS = WORLD / "configs"
EMPLOYEE_IDS = {f"EMP-{n}" for n in range(1, 41)}  # WORLD_SPEC §2.1
CLAUSE_ID = re.compile(r"^[A-Z][A-Z0-9-]*§\d+(\.\d+)?$")  # e.g. RP3§4.2, API-R§2.1


def load(name: str) -> dict:
    return yaml.safe_load((WORLD / name).read_text(encoding="utf-8"))


def config_key_exists(ref: str) -> bool:
    """'refund_service.yaml#SELF_SERVICE_REFUND_MAX' -> does that key exist in that file?"""
    file_name, _, key = ref.partition("#")
    return key in yaml.safe_load((CONFIGS / file_name).read_text(encoding="utf-8"))


def test_manifest_lists_the_three_services():
    services = {s["id"]: s for s in load("manifest.yaml")["services"]}
    assert set(services) == {"refund-service", "procurement-service", "rule-engine"}
    assert services["refund-service"]["engineering_owner"] == "EMP-26"
    assert services["procurement-service"]["engineering_owner"] == "EMP-27"
    assert services["refund-service"]["business_owner"] == "EMP-1"
    assert services["procurement-service"]["business_owner"] == "EMP-7"


def test_manifest_owners_are_real_employees():
    for service in load("manifest.yaml")["services"]:
        for role in ("engineering_owner", "business_owner"):
            if role in service:
                assert service[role] in EMPLOYEE_IDS


def test_manifest_config_paths_exist():
    # code and test paths are checked later, once the enterprise code exists
    for service in load("manifest.yaml")["services"]:
        for field in ("config", "rules", "monitoring"):
            if field in service:
                assert (WORLD / service[field]).exists(), f"{service['id']}.{field} -> {service[field]}"


def test_glossary_config_keys_exist():
    for term in load("glossary.yaml")["terms"]:
        if term["config_key"] is not None:
            assert config_key_exists(term["config_key"]), term["config_key"]


def test_glossary_clause_ids_are_well_formed():
    for term in load("glossary.yaml")["terms"]:
        assert term["defined_by"], f"{term['term']} must cite at least one clause"
        for clause in term["defined_by"]:
            assert CLAUSE_ID.match(clause), f"bad clause id {clause!r} in {term['term']!r}"


def test_unimplemented_clauses_are_marked():
    """The clauses with no implementing key in S0 (WORLD_SPEC §18.5) have config_key: null."""
    missing = {t["term"] for t in load("glossary.yaml")["terms"] if t["config_key"] is None}
    assert missing == {"order refund total cap", "chargeback refund block", "PO aggregation"}
