"""Full text and figures of a paper, from arXiv's HTML rendering.

arXiv publishes an HTML version of most papers submitted as TeX. It keeps the
section structure, the table contents and the figure captions, which a PDF
does not, so it is the preferred source. When it is missing the abstract is
used instead and the result says so: nothing downstream may claim to have read
more than was actually obtained.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from astroradar import __version__
from astroradar.db import Paper, PaperText, utcnow
from astroradar.net import CERTIFICATE_HELP, describe_error, is_certificate_error

HTML_URL = "https://arxiv.org/html/{arxiv_id}v{version}"
USER_AGENT = f"astroradar/{__version__} (+https://github.com/themiyan/astroradar)"
# How long an abstract-only result stands before the full text is looked for again.
RETRY_AFTER = dt.timedelta(hours=6)
# Figures are shown only from this host. The app's content policy names it too.
IMAGE_HOST = "arxiv.org"
# arXiv asks for no more than one request every three seconds.
MIN_INTERVAL = 3.0
_pace = threading.Lock()
_last_request = 0.0


def _wait_for_turn() -> None:
    """Space requests to arXiv, however quickly papers are opened in the app."""
    global _last_request
    with _pace:
        pause = _last_request + MIN_INTERVAL - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        _last_request = time.monotonic()

_BLOCKS = {"p", "div", "section", "figure", "figcaption", "li", "tr", "table", "blockquote", "dl"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_VOID = {"img", "br", "hr", "meta", "link", "input", "source", "wbr", "col", "area", "base"}
# Parts of the page that are not the paper's argument.
_SKIP_CLASSES = {
    "ltx_bibliography",
    "ltx_authors",
    "ltx_page_navbar",
    "ltx_pagination",
    "ltx_toclist",
    "ltx_page_logo",
    "ltx_dates",
}
_SKIP_TAGS = {"script", "style", "nav", "button", "svg"}


class FullTextError(RuntimeError):
    """The full text could not be fetched for a reason worth showing."""


class Figure(BaseModel):
    label: str = ""
    caption: str = ""
    images: list[str] = Field(default_factory=list)


class Extracted(BaseModel):
    text: str
    figures: list[Figure] = Field(default_factory=list)


def _image_url(base_url: str, src: str) -> str | None:
    """The absolute address of a figure, or None unless arXiv itself serves it.

    The page is untrusted: an image may point anywhere, or carry a script URL.
    Only addresses on the allowed host are ever handed to the browser.
    """
    url = urljoin(base_url, src.strip())
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != IMAGE_HOST or parts.username:
        return None
    return url


class _Extractor(HTMLParser):
    """Turns LaTeXML's HTML into plain text with headings, and lists the figures."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.figures: list[Figure] = []
        self._stack: list[tuple[str, bool, bool]] = []  # (tag, starts_skip, is_figure)
        self._skip_depth = 0
        self._in_article = 0
        self._open_figures: list[Figure] = []
        self._caption_depth = 0
        self._caption_parts: list[str] = []

    # -- helpers --------------------------------------------------------------

    def _emit(self, text: str) -> None:
        if self._skip_depth or not self._in_article:
            return
        self.parts.append(text)
        if self._caption_depth:
            self._caption_parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        classes = set(attr.get("class", "").split())

        if tag == "math":
            # The TeX source of a formula is far more compact than its MathML.
            self._emit(f"${attr.get('alttext', '')}$")
        if tag == "img":
            if self._open_figures and not self._skip_depth and attr.get("src"):
                url = _image_url(self.base_url, attr["src"])
                if url:
                    self._open_figures[-1].images.append(url)
            return
        if tag in _VOID:
            if tag == "br":
                self._emit("\n")
            return

        starts_skip = tag == "math" or tag in _SKIP_TAGS or bool(classes & _SKIP_CLASSES)
        is_figure = tag == "figure" and not self._skip_depth and bool(self._in_article)
        if tag == "article":
            self._in_article += 1
        if is_figure:
            self._open_figures.append(Figure())
        if tag in _HEADINGS:
            self._emit("\n\n" + "#" * min(int(tag[1]), 4) + " ")
        elif tag in _BLOCKS:
            self._emit("\n")
        elif tag in ("td", "th"):
            self._emit(" | ")
        if tag == "figcaption" and self._open_figures and not self._skip_depth:
            self._caption_depth += 1
            self._caption_parts = []
        if starts_skip:
            self._skip_depth += 1
        self._stack.append((tag, starts_skip, is_figure))

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        # Close back to the matching open tag, tolerating unclosed elements.
        while self._stack:
            open_tag, starts_skip, is_figure = self._stack.pop()
            if starts_skip:
                self._skip_depth -= 1
            if open_tag == "figcaption" and self._caption_depth:
                self._caption_depth -= 1
                if self._open_figures:
                    self._set_caption(self._open_figures[-1], "".join(self._caption_parts))
            if is_figure:
                self._close_figure()
            if open_tag == "article":
                self._in_article -= 1
            if open_tag in _HEADINGS or open_tag in _BLOCKS:
                self._emit("\n")
            if open_tag == tag:
                break

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def _set_caption(self, figure: Figure, raw: str) -> None:
        caption = re.sub(r"\s+", " ", raw).strip()
        match = re.match(r"((?:Figure|Fig\.|Table)\s+[\w.]+)\s*[:.]?\s*(.*)", caption)
        if match:
            figure.label, figure.caption = match.group(1), match.group(2)
        else:
            figure.caption = caption

    def _close_figure(self) -> None:
        figure = self._open_figures.pop()
        if self._open_figures and not figure.caption:
            # A panel of a larger figure: its images belong to the parent.
            self._open_figures[-1].images.extend(figure.images)
        elif figure.images:
            self.figures.append(figure)


def extract(html: str, base_url: str) -> Extracted:
    """Readable text and the figure list from one arXiv HTML page."""
    parser = _Extractor(base_url)
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return Extracted(text=text, figures=parser.figures)


def fetch_html(
    arxiv_id: str, version: int, *, client: httpx.Client | None = None
) -> tuple[str, str] | None:
    """Download the HTML rendering. Returns (html, url), or None if there is none."""
    url = HTML_URL.format(arxiv_id=arxiv_id, version=version)
    owns = client is None
    client = client or httpx.Client(
        timeout=60.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    )
    try:
        for attempt in range(3):
            _wait_for_turn()
            try:
                response = client.get(url)
            except httpx.HTTPError as exc:
                if is_certificate_error(exc):
                    raise FullTextError(CERTIFICATE_HELP) from None
                if attempt == 2:
                    raise FullTextError(f"Could not reach arXiv. {describe_error(exc)}") from None
                time.sleep(3 * (attempt + 1))
                continue
            if response.status_code == 200 and "<article" in response.text:
                return response.text, str(response.url)
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            return None  # no HTML rendering for this paper
        return None
    finally:
        if owns:
            client.close()


def ensure_text(
    session: Session,
    arxiv_id: str,
    *,
    max_chars: int = 300_000,
    fetcher=fetch_html,
) -> PaperText:
    """The stored text of a paper's latest version, fetching it when needed."""
    paper = session.get(Paper, arxiv_id)
    if paper is None:
        raise KeyError(arxiv_id)
    stored = session.get(PaperText, arxiv_id)
    if stored is not None and stored.version == paper.latest_version:
        fresh = utcnow() - stored.fetched_at < RETRY_AFTER
        if stored.source == "html" or fresh:
            return stored

    fetched = fetcher(arxiv_id, paper.latest_version)
    if fetched is not None:
        html, url = fetched
        extracted = extract(html, url)
    else:
        extracted = None

    if extracted is not None and len(extracted.text) > 2000:
        source, text = "html", extracted.text
        figures = [f.model_dump() for f in extracted.figures]
    else:
        source, text, figures = "abstract", f"{paper.title}\n\n{paper.abstract}", []
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]

    if stored is None:
        stored = PaperText(arxiv_id=arxiv_id)
        session.add(stored)
    stored.version = paper.latest_version
    stored.source = source
    stored.text = text
    stored.figures = figures
    stored.truncated = truncated
    stored.fetched_at = utcnow()
    session.flush()
    return stored
