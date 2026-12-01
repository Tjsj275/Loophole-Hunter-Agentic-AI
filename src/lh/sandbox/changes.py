"""Changes to Voltaro's configuration: the only edits a patch may make (WORLD_SPEC §10, §11).

Three operations exist: set one config key, add one rule, change the parameters of one rule.
They are applied to a COPY of the configuration folder, as small text edits that keep comments
and layout (so a human reviewer sees a short diff). After each edit the file is read back and
must mean exactly what was intended; otherwise nothing is accepted.
"""

import copy
import hashlib
import json
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, TypeAdapter

ConfigFile = Literal["refund_service.yaml", "procurement_service.yaml"]
RuleFile = Literal["rules/refund_rules.yaml", "rules/procurement_rules.yaml"]
RuleId = Annotated[str, Field(pattern=r"^[A-Z]{1,4}-[A-Za-z0-9]{1,12}$")]
Value = StrictBool | StrictInt | StrictStr


class ChangeError(ValueError):
    """The change does not fit the current configuration."""


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class SetConfig(_Change):
    op: Literal["set_config"]
    file: ConfigFile
    key: Annotated[str, Field(pattern=r"^[A-Z][A-Z_]*$")]  # UPPER_CASE settings only
    old: Value = Field(alias="from")  # what the author believes is there now
    new: Value = Field(alias="to")


class NewRule(_Change):
    id: RuleId
    template: Annotated[str, Field(pattern=r"^[a-z_]+$")]
    params: dict[str, Any]
    implements: tuple[str, ...]


class AddRule(_Change):
    op: Literal["add_rule"]
    file: RuleFile
    rule: NewRule


class ModifyRule(_Change):
    op: Literal["modify_rule"]
    file: RuleFile
    id: RuleId
    params: Annotated[dict[str, Any], Field(min_length=1)]  # merged into the rule's parameters


Change = Annotated[SetConfig | AddRule | ModifyRule, Field(discriminator="op")]
parse_changes = TypeAdapter(tuple[Change, ...]).validate_python


def fingerprint(changes: Iterable[Change]) -> str:
    """Identifies exactly these changes, in this order. An approval is valid for one fingerprint only."""
    data = [change.model_dump(mode="json", by_alias=True) for change in changes]
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def apply_changes(config_dir: Path, changes: Iterable[Change], out_dir: Path) -> Path:
    """Copy `config_dir` to the new folder `out_dir` and apply the changes there, in order."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        raise ChangeError(f"{out_dir} already exists")
    shutil.copytree(config_dir, out_dir)
    for change in changes:
        path = out_dir / change.file
        before = path.read_text(encoding="utf-8")
        intended = _intended(yaml.safe_load(before), change)
        after = _edit_text(before, change)
        if yaml.safe_load(after) != intended:
            raise ChangeError(f"{change.op} could not be applied safely to {change.file}")
        path.write_text(after, encoding="utf-8", newline="\n")
    return out_dir


# --------------------------------------------------------------------------- what a change means


def _intended(data: dict, change: Change) -> dict:
    """The file's content after the change, worked out on the data (not on the text)."""
    data = copy.deepcopy(data)
    if isinstance(change, SetConfig):
        if change.key not in data:
            raise ChangeError(f"{change.file} has no key {change.key}")
        current = data[change.key]
        if type(current) is not type(change.old) or current != change.old:
            raise ChangeError(f"{change.key} is {current!r}, not {change.old!r}: the change is out of date")
        if type(change.new) is not type(current):
            raise ChangeError(f"{change.key} must stay a {type(current).__name__}")
        data[change.key] = change.new
        return data
    rules = data["rules"]
    if isinstance(change, AddRule):
        if any(rule["id"] == change.rule.id for rule in rules):
            raise ChangeError(f"rule {change.rule.id} already exists")
        rules.append(_as_data(change.rule))
        return data
    for rule in rules:
        if rule["id"] == change.id:
            rule["params"].update(copy.deepcopy(change.params))
            return data
    raise ChangeError(f"{change.file} has no rule {change.id}")


def _as_data(rule: NewRule) -> dict:
    return {
        "id": rule.id,
        "template": rule.template,
        "params": copy.deepcopy(rule.params),
        "implements": list(rule.implements),
    }


# --------------------------------------------------------------------------- how it is written


def _edit_text(text: str, change: Change) -> str:
    if isinstance(change, SetConfig):
        pattern = rf"^({re.escape(change.key)}:[ \t]*)[^#\n]*?([ \t]*(?:#.*)?)$"
        return re.sub(pattern, lambda m: m[1] + _inline(change.new) + m[2], text, count=1, flags=re.M)
    if isinstance(change, AddRule):
        rule = _as_data(change.rule)
        lines = [f"    {key}: {_inline(value)}" for key, value in rule.items()]
        lines[0] = "  - " + lines[0].lstrip()
        return text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    current = next(r["params"] for r in yaml.safe_load(text)["rules"] if r["id"] == change.id)
    merged = _inline({**current, **change.params})
    pattern = rf"(^  - id: {re.escape(change.id)}\n(?:    .*\n)*?    params: ).*$"
    return re.sub(pattern, lambda m: m[1] + merged, text, count=1, flags=re.M)


def _inline(value: Any) -> str:
    """One-line YAML for a value, e.g. {days: 30} or true."""
    dumped = yaml.safe_dump(value, default_flow_style=True, sort_keys=False, allow_unicode=True, width=10_000)
    return dumped.removesuffix("...\n").strip()
