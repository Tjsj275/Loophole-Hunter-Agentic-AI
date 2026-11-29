"""World generator, part 6: one command that builds Voltaro from the seed.

    python tools/generate_world.py            # writes world/data/enterprise.db
                                              # and eval/ground_truth/labels.yaml

The database is what the agent investigates. The labels file (which real ID is which
seeded incident) is the hidden half of the answer key: it lives under eval/, which the
agent can never read (WORLD_SPEC §23).
"""

import argparse
import hashlib
import random
import sqlite3
from pathlib import Path

import yaml
from faker import Faker
from services.db import connect, create_schema

from lh.core.settings import get_settings

from .background_procurement import plan_background_procurement
from .background_refunds import plan_background_refunds
from .history import SeededLabels, execute, make_pools, plan_seeded, seeded_labels_from
from .org import build_org, insert_org
from .seeds import load_procurement_seeds, load_refund_seeds


def build_world(seed: int, spec_path: Path, config_dir: Path) -> tuple[sqlite3.Connection, SeededLabels]:
    """The whole company, in memory: organisation, seeded incidents and background, one timeline."""
    conn = connect(":memory:")
    create_schema(conn)
    org = build_org(seed)
    insert_org(conn, org)

    rng, fake = random.Random(seed), Faker("en_IN")
    fake.seed_instance(seed)
    pools = make_pools(rng)
    refund_seeds, procurement_seeds = load_refund_seeds(spec_path), load_procurement_seeds(spec_path)
    vendor_category = {v.vendor_id: v.category for v in org.vendors}

    seeded, labels = plan_seeded(refund_seeds, procurement_seeds, pools, rng, fake, vendor_category)
    refunds = plan_background_refunds(pools, rng, fake, seeded.customers, len(seeded.orders))
    purchasing = plan_background_procurement(rng, org, procurement_seeds)
    ids = execute(conn, config_dir, [seeded, refunds, purchasing], pools)
    return conn, seeded_labels_from(labels, ids)


def save_database(conn: sqlite3.Connection, db_path: Path) -> str:
    """Write the in-memory database to a file and return the file's SHA-256.

    VACUUM INTO writes a fresh, compact copy, so the same history always gives the same bytes.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn.execute("VACUUM INTO ?", (str(db_path),))
    return hashlib.sha256(db_path.read_bytes()).hexdigest()


def write_labels(labels: SeededLabels, seed: int, db_sha256: str, labels_path: Path) -> None:
    labels_path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "seed": seed,
        "enterprise_db_sha256": db_sha256,  # which database these labels describe
        "customers": labels.customers,
        "orders": labels.orders,
        "refunds": labels.refunds,
        "chargebacks": labels.chargebacks,
        "purchase_orders": labels.pos,
        "invoices": labels.invoices,
    }
    labels_path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True), encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Build the Voltaro world from its seed.")
    parser.add_argument("--seed", type=int, default=settings.world_seed)
    parser.add_argument("--db", type=Path, default=settings.enterprise_db)
    parser.add_argument(
        "--labels", type=Path, default=settings.root / "eval" / "ground_truth" / "labels.yaml"
    )
    args = parser.parse_args(argv)

    spec = settings.root / "docs" / "WORLD_SPEC.md"
    conn, labels = build_world(args.seed, spec, settings.world_dir / "configs")
    digest = save_database(conn, args.db)
    write_labels(labels, args.seed, digest, args.labels)

    print(f"Voltaro world built from seed {args.seed}")
    for table in ("customers", "orders", "refunds", "chargebacks", "purchase_orders", "invoices", "api_logs"):
        print(f"  {table:<16} {conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:>6}")
    print(f"  database  {args.db}\n  sha256    {digest}\n  labels    {args.labels}  (hidden from the agent)")
