from __future__ import annotations

import pytest

from astroradar import keys
from astroradar.config import load_config, load_profile
from astroradar.db import normalise_url


def test_defaults_when_no_config_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ASTRORADAR_CONFIG", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    config = load_config()

    assert config.arxiv.feeds == ["astro-ph"]
    assert config.database_url == "sqlite:///data/astroradar.db"


def test_missing_explicit_config_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


def test_database_url_env_overrides_config_unless_empty(monkeypatch):
    config = load_config("config/astroradar.yaml")

    monkeypatch.setenv("DATABASE_URL", "postgresql://example/db")
    assert config.database_url == "postgresql://example/db"

    # GitHub Actions passes an unset secret as an empty string.
    monkeypatch.setenv("DATABASE_URL", "")
    assert config.database_url == "sqlite:///data/astroradar.db"


def test_shipped_config_and_profile_load():
    config = load_config("config/astroradar.yaml")
    profile = load_profile(config.screening.profile)

    assert config.llm.stage("screen").model
    assert profile.interests.strip()
    assert profile.watchlist.terms


def test_postgres_scheme_is_normalised():
    assert normalise_url("postgres://u:p@host/db") == "postgresql://u:p@host/db"
    assert normalise_url("sqlite:///x.db") == "sqlite:///x.db"


def test_environment_wins_over_keychain(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    monkeypatch.setattr(keys, "_from_keychain", lambda service: "from-keychain")
    assert keys.get_secret("ANTHROPIC_API_KEY") == "from-env"


def test_keychain_is_used_with_the_mapped_service_name(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    asked = []

    def lookup(service):
        asked.append(service)
        return "from-keychain"

    monkeypatch.setattr(keys, "_from_keychain", lookup)
    value = keys.get_secret("ANTHROPIC_API_KEY", keychain={"ANTHROPIC_API_KEY": "my-claude-key"})

    assert value == "from-keychain"
    assert asked == ["my-claude-key"]


def test_missing_secret(monkeypatch):
    monkeypatch.delenv("ADS_API_TOKEN", raising=False)
    monkeypatch.setattr(keys, "_from_keychain", lambda service: None)

    assert keys.get_secret("ADS_API_TOKEN") is None
    with pytest.raises(keys.MissingSecret):
        keys.get_secret("ADS_API_TOKEN", required=True)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("anthropic/claude-haiku-5-5", "ANTHROPIC_API_KEY"),
        ("openai/some-model", "OPENAI_API_KEY"),
        ("gemini/some-model", "GEMINI_API_KEY"),
        ("github/some-model", "GITHUB_API_KEY"),
        ("ollama/llama", None),
    ],
)
def test_key_name_for_model(model, expected):
    assert keys.key_name_for_model(model) == expected


def test_ensure_model_key_exports_for_the_provider(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(keys, "_from_keychain", lambda service: "sk-test")

    assert keys.ensure_model_key("openai/some-model") is True
    import os

    assert os.environ["OPENAI_API_KEY"] == "sk-test"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(keys, "_from_keychain", lambda service: None)
    assert keys.ensure_model_key("gemini/some-model") is False
    assert keys.ensure_model_key("ollama/llama") is True


class FakeRun:
    """Stands in for subprocess.run and records what gh was asked to do."""

    def __init__(self, returncode=0, stderr=""):
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self


def test_push_secret_passes_the_value_on_stdin_only(monkeypatch):
    monkeypatch.setattr(keys.shutil, "which", lambda name: "/usr/bin/gh")
    run = FakeRun()

    keys.push_secret("ANTHROPIC_API_KEY", " sk-secret \n", repo="me/repo", runner=run)

    command, kwargs = run.calls[0]
    assert command == ["gh", "secret", "set", "ANTHROPIC_API_KEY", "--repo", "me/repo"]
    assert "sk-secret" not in " ".join(command)
    assert kwargs["input"] == "sk-secret"


@pytest.mark.parametrize("value", ["", "   ", "\n"])
def test_push_secret_refuses_an_empty_value(monkeypatch, value):
    monkeypatch.setattr(keys.shutil, "which", lambda name: "/usr/bin/gh")
    run = FakeRun()

    with pytest.raises(keys.SecretPushError, match="empty"):
        keys.push_secret("ANTHROPIC_API_KEY", value, runner=run)
    assert run.calls == []


def test_push_secret_reports_a_gh_failure_without_the_value(monkeypatch):
    monkeypatch.setattr(keys.shutil, "which", lambda name: "/usr/bin/gh")
    run = FakeRun(returncode=1, stderr="HTTP 403: Resource not accessible\n")

    with pytest.raises(keys.SecretPushError) as caught:
        keys.push_secret("ANTHROPIC_API_KEY", "sk-secret", runner=run)
    assert "Resource not accessible" in str(caught.value)
    assert "sk-secret" not in str(caught.value)


def test_secrets_push_command_skips_missing_keys(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from astroradar import cli

    monkeypatch.chdir(tmp_path)
    for name in ("ANTHROPIC_API_KEY", "ZOTERO_API_KEY", "ADS_API_TOKEN", "ASTRORADAR_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(keys, "_from_keychain", lambda service: None)
    monkeypatch.setenv("ZOTERO_API_KEY", "zot-value")
    pushed = []
    monkeypatch.setattr(cli, "push_secret", lambda name, value, repo=None: pushed.append(name))

    result = CliRunner().invoke(cli.app, ["secrets-push", "ANTHROPIC_API_KEY", "ZOTERO_API_KEY"])

    assert result.exit_code == 0, result.output
    assert "ANTHROPIC_API_KEY: not found on this machine, skipped" in result.output
    assert "ZOTERO_API_KEY: stored" in result.output
    assert "zot-value" not in result.output
    assert pushed == ["ZOTERO_API_KEY"]


def test_older_databases_gain_new_columns(tmp_path):
    from sqlalchemy import inspect, text

    from astroradar.db import LLMCall, init_db, make_engine, make_session_factory, session_scope

    engine = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        # The llm_calls table as it was before the cache columns existed.
        connection.execute(
            text(
                "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, stage VARCHAR(32), "
                "model VARCHAR(128), input_tokens INTEGER, output_tokens INTEGER, "
                "cost_usd FLOAT, cost_known BOOLEAN, created_at DATETIME)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO llm_calls (stage, model, input_tokens, output_tokens, cost_usd, "
                "cost_known) VALUES ('screen', 'm', 10, 5, 0.1, 1)"
            )
        )

    init_db(engine)
    init_db(engine)  # running it again changes nothing

    columns = {c["name"] for c in inspect(engine).get_columns("llm_calls")}
    assert {"cache_read_tokens", "cache_write_tokens"} <= columns
    with session_scope(make_session_factory(engine)) as session:
        old = session.get(LLMCall, 1)
        assert old.cache_read_tokens == 0 and old.cost_usd == 0.1
        session.add(LLMCall(stage="screen", model="m", cache_read_tokens=7))


def test_database_description_never_shows_credentials():
    from astroradar.db import describe_database

    shown = describe_database(
        "postgresql://reader:hunter2@db.example.org:5432/radar?password=alsosecret"
    )
    assert shown == "postgresql database 'radar' on db.example.org"
    assert "hunter2" not in shown and "alsosecret" not in shown and "reader" not in shown
    assert describe_database("sqlite:///data/astroradar.db") == "SQLite file data/astroradar.db"


def test_dotenv_fills_only_what_is_missing(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\nANTHROPIC_API_KEY=from-file\nexport ZOTERO_API_KEY='quoted value'\n"
        "EMPTY=\nnot a line\n"
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    monkeypatch.delenv("EMPTY", raising=False)

    added = keys.load_dotenv(str(env))

    import os

    assert added == ["ZOTERO_API_KEY"]
    assert os.environ["ANTHROPIC_API_KEY"] == "from-env"
    assert os.environ["ZOTERO_API_KEY"] == "quoted value"
    assert "EMPTY" not in os.environ
    assert keys.load_dotenv(str(tmp_path / "missing")) == []
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
