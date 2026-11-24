"""Settings: defaults match WORLD_SPEC, env overrides work, bad configs fail early."""

import pytest
from pydantic import ValidationError

from lh.core.settings import PROJECT_ROOT, Settings


def load(**env) -> Settings:
    """Build Settings from the given LH_* values only (ignores any real .env file)."""
    return Settings(_env_file=None, **env)


def test_defaults_match_world_spec():
    s = load()
    assert s.llm_provider == "mock"
    assert s.world_seed == 20261120
    assert s.world_now.isoformat() == "2026-11-20T10:00:00+05:30"
    assert (s.attacker_budget, s.max_actions_per_scenario, s.max_clock_advance_days) == (20, 8, 60)


def test_env_variable_overrides_default(monkeypatch):
    monkeypatch.setenv("LH_LLM_PROVIDER", "openai_compat")
    monkeypatch.setenv("LH_LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("LH_LLM_MODEL", "qwen2.5:7b")
    s = load()
    assert s.llm_provider == "openai_compat"
    assert s.llm_model == "qwen2.5:7b"


@pytest.mark.parametrize(
    "env, message",
    [
        ({"llm_provider": "openai_compat", "llm_model": "m"}, "LH_LLM_BASE_URL"),
        ({"llm_provider": "anthropic", "llm_model": "m"}, "LH_LLM_API_KEY"),
        ({"llm_provider": "openai_compat", "llm_base_url": "http://x"}, "LH_LLM_MODEL"),
        ({"llm_provider": "not_a_provider"}, "llm_provider"),
    ],
)
def test_incomplete_provider_config_fails_at_startup(env, message):
    with pytest.raises(ValidationError, match=message):
        load(**env)


def test_api_key_is_hidden_when_printed():
    s = load(llm_provider="anthropic", llm_model="m", llm_api_key="sk-test-123")
    assert "sk-test-123" not in repr(s)
    assert s.llm_api_key.get_secret_value() == "sk-test-123"


def test_paths_are_anchored_at_project_root():
    s = load()
    assert (PROJECT_ROOT / "pyproject.toml").exists()
    assert s.enterprise_db == PROJECT_ROOT / "world" / "data" / "enterprise.db"
