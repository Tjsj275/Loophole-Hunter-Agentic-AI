"""Generator part 1: the organisation matches WORLD_SPEC §2 and is reproducible."""

import re
from collections import Counter

import pytest
import yaml
from services.db import connect, create_schema
from worldgen.org import FIXED_VENDORS, build_org, insert_org

from lh.core.settings import get_settings

SEED = get_settings().world_seed
SPEC = get_settings().root / "docs" / "WORLD_SPEC.md"


@pytest.fixture(scope="module")
def org():
    return build_org(SEED)


def spec_block(name: str) -> dict:
    """Read a machine-readable YAML block straight out of WORLD_SPEC.md."""
    text = SPEC.read_text(encoding="utf-8")
    match = re.search(rf"<!-- BEGIN {name} -->\s*```yaml\n(.*?)```", text, re.S)
    return yaml.safe_load(match.group(1))


def test_forty_employees_in_six_departments(org):
    assert [e.emp_id for e in org.employees] == [f"EMP-{n}" for n in range(1, 41)]
    by_dept = Counter(e.dept for e in org.employees)
    assert by_dept == {"FIN": 6, "PRC": 2, "OPS": 8, "FAC": 8, "IT": 8, "MKT": 8}


def test_reporting_lines(org):
    emp = {e.emp_id: e for e in org.employees}
    for e in org.employees:
        if e.role == "staff":  # staff report to a team lead in the same department
            assert (emp[e.manager_id].role, emp[e.manager_id].dept) == ("team_lead", e.dept)
        if e.role == "team_lead":  # team leads report to their department head
            assert (emp[e.manager_id].role, emp[e.manager_id].dept) == ("dept_head", e.dept)
    heads = Counter(e.dept for e in org.employees if e.role == "dept_head")
    assert heads == {"OPS": 1, "FAC": 1, "IT": 1, "MKT": 1}


def test_named_roles_from_the_spec(org):
    role = {e.emp_id: e.role for e in org.employees}
    assert role["EMP-1"] == "finance_controller"
    assert role["EMP-2"] == role["EMP-3"] == "refund_manager"
    assert role["EMP-4"] == "support_lead"
    assert role["EMP-7"] == "head_of_procurement"
    assert role["EMP-26"] == role["EMP-27"] == "team_lead"  # the two engineering owners
    assert {e.emp_id for e in org.employees if e.manager_id == "EMP-18"} == {"EMP-20", "EMP-21", "EMP-22"}


def test_delegations_match_the_spec(org):
    expected = spec_block("seeds_procurement")["delegations"]
    actual = [
        {
            "id": d.delegation_id,
            "delegator": d.delegator_id,
            "delegate": d.delegate_id,
            "scope": d.scope,
            "start": d.start_date,
            "end": d.end_date,
        }
        for d in org.delegations
    ]
    assert actual == expected


def test_vendors(org):
    assert [v.vendor_id for v in org.vendors] == [f"VEN-{n}" for n in range(1, 61)]
    assert len({v.name for v in org.vendors}) == 60  # names are unique
    for n, (name, category, invoice_format) in FIXED_VENDORS.items():
        vendor = org.vendors[n - 1]
        assert (vendor.name, vendor.category, vendor.invoice_format) == (name, category, invoice_format)


def test_same_seed_same_company_other_seed_other_names():
    assert build_org(SEED) == build_org(SEED)
    assert build_org(SEED).employees != build_org(SEED + 1).employees


def test_org_fits_the_database_schema(org):
    conn = connect(":memory:")
    create_schema(conn)
    insert_org(conn, org)  # foreign keys and CHECK constraints are enforced
    assert conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 40
    assert conn.execute("SELECT COUNT(*) FROM vendors").fetchone()[0] == 60
    assert conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0] == 4
