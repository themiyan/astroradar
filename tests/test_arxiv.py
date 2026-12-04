from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from astroradar.db import Announcement, Paper, session_scope
from astroradar.ingest.arxiv import (
    ArxivEntry,
    FeedError,
    detex,
    matches_categories,
    parse_identifier,
    parse_rss,
    store_entries,
)


def test_parse_rss_reads_every_item(rss_bytes):
    feed_date, entries = parse_rss(rss_bytes)

    assert feed_date == dt.date(2026, 12, 3)
    assert len(entries) == 6
    assert sorted(e.announce_type for e in entries) == [
        "cross",
        "cross",
        "new",
        "new",
        "replace",
        "replace-cross",
    ]
    assert all(e.announce_date == feed_date for e in entries)


def test_parse_rss_fields(rss_bytes):
    _, entries = parse_rss(rss_bytes)
    by_id = {e.arxiv_id: e for e in entries}

    icecube = by_id["2612.02514"]
    assert icecube.version == 1
    assert icecube.announce_type == "new"
    assert icecube.title.startswith("Search for fractionally charged particles")
    assert icecube.categories == ["astro-ph.HE", "hep-ex"]
    assert icecube.primary_category == "astro-ph.HE"
    assert icecube.authors, "authors should be parsed from dc:creator"
    # The abstract is the text after the marker, with the header removed.
    assert icecube.abstract.startswith("Free particles with a charge smaller")
    assert "Announce Type" not in icecube.abstract
    assert "\n" not in icecube.abstract

    replaced = by_id["2611.16633"]
    assert replaced.version == 2
    assert replaced.announce_type == "replace"


@pytest.mark.parametrize(
    ("guid", "expected"),
    [
        ("oai:arXiv.org:2612.02562v1", ("2612.02562", 1)),
        ("oai:arXiv.org:2611.37144v12", ("2611.37144", 12)),
        ("oai:arXiv.org:astro-ph/0601001v2", ("astro-ph/0601001", 2)),
        ("2612.02562", ("2612.02562", 1)),
    ],
)
def test_parse_identifier(guid, expected):
    assert parse_identifier(guid) == expected


def test_parse_rss_rejects_garbage():
    with pytest.raises(FeedError):
        parse_rss(b"this is not xml")
    with pytest.raises(FeedError):
        parse_rss(b"<rss><nochannel/></rss>")


def test_empty_feed_is_not_an_error():
    xml = b"<rss><channel><pubDate>Sat, 05 Dec 2026 00:00:00 -0500</pubDate></channel></rss>"
    feed_date, entries = parse_rss(xml)
    assert feed_date == dt.date(2026, 12, 5)
    assert entries == []


def test_store_entries_is_idempotent(rss_bytes, factory):
    _, entries = parse_rss(rss_bytes)

    with session_scope(factory) as session:
        first = store_entries(session, entries)
    with session_scope(factory) as session:
        second = store_entries(session, entries)

    assert first.new_papers == 6
    assert first.new_announcements == 6
    assert first.changed
    assert second.new_papers == 0
    assert second.new_announcements == 0
    assert second.updated_papers == 0
    assert not second.changed

    with session_scope(factory) as session:
        assert session.scalar(select(func.count()).select_from(Paper)) == 6
        assert session.scalar(select(func.count()).select_from(Announcement)) == 6


def test_new_version_updates_the_paper(factory):
    def entry(version: int, title: str, day: int, kind: str) -> ArxivEntry:
        return ArxivEntry(
            arxiv_id="2612.00001",
            version=version,
            title=title,
            abstract="An abstract.",
            authors=["A. Author"],
            categories=["astro-ph.GA"],
            announce_type=kind,
            announce_date=dt.date(2026, 12, day),
        )

    with session_scope(factory) as session:
        store_entries(session, [entry(1, "First title", 1, "new")])
    with session_scope(factory) as session:
        stats = store_entries(session, [entry(2, "Revised title", 8, "replace")])

    assert stats.new_papers == 0
    assert stats.updated_papers == 1
    assert stats.new_announcements == 1
    with session_scope(factory) as session:
        paper = session.get(Paper, "2612.00001")
        assert paper.title == "Revised title"
        assert paper.latest_version == 2
        assert paper.first_announced == dt.date(2026, 12, 1)
        assert paper.last_announced == dt.date(2026, 12, 8)


def test_matches_categories(rss_bytes):
    _, entries = parse_rss(rss_bytes)
    by_id = {e.arxiv_id: e for e in entries}

    assert matches_categories(by_id["2612.02768"], [])
    assert matches_categories(by_id["2612.02768"], ["astro-ph"])
    assert matches_categories(by_id["2612.02768"], ["astro-ph.GA"])
    assert not matches_categories(by_id["2612.02768"], ["astro-ph.EP"])
    # A bare archive name must not match a different archive that shares a prefix.
    assert not matches_categories(by_id["2612.02768"], ["astro"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"Jo\~ao Joaquim", "João Joaquim"),
        (r"Francisco Assun\c{c}\~ao", "Francisco Assunção"),
        (r"L\'ena Jlassi", "Léna Jlassi"),
        (r"J. H\"ubner", "J. Hübner"),
        (r"K. M{\o}ller", "K. Møller"),
        (r"Garc\'{\i}a", "García"),
        ("Plain Name", "Plain Name"),
    ],
)
def test_detex(raw, expected):
    assert detex(raw) == expected


def test_an_empty_feed_keeps_its_date_and_leaves_older_digests_alone(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from astroradar.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ASTRORADAR_CONFIG", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    output = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    empty = tmp_path / "empty.xml"
    empty.write_text(
        "<rss><channel><pubDate>Sat, 05 Dec 2026 00:00:00 -0500</pubDate></channel></rss>"
    )

    result = CliRunner().invoke(app, ["run", "--no-llm", "--feed-file", str(empty)])

    assert result.exit_code == 0, result.output
    assert "Nothing announced for 2026-12-05" in result.output
    assert output.read_text() == "changed=false\n"
    assert not (tmp_path / "digests").exists()
