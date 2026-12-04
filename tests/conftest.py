from __future__ import annotations

import json
from pathlib import Path

import pytest

from astroradar.config import Config, Profile, StageConfig, Watchlist
from astroradar.db import init_db, make_engine, make_session_factory

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def rss_bytes() -> bytes:
    return (FIXTURES / "rss_sample.xml").read_bytes()


@pytest.fixture
def config(tmp_path, monkeypatch) -> Config:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cfg = Config()
    cfg.database.url = f"sqlite:///{tmp_path / 'test.db'}"
    cfg.llm.stages["screen"] = StageConfig(model="fake/model", batch_size=3)
    cfg.digest.output_dir = str(tmp_path / "digests")
    return cfg


@pytest.fixture
def factory(config):
    engine = make_engine(config.database_url)
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def profile() -> Profile:
    return Profile(
        name="Test Reader",
        interests="High-redshift galaxies.",
        discovery="Anything remarkable.",
        watchlist=Watchlist(terms=["IceCube", "EAGLE"], authors=[]),
    )


def fake_response(payload: object, *, prompt_tokens: int = 100, completion_tokens: int = 50):
    """A minimal stand-in for a LiteLLM completion response."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }
