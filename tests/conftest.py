"""Shared pytest fixtures."""

import os
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from worldgen.generate import main as generate_world

from lh.core.settings import Settings, get_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Every test starts with no LH_* variables from your shell or .env and a fresh settings cache."""
    for name in list(os.environ):
        if name.startswith("LH_"):
            monkeypatch.delenv(name)
    monkeypatch.setitem(Settings.model_config, "env_file", None)  # your real model settings stay out
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass(frozen=True)
class World:
    db: Path
    labels: dict


@pytest.fixture(scope="session")
def world_files(tmp_path_factory) -> World:
    """Voltaro's database and the hidden labels, built once per test run from the seed."""
    folder = tmp_path_factory.mktemp("voltaro")
    db, labels = folder / "enterprise.db", folder / "labels.yaml"
    generate_world(["--db", str(db), "--labels", str(labels)])
    return World(db, yaml.safe_load(labels.read_text(encoding="utf-8")))
