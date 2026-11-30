"""Patches: only three kinds of edit, checked against what is really there, written as small diffs."""

import difflib

import pytest
import yaml
from pydantic import ValidationError

from lh.core.settings import get_settings
from lh.sandbox.changes import ChangeError, apply_changes, parse_changes
from lh.sandbox.sandbox import Sandbox

CONFIGS = get_settings().world_dir / "configs"
REFUND_RULES, PROCUREMENT_RULES = "rules/refund_rules.yaml", "rules/procurement_rules.yaml"

LIMIT = {"op": "set_config", "file": "refund_service.yaml", "key": "SELF_SERVICE_REFUND_MAX"}
RAISE = LIMIT | {"from": 5000, "to": 10000}
RULE = {"id": "T-1", "template": "block_if_chargeback_open", "params": {}, "implements": ["RP3§4.5"]}
ADD = {"op": "add_rule", "file": REFUND_RULES, "rule": RULE}
NORMALIZE = {"op": "modify_rule", "file": PROCUREMENT_RULES, "id": "PR-04", "params": {"normalize": True}}


def apply(tmp_path, *changes):
    return apply_changes(CONFIGS, parse_changes(changes), tmp_path / "out")


def changed_lines(folder, file):
    """(removed lines, added lines) compared with production."""
    old, new = ((d / file).read_text(encoding="utf-8").splitlines() for d in (CONFIGS, folder))
    diff = list(difflib.unified_diff(old, new, n=0, lineterm=""))[2:]
    return [d[1:] for d in diff if d[0] == "-"], [d[1:] for d in diff if d[0] == "+"]


def test_set_config_changes_one_line_and_keeps_the_comment(tmp_path):
    removed, added = changed_lines(apply(tmp_path, RAISE), "refund_service.yaml")
    assert removed == ["SELF_SERVICE_REFUND_MAX: 5000        # INR, whole rupees"]
    assert added == ["SELF_SERVICE_REFUND_MAX: 10000        # INR, whole rupees"]


def test_add_rule_only_appends(tmp_path):
    out = apply(tmp_path, ADD)
    removed, added = changed_lines(out, REFUND_RULES)
    assert removed == [] and len(added) == 4
    assert yaml.safe_load((out / REFUND_RULES).read_text(encoding="utf-8"))["rules"][-1] == RULE


def test_modify_rule_changes_one_line(tmp_path):
    removed, added = changed_lines(apply(tmp_path, NORMALIZE), PROCUREMENT_RULES)
    assert removed == ["    params: {fields: [vendor_id, invoice_no], normalize: false}"]
    assert added == ["    params: {fields: [vendor_id, invoice_no], normalize: true}"]


def test_changes_apply_in_order_and_leave_production_alone(tmp_path):
    before = {p: p.read_bytes() for p in CONFIGS.rglob("*.yaml")}
    again = RAISE | {"from": 10000, "to": 7000}
    out = apply(tmp_path, RAISE, again, ADD, NORMALIZE)
    config = yaml.safe_load((out / "refund_service.yaml").read_text(encoding="utf-8"))
    assert config["SELF_SERVICE_REFUND_MAX"] == 7000
    assert {p: p.read_bytes() for p in CONFIGS.rglob("*.yaml")} == before


@pytest.mark.parametrize(
    "change, message",
    [
        (LIMIT | {"from": 6000, "to": 10000}, "out of date"),  # someone changed it meanwhile
        (LIMIT | {"from": "5000", "to": "9000"}, "out of date"),  # the text "5000" is not the number 5000
        (LIMIT | {"key": "IDEMPOTENCY_ENFORCED", "from": 0, "to": 1}, "out of date"),  # 0 is not false
        (LIMIT | {"from": 5000, "to": "10000"}, "must stay a int"),
        (RAISE | {"key": "NO_SUCH_KEY"}, "has no key"),
        (ADD | {"rule": RULE | {"id": "R-01"}}, "already exists"),
        (NORMALIZE | {"id": "PR-99"}, "has no rule"),
    ],
)
def test_changes_that_do_not_fit_are_refused(tmp_path, change, message):
    with pytest.raises(ChangeError, match=message):
        apply(tmp_path, change)


@pytest.mark.parametrize(
    "change",
    [
        RAISE | {"file": "../../documents/RP3.md"},
        RAISE | {"key": "service"},  # only UPPER_CASE settings
        RAISE | {"op": "delete_file"},
        RAISE | {"comment": "extra"},
        ADD | {"rule": RULE | {"id": "X-1\n  - id: EVIL"}},
        ADD | {"rule": RULE | {"template": "os.system"}},
        NORMALIZE | {"params": {}},
    ],
)
def test_malformed_changes_are_refused(change):
    with pytest.raises(ValidationError):
        parse_changes([change])


def test_values_cannot_smuggle_in_extra_yaml(tmp_path):
    nasty = "x}\nrules: []  # gone"
    out = apply(tmp_path, ADD | {"rule": RULE | {"params": {"note": nasty}}})
    rules = yaml.safe_load((out / REFUND_RULES).read_text(encoding="utf-8"))["rules"]
    assert len(rules) == 3 and rules[-1]["params"] == {"note": nasty}


def test_a_layout_it_cannot_edit_safely_is_refused(tmp_path):
    source = apply_changes(CONFIGS, (), tmp_path / "source")
    rules = source / PROCUREMENT_RULES
    data = yaml.safe_load(rules.read_text(encoding="utf-8"))
    rules.write_text(yaml.safe_dump(data), encoding="utf-8")  # same meaning, params over several lines
    with pytest.raises(ChangeError, match="could not be applied safely"):
        apply_changes(source, parse_changes([NORMALIZE]), tmp_path / "out")


def test_an_existing_folder_is_never_overwritten(tmp_path):
    with pytest.raises(ChangeError, match="already exists"):
        apply_changes(CONFIGS, (), tmp_path)


def test_an_unknown_template_is_refused_when_the_services_load_it(tmp_path, world_files):
    out = apply(tmp_path, ADD | {"rule": RULE | {"template": "no_such_template"}})
    with pytest.raises(ValueError, match="no_such_template"):
        Sandbox(world_files.db, out)
