from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from astroradar import fulltext
from astroradar.db import Paper, PaperText, session_scope, utcnow
from astroradar.fulltext import ensure_text, extract

FIXTURE = Path(__file__).parent / "fixtures" / "paper_sample.html"
URL = "https://arxiv.org/html/2612.00001v2"
ID = "2612.00001"


def sample_html(filler: int = 0) -> str:
    return FIXTURE.read_text().replace("FILLER", "Detail. " * filler)


def add_paper(factory, version: int = 2) -> None:
    with session_scope(factory) as session:
        session.add(
            Paper(
                arxiv_id=ID,
                latest_version=version,
                title="A test paper about faint galaxies",
                abstract="We measure the stellar mass of a lensed galaxy.",
                authors=["An Author"],
                primary_category="astro-ph.GA",
                categories=["astro-ph.GA"],
                first_announced=dt.date(2026, 12, 1),
                last_announced=dt.date(2026, 12, 1),
            )
        )


def test_extract_keeps_the_paper_and_nothing_else():
    text = extract(sample_html(), URL).text
    assert "A test paper about faint galaxies" in text
    assert "## 1 Introduction" in text
    assert "We measure the stellar mass" in text
    assert "Figure 1: The lens model" in text
    assert "Mass | 8.9" in text
    for unwanted in ("Navigation", "An Author", "must not be read", "notThePaper", "color: red"):
        assert unwanted not in text


def test_formulae_become_their_tex_source():
    text = extract(sample_html(), URL).text
    assert r"$z=9.31\pm 0.02$" in text
    # The MathML that spells the same formula out again is dropped.
    assert "z=9.31\n" not in text and "<mi>" not in text


def test_figures_have_labels_captions_and_absolute_image_urls():
    figures = extract(sample_html(), URL).figures
    assert [f.label for f in figures] == ["Figure 1", "Figure 2"]
    assert figures[0].caption == "The lens model, with the critical curve in red."
    assert figures[0].images == ["https://arxiv.org/html/2612.00001v2/x1.png"]
    # Panels of one figure are gathered under their parent's caption.
    assert figures[1].images == [
        "https://arxiv.org/html/2612.00001v2/x2.png",
        "https://arxiv.org/html/2612.00001v2/x3.png",
    ]


def test_a_table_without_an_image_is_text_only():
    assert all(not f.label.startswith("Table") for f in extract(sample_html(), URL).figures)


def test_ensure_text_stores_the_full_text_once(factory):
    add_paper(factory)
    calls: list[tuple[str, int]] = []

    def fetcher(arxiv_id, version):
        calls.append((arxiv_id, version))
        return sample_html(filler=400), URL

    with session_scope(factory) as session:
        stored = ensure_text(session, ID, fetcher=fetcher)
        assert stored.source == "html" and stored.version == 2 and not stored.truncated
        assert len(stored.figures) == 2
    with session_scope(factory) as session:
        ensure_text(session, ID, fetcher=fetcher)
        assert session.query(PaperText).count() == 1
    assert calls == [(ID, 2)]


def test_a_new_version_is_fetched_again(factory):
    add_paper(factory)
    calls: list[int] = []

    def fetcher(arxiv_id, version):
        calls.append(version)
        return sample_html(filler=400), URL

    with session_scope(factory) as session:
        ensure_text(session, ID, fetcher=fetcher)
        session.get(Paper, ID).latest_version = 3
    with session_scope(factory) as session:
        assert ensure_text(session, ID, fetcher=fetcher).version == 3
    assert calls == [2, 3]


def test_no_html_falls_back_to_the_abstract_and_says_so(factory):
    add_paper(factory)
    calls: list[int] = []

    def fetcher(arxiv_id, version):
        calls.append(version)
        return None

    with session_scope(factory) as session:
        stored = ensure_text(session, ID, fetcher=fetcher)
        assert stored.source == "abstract"
        assert stored.text.startswith("A test paper about faint galaxies")
        assert stored.figures == []
    # A recent miss is not retried on every click...
    with session_scope(factory) as session:
        ensure_text(session, ID, fetcher=fetcher)
    assert calls == [2]
    # ...but it is looked for again later, since the HTML can appear after the abstract.
    with session_scope(factory) as session:
        session.get(PaperText, ID).fetched_at = utcnow() - dt.timedelta(hours=7)
    with session_scope(factory) as session:
        ensure_text(session, ID, fetcher=lambda *_: (sample_html(filler=400), URL))
        assert session.get(PaperText, ID).source == "html"


def test_a_page_with_almost_no_text_is_not_called_full_text(factory):
    add_paper(factory)
    with session_scope(factory) as session:
        stored = ensure_text(session, ID, fetcher=lambda *_: (sample_html(), URL))
        assert stored.source == "abstract"


def test_long_papers_are_cut_and_flagged(factory):
    add_paper(factory)
    with session_scope(factory) as session:
        stored = ensure_text(
            session, ID, max_chars=2500, fetcher=lambda *_: (sample_html(filler=400), URL)
        )
        assert stored.truncated and len(stored.text) == 2500


def test_unknown_paper_raises(factory):
    with session_scope(factory) as session, pytest.raises(KeyError):
        ensure_text(session, "2612.99999", fetcher=lambda *_: None)


def test_requests_to_arxiv_are_spaced(monkeypatch):
    clock = {"now": 100.0}
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(fulltext.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(fulltext.time, "sleep", sleep)
    monkeypatch.setattr(fulltext, "_last_request", 0.0)
    fulltext._wait_for_turn()
    fulltext._wait_for_turn()
    clock["now"] += 10
    fulltext._wait_for_turn()
    assert slept == [pytest.approx(3.0)]


def test_only_images_served_by_arxiv_are_kept():
    hostile = sample_html().replace(
        '<img src="2612.00001v2/x1.png" alt="Refer to caption" class="ltx_graphics">',
        '<img src="javascript:alert(1)"><img src="https://tracker.example/pixel.png">'
        '<img src="http://arxiv.org/html/plain.png"><img src="//elsewhere.example/a.png">'
        '<img src="https://arxiv.org@elsewhere.example/a.png">'
        '<img src="data:image/png;base64,AAAA">'
        '<img src="/html/2612.00001v2/ok.png">',
    )
    figures = extract(hostile, URL).figures
    assert figures[0].images == ["https://arxiv.org/html/2612.00001v2/ok.png"]
    assert all(
        src.startswith("https://arxiv.org/") for figure in figures for src in figure.images
    )
