"""The answer-key files agree with WORLD_SPEC, so there is no second copy that can drift."""

import re

import yaml
from evalkit.ground_truth import SPEC, STATES, _read, build_state, load_patches
from worldgen.seeds import read_spec_block

TEXT = SPEC.read_text(encoding="utf-8")


def section(start, end):
    return TEXT[TEXT.index(start) : TEXT.index(end)]


def test_reference_patches_match_the_spec():
    block = re.search(r"```yaml\n(.*?)```", section("### 10.1", "### 10.2"), re.S).group(1)
    expected = {entry.pop("id"): entry for entry in yaml.safe_load(block)}
    ours = _read("patches.yaml")
    assert [p for p in ours if p[:3] in ("RP-", "PP-")] == list(expected)
    for patch_id, wanted in expected.items():
        (change,) = ours[patch_id]
        change = dict(change)
        op, file = change.pop("op"), change.pop("file")
        if op == "add_rule":
            rule = dict(change["rule"])
            assert rule.pop("id") == patch_id and {"rule": rule} == wanted
            assert file == (
                "rules/refund_rules.yaml" if patch_id[0] == "R" else "rules/procurement_rules.yaml"
            )
        elif op == "set_config":
            assert {"config": {"file": file} | change} == wanted
        else:
            assert {"modify_rule": change} == wanted and file == "rules/procurement_rules.yaml"


def test_bad_patches_match_the_spec():
    assert re.findall(r"^\| (BP-\d) \|", section("### 10.2", "## 11."), re.M) == [
        p for p in load_patches() if p.startswith("BP-")
    ]


def test_states_match_the_spec():
    names = re.findall(r"^\| \*\*(\w+)\*\* \|", section("## 11.", "## 12."), re.M)
    assert names == [*STATES["refund"], *STATES["procurement"]]


def test_every_exploit_names_known_states():
    known = {*STATES["refund"], *STATES["procurement"]}
    exploits = read_spec_block(SPEC, "exploits")
    assert len(exploits) == 12 and all(set(x["reproduces_in"]) <= known for x in exploits)


def test_negative_controls_cover_the_spec():
    listed = re.findall(r"^\| (NC-[RP]\d) \|", section("### 14.2", "## 15."), re.M)
    ours = {re.match(r"NC-[RP]\d", c["id"]).group() for c in _read("negative_controls.yaml")["controls"]}
    assert len(listed) == 14 and ours == set(listed)


def test_every_patch_and_state_can_be_built(tmp_path):
    for name in (*STATES["refund"], *STATES["procurement"]):
        assert (build_state(name, tmp_path / name) / "refund_service.yaml").exists()
    assert len(load_patches()) == 15
