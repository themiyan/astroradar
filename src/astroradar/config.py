"""Configuration loading.

Configuration lives in a YAML file that is safe to commit. Secrets never go in
it: they are resolved separately by :mod:`astroradar.keys`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

DEFAULT_CONFIG_PATH = "config/astroradar.yaml"


class ArxivConfig(BaseModel):
    feeds: list[str] = Field(default_factory=lambda: ["astro-ph"])
    categories: list[str] = Field(default_factory=list)


class DatabaseConfig(BaseModel):
    url: str = "sqlite:///data/astroradar.db"


class StageConfig(BaseModel):
    model: str
    reasoning_effort: str | None = None
    max_output_tokens: int = 4000
    batch_size: int = 10
    api_base: str | None = None
    # Set these for a model whose price LiteLLM does not know.
    input_usd_per_mtok: float | None = None
    output_usd_per_mtok: float | None = None


class BudgetConfig(BaseModel):
    daily_usd: float = 2.0
    monthly_usd: float = 15.0
    # Charged per million tokens, input and output alike, when a paid model has
    # no known price. High on purpose: an unpriced model must not run unbounded.
    unknown_price_usd_per_mtok: float = 30.0


class LLMConfig(BaseModel):
    stages: dict[str, StageConfig] = Field(default_factory=dict)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    # Reuse the unchanging start of a prompt across calls where the provider
    # needs to be asked for it. Providers that cache by themselves ignore this.
    prompt_cache: bool = True

    def stage(self, name: str) -> StageConfig:
        try:
            return self.stages[name]
        except KeyError as exc:
            raise KeyError(f"No model configured for stage '{name}' (llm.stages.{name})") from exc


class ScreeningConfig(BaseModel):
    profile: str = "config/profile.yaml"
    skim_max: int = 10
    discovery_max: int = 2


class DigestConfig(BaseModel):
    output_dir: str = "digests"


class AppConfig(BaseModel):
    port: int = 8765
    # Longest paper text sent to a model, in characters. Longer papers are cut
    # at this point and the reader is told.
    max_paper_chars: int = 300_000


class SecretsConfig(BaseModel):
    keychain: dict[str, str] = Field(default_factory=dict)


class Config(BaseModel):
    arxiv: ArxivConfig = Field(default_factory=ArxivConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    screening: ScreeningConfig = Field(default_factory=ScreeningConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    app: AppConfig = Field(default_factory=AppConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)

    @property
    def database_url(self) -> str:
        """The database URL, preferring a non-empty DATABASE_URL environment variable."""
        env = os.environ.get("DATABASE_URL", "").strip()
        return env or self.database.url


class Watchlist(BaseModel):
    terms: list[str] = Field(default_factory=list)
    authors: list[str] = Field(default_factory=list)


class Profile(BaseModel):
    name: str = "the researcher"
    interests: str = ""
    discovery: str = ""
    watchlist: Watchlist = Field(default_factory=Watchlist)


def _read_yaml(path: str | Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level")
    return data


def load_config(path: str | Path | None = None) -> Config:
    """Load the configuration file.

    The path comes from the argument, then ASTRORADAR_CONFIG, then the default.
    A missing default file yields the built-in defaults so that tests and first
    runs work without any setup.
    """
    explicit = path or os.environ.get("ASTRORADAR_CONFIG")
    target = Path(explicit or DEFAULT_CONFIG_PATH)
    if not target.exists():
        if explicit:
            raise FileNotFoundError(f"Config file not found: {target}")
        return Config()
    return Config.model_validate(_read_yaml(target))


def load_profile(path: str | Path) -> Profile:
    """Load the research profile. A missing file yields an empty profile."""
    target = Path(path)
    if not target.exists():
        return Profile()
    return Profile.model_validate(_read_yaml(target))
