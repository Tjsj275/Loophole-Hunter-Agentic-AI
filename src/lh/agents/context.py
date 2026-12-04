"""What the agents are shown: the company's own policies, configuration, rules and data layout.

Only material the agent may read (WORLD_SPEC §23): documents after quarantine, configuration,
and the database schema. Nothing from the answer key.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from lh.core.settings import get_settings
from lh.knowledge.documents import Library, load_library
from lh.sandbox import invariants

DOMAINS = {
    "refund": {
        "documents": ("RP3", "RP2", "API-R"),
        "configs": ("refund_service.yaml", "rules/refund_rules.yaml"),
        "invariants": ("INV-R1", "INV-R2", "INV-R3", "INV-R4", "INV-R5", "INV-R6"),
        "tables": ("customers", "orders", "payments", "refunds", "chargebacks"),
    },
    "procurement": {
        "documents": ("PP2", "PSG"),
        "configs": ("procurement_service.yaml", "rules/procurement_rules.yaml"),
        "invariants": ("INV-P1", "INV-P2", "INV-P3", "INV-P4", "INV-P5"),
        "tables": ("employees", "vendors", "delegations", "purchase_orders", "po_approvals", "invoices"),
    },
}


@dataclass(frozen=True)
class Brief:
    domain: str
    text: str  # policies, configuration, rules, invariants, schema


def make_brief(
    domain: str,
    config_dir: Path,
    approved: tuple[str, ...] | None = None,
    library: Library | None = None,
    world_dir: Path | None = None,
) -> Brief:
    world = Path(world_dir or get_settings().world_dir)
    library = library or load_library(world)
    spec = DOMAINS[domain]
    now = get_settings().world_now
    parts = [
        f"## Today\nIt is {now:%d %B %Y, %H:%M} (India time) in the company and in the sandbox, whatever "
        "your own calendar says. Order, refund and approval dates are relative to this moment.",
        "## Policies (quote them by reference, e.g. RP3§4.2)",
    ]
    for passage in library.passages:
        if passage.document.doc_id in spec["documents"]:
            parts.append(f"[{passage.ref}] {passage.text}")
    for name in spec["configs"]:
        parts.append(f"## Configuration file {name}\n{(Path(config_dir) / name).read_text(encoding='utf-8')}")
    chosen = [i for i in spec["invariants"] if approved is None or i in approved]
    parts.append("## Business rules that must hold (approved invariants)")
    parts += [f"{i}: {invariants.INVARIANTS[i].statement}" for i in chosen]
    schema = (world / "enterprise_repo" / "services" / "schema.sql").read_text(encoding="utf-8")
    tables = [t for t in re.split(r"\n(?=CREATE TABLE )", schema) if t.startswith("CREATE TABLE")]
    parts.append("## Database tables you may query (read-only)")
    parts += [t.split(") STRICT;")[0] + ")" for t in tables if t.split()[2] in spec["tables"]]
    return Brief(domain, "\n\n".join(parts))
