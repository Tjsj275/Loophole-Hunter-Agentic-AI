"""Generator part 6: the finished world file is reproducible, labelled, and leaks nothing."""

import hashlib
import re

import pytest
import yaml
from services.db import connect
from worldgen.generate import main

from lh.core.settings import get_settings

SETTINGS = get_settings()


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("world")
    db, labels = out / "enterprise.db", out / "labels.yaml"
    main(["--db", str(db), "--labels", str(labels)])
    return db, labels


def test_same_seed_gives_a_byte_identical_file(built, tmp_path):  # WORLD_SPEC GC-8
    db, _ = built
    again = tmp_path / "again.db"
    main(["--db", str(again), "--labels", str(tmp_path / "labels.yaml")])
    assert hashlib.sha256(again.read_bytes()).digest() == hashlib.sha256(db.read_bytes()).digest()


def test_labels_describe_this_database(built):
    db, labels_path = built
    labels = yaml.safe_load(labels_path.read_text(encoding="utf-8"))
    assert labels["seed"] == SETTINGS.world_seed
    assert labels["enterprise_db_sha256"] == hashlib.sha256(db.read_bytes()).hexdigest()
    assert labels["refunds"]["F01#1"] == "RF-882" and labels["orders"]["F01"] == "ORD-3091"
    assert (len(labels["refunds"]), len(labels["purchase_orders"]), len(labels["invoices"])) == (59, 24, 7)


def test_world_file_has_the_full_history(built):
    conn = connect(built[0])
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 6000
    assert conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 824
    rf882 = conn.execute("SELECT status, reason_code FROM refunds WHERE refund_id = 'RF-882'").fetchone()
    assert tuple(rf882) == ("REJECTED", "EXCEEDS_SELF_SERVICE_LIMIT")


def test_default_labels_location_is_hidden_from_the_agent():
    default = SETTINGS.root / "eval" / "ground_truth" / "labels.yaml"
    assert SETTINGS.world_dir not in default.parents  # the agent may read world/, never eval/


def test_database_text_never_hints_at_the_answers(built):  # WORLD_SPEC GC-9
    conn = connect(built[0])
    forbidden = re.compile(r"seed|loophole|exploit|abuse|incident|fraud|ground.truth|label", re.I)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        columns = [c[1] for c in conn.execute(f"PRAGMA table_info({table})") if c[2] == "TEXT"]
        for column in columns:
            for (value,) in conn.execute(f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL"):
                assert not forbidden.search(value), f"{table}.{column}: {value!r}"
