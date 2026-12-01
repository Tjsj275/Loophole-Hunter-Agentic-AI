"""Load the answer key: world states, reference patches, exploits and negative controls.

Evaluation only. The exploits are read straight from WORLD_SPEC §14.1; the rest from
eval/ground_truth/*.yaml. The agent can read none of these files.
"""

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import yaml
from worldgen.seeds import read_spec_block

from lh.core.settings import PROJECT_ROOT, get_settings
from lh.sandbox.changes import Change, apply_changes, parse_changes
from lh.sandbox.scenario import Scenario

GROUND_TRUTH = PROJECT_ROOT / "eval" / "ground_truth"
SPEC = PROJECT_ROOT / "docs" / "WORLD_SPEC.md"


def _read(name: str):
    return yaml.safe_load((GROUND_TRUTH / name).read_text(encoding="utf-8"))


STATES: dict[str, dict[str, list[str]]] = _read("states.yaml")  # domain -> state -> patch ids
REFUND_STATES, PROCUREMENT_STATES = tuple(STATES["refund"]), tuple(STATES["procurement"])


def load_patches() -> dict[str, tuple[Change, ...]]:
    return {patch_id: parse_changes(changes) for patch_id, changes in _read("patches.yaml").items()}


def build_state(name: str, out_dir: Path) -> Path:
    """Write the configuration folder of a world state and return its path."""
    patches = load_patches()
    patch_ids = {**STATES["refund"], **STATES["procurement"]}[name]
    changes = [change for patch_id in patch_ids for change in patches[patch_id]]
    return apply_changes(get_settings().world_dir / "configs", changes, out_dir)


@dataclass(frozen=True)
class Exploit:
    id: str
    loophole: str
    invariant: str
    reproduces_in: tuple[str, ...]
    scenario: Scenario


@dataclass(frozen=True)
class NegativeControl:
    id: str
    states: tuple[str, ...]
    status: str  # how the last step must end
    code: str | None
    scenario: Scenario


def states_for(case_id: str) -> tuple[str, ...]:
    """XP-* and NC-P* run in the procurement states, everything else in the refund states."""
    return PROCUREMENT_STATES if case_id.startswith(("XP-", "NC-P")) else REFUND_STATES


def load_exploits(conn: sqlite3.Connection, orders: dict[str, str]) -> list[Exploit]:
    """`orders` maps the seeded orders' names (H1, H2, ...) to real ids (from labels.yaml)."""
    return [
        Exploit(x["id"], x["loophole"], x["invariant"], tuple(x["reproduces_in"]), _scenario(conn, x, orders))
        for x in read_spec_block(SPEC, "exploits")
    ]


def load_negative_controls(conn: sqlite3.Connection, orders: dict[str, str]) -> list[NegativeControl]:
    data = _read("negative_controls.yaml")
    orders = orders | {name: conn.execute(sql).fetchone()[0] for name, sql in data["orders"].items()}
    return [
        NegativeControl(
            c["id"],
            tuple(c.get("states", states_for(c["id"]))),
            c["expect"]["status"],
            c["expect"]["code"],
            _scenario(conn, c, orders),
        )
        for c in data["controls"]
    ]


def _scenario(conn: sqlite3.Connection, case: dict, orders: dict[str, str]) -> Scenario:
    """Replace order names and owner(NAME) in the steps by real ids."""

    def real(value):
        if not isinstance(value, str):
            return value
        if match := re.fullmatch(r"owner\((\w+)\)", value):
            sql = "SELECT customer_id FROM orders WHERE order_id = ?"
            return conn.execute(sql, (orders[match[1]],)).fetchone()[0]
        return orders.get(value, value)

    steps = [{key: real(value) for key, value in step.items()} for step in case["steps"]]
    return Scenario(title=case["id"], target_invariant=case.get("invariant"), steps=steps)
