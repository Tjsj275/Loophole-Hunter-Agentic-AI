"""Shared pytest fixtures."""

import os

import pytest

from lh.core.settings import get_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Every test starts with no LH_* variables from your shell and a fresh settings cache."""
    for name in list(os.environ):
        if name.startswith("LH_"):
            monkeypatch.delenv(name)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
