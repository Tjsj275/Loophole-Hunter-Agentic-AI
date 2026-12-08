"""Application settings, loaded from environment variables and an optional .env file.

Every setting can be overridden with an environment variable prefixed LH_,
e.g. LH_LLM_PROVIDER=openai_compat. Secrets (API keys) live only in .env,
which git ignores.
"""

from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/lh/core/settings.py -> parents: [0]=core, [1]=lh, [2]=src, [3]=project root
PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LH_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,  # LH_LLM_REPLAY= (emptied in a dashboard) means "not set", not "this folder"
    )

    # --- LLM provider (provider-independent; "mock" needs no network or key) ---
    llm_provider: Literal["mock", "openai_compat", "anthropic"] = "mock"
    llm_model: str = "mock"
    llm_base_url: str | None = None  # e.g. http://localhost:11434/v1 for Ollama
    llm_api_key: SecretStr | None = None
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 3
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"  # Claude only
    llm_reasoning_effort: Literal["low", "medium", "high"] | None = None  # OpenAI-compatible reasoning models
    llm_max_output_tokens: int | None = None  # some free tiers count this against their per-minute limit
    llm_price_input: float = 0.0  # US dollars per million tokens, for models without a known price
    llm_price_output: float = 0.0
    llm_requests_per_minute: int = 0  # free tiers allow about 30; 0 = no limit
    llm_record: Path | None = None  # save every model answer to this file ...
    llm_replay: Path | None = None  # ... or answer from such a file instead of calling a model
    llm_cache: bool = False  # with llm_record: reuse recorded answers, ask the model only new questions

    # --- The API and the web app ---
    api_key: SecretStr | None = None  # if set, every API request but /health must send it (X-API-Key)
    gate_fuzz_scenarios: int = 200  # random attacks per gate run (fewer makes a demo faster)
    demo: bool = False  # demo mode: model answers are replayed (LH_LLM_REPLAY), production resettable

    # --- Synthetic world (values fixed by docs/WORLD_SPEC.md §1) ---
    world_seed: int = 20261120
    world_now: datetime = datetime.fromisoformat("2026-11-20T10:00:00+05:30")

    # --- Attacker limits (WORLD_SPEC §12.1) ---
    attacker_budget: int = 20
    max_actions_per_scenario: int = 8
    max_clock_advance_days: int = 60

    # --- Logging ---
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # --- Paths (derived from the project root; not meant to be overridden) ---
    @property
    def root(self) -> Path:
        return PROJECT_ROOT

    @property
    def world_dir(self) -> Path:
        return PROJECT_ROOT / "world"

    @property
    def enterprise_db(self) -> Path:
        return self.world_dir / "data" / "enterprise.db"

    @property
    def runs_dir(self) -> Path:
        return PROJECT_ROOT / "runs"

    @model_validator(mode="after")
    def _check_provider(self) -> "Settings":
        if self.llm_provider == "openai_compat" and not self.llm_base_url:
            raise ValueError("LH_LLM_BASE_URL is required when LH_LLM_PROVIDER=openai_compat")
        if self.llm_provider == "anthropic" and self.llm_api_key is None:
            raise ValueError("LH_LLM_API_KEY is required when LH_LLM_PROVIDER=anthropic")
        if self.llm_provider != "mock" and self.llm_model == "mock":
            raise ValueError("Set LH_LLM_MODEL to a real model name for a non-mock provider")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (read once, then cached)."""
    return Settings()


def use_env_file(path: Path) -> None:
    """Read settings from this file instead of .env (one file per model: nothing leaks between them)."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"no settings file {path}")
    Settings.model_config["env_file"] = path
    get_settings.cache_clear()
