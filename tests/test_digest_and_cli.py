from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from typer.testing import CliRunner

from astroradar.cli import app
from astroradar.db import session_scope
from astroradar.digest import build_digest, render_markdown, write_digest
from astroradar.ingest.arxiv import parse_rss, store_entries
from astroradar.llm.provider import LLMClient
from astroradar.screen import screen_date
from tests.conftest import fake_response

DATE = dt.date(2026, 12, 3)
FIXTURE = Path(__file__).parent / "fixtures" / "rss_sample.xml"


def _ingest(factory, rss_bytes):
    _, entries = parse_rss(rss_bytes)
    with session_scope(factory) as session:
        store_entries(session, entries)


def _tiered(**kwargs):
    """Assign a different tier to each of the four screenable fixture papers."""
    import re

    user = [m for m in kwargs["messages"] if m["role"] == "user"][0]["content"]
    plan = {
        "2612.02514": ("must_read", False),
        "2612.02768": ("skim", False),
        "2612.02615": ("archive", True),
        "2612.03606": ("archive", False),
    }
    results = [
        {"arxiv_id": i, "tier": plan[i][0], "discovery": plan[i][1], "reason": f"Because {i}."}
        for i in re.findall(r'<paper id="([^"]+)">', user)
    ]
    return fake_response({"results": results})


def test_unscreened_digest_lists_papers_and_flags_watchlist(config, factory, profile, rss_bytes):
    _ingest(factory, rss_bytes)
    with session_scope(factory) as session:
        digest = build_digest(session, config, DATE, profile=profile, note="No key.")

    assert digest.total_announced == 6
    assert len(digest.unscreened) == 4  # replacements are counted but not listed
    assert digest.unscreened[0].arxiv_id == "2612.02514"  # the watchlist match leads
    text = render_markdown(digest)
    assert "Not screened by a model." in text
    assert "> No key." in text
    assert "## Watchlist matches (not screened)" in text


def test_screened_digest_sections(config, factory, profile, rss_bytes):
    _ingest(factory, rss_bytes)
    screen_date(
        config, factory, LLMClient(config, factory, completion_fn=_tiered), DATE, profile=profile
    )
    with session_scope(factory) as session:
        digest = build_digest(session, config, DATE, profile=profile)

    assert [i.arxiv_id for i in digest.must_read] == ["2612.02514"]
    assert [i.arxiv_id for i in digest.discovery] == ["2612.02615"]
    assert [i.arxiv_id for i in digest.skim] == ["2612.02768"]
    assert digest.archived == 1
    assert digest.unscreened == []

    text = render_markdown(digest)
    assert "## Must-read" in text and "## Discovery watch" in text and "## Skim" in text
    assert "**Why:** Because 2612.02514." in text
    assert "https://arxiv.org/html/2612.02514v1" in text
    assert "1 must-read, 1 discovery, 1 skim, 1 archived." in text


def test_write_digest_outputs_markdown_and_json(config, factory, profile, rss_bytes, tmp_path):
    _ingest(factory, rss_bytes)
    with session_scope(factory) as session:
        digest = build_digest(session, config, DATE, profile=profile)

    md_path, json_path = write_digest(digest, tmp_path / "out")

    assert md_path.name == "2026-12-03.md"
    data = json.loads(json_path.read_text())
    assert data["announce_date"] == "2026-12-03"
    assert len(data["unscreened"]) == 4


def test_cli_run_without_a_model_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ASTRORADAR_CONFIG", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    output = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    runner = CliRunner()

    first = runner.invoke(app, ["run", "--no-llm", "--feed-file", str(FIXTURE)])
    assert first.exit_code == 0, first.output
    assert "6 new announcements" in first.output
    assert (tmp_path / "digests" / "2026-12-03.md").exists()
    assert "changed=true" in output.read_text()

    output.write_text("")
    second = runner.invoke(app, ["run", "--no-llm", "--feed-file", str(FIXTURE)])
    assert second.exit_code == 0, second.output
    assert "0 new announcements" in second.output
    assert "changed=false" in output.read_text()

    status = runner.invoke(app, ["status"])
    assert "Papers: 6." in status.output


def test_overflow_discoveries_with_a_watchlist_match_are_not_hidden(config, factory, rss_bytes):
    from astroradar.config import Profile, Watchlist
    from astroradar.db import Screening

    _ingest(factory, rss_bytes)
    config.screening.discovery_max = 0
    config.screening.skim_max = 1
    with session_scope(factory) as session:
        for arxiv_id, discovery, hits in (
            ("2612.02768", False, []),
            ("2612.02514", True, ["IceCube"]),
        ):
            session.add(
                Screening(
                    arxiv_id=arxiv_id, announce_date=DATE, tier="skim", model_tier="skim",
                    discovery=discovery, reason="r", watch_hits=hits, model="m",
                    prompt_version="screen-v1",
                )
            )
    profile = Profile(watchlist=Watchlist(terms=["IceCube"]))

    with session_scope(factory) as session:
        digest = build_digest(session, config, DATE, profile=profile)

    assert [i.arxiv_id for i in digest.skim] == ["2612.02514"]
    assert digest.skim_hidden == 1
