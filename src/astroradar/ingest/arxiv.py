"""arXiv ingestion from the official RSS feeds.

Everything here is deterministic. No model ever creates or edits an
identifier: arXiv IDs, versions, categories and announcement types come only
from the feed.

Feed format (rss.arxiv.org), one ``<item>`` per announced paper::

    <guid isPermaLink="false">oai:arXiv.org:2612.02562v1</guid>
    <description>arXiv:2612.02562v1 Announce Type: new \\nAbstract: ...</description>
    <category>astro-ph.GA</category>            (primary first, then cross-lists)
    <arxiv:announce_type>new</arxiv:announce_type>
    <dc:creator>First Author, Second Author</dc:creator>
"""

from __future__ import annotations

import datetime as dt
import re
import time
import unicodedata
from email.utils import parsedate_to_datetime

import httpx
from defusedxml import ElementTree
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from astroradar import __version__
from astroradar.db import Announcement, Paper
from astroradar.net import CERTIFICATE_HELP, is_certificate_error

FEED_URL = "https://rss.arxiv.org/rss/{feed}"
USER_AGENT = f"astroradar/{__version__} (+https://github.com/themiyan/astroradar)"
ANNOUNCE_TYPES = ("new", "cross", "replace", "replace-cross")

_NS = {
    "arxiv": "http://arxiv.org/schemas/atom",
    "dc": "http://purl.org/dc/elements/1.1/",
}
_GUID = re.compile(r"^(?:oai:arXiv\.org:)?(?P<id>.+?)(?:v(?P<version>\d+))?$")
_ANNOUNCE = re.compile(r"Announce Type:\s*([a-z-]+)")
_WHITESPACE = re.compile(r"\s+")


class FeedError(RuntimeError):
    """The feed could not be fetched or understood."""


class ArxivEntry(BaseModel):
    arxiv_id: str
    version: int = 1
    title: str
    abstract: str
    authors: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    announce_type: str
    announce_date: dt.date
    license: str | None = None

    @property
    def primary_category(self) -> str:
        return self.categories[0] if self.categories else ""


class IngestStats(BaseModel):
    # The date of the newest stored announcement, and the date the feed itself
    # carries. They differ when a feed is empty or nothing in it was kept.
    announce_date: dt.date | None = None
    feed_date: dt.date | None = None
    in_feed: int = 0
    kept: int = 0
    new_papers: int = 0
    updated_papers: int = 0
    new_announcements: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return self.new_announcements > 0


def _clean(text: str | None) -> str:
    return _WHITESPACE.sub(" ", text or "").strip()


# TeX accent commands and the Unicode combining mark each one stands for.
_ACCENTS = {
    "'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308", "~": "\u0303",
    "=": "\u0304", ".": "\u0307", "c": "\u0327", "v": "\u030c", "u": "\u0306",
    "H": "\u030b", "k": "\u0328", "r": "\u030a",
}
_LETTERS = {
    "ss": "ß", "o": "ø", "O": "Ø", "l": "ł", "L": "Ł", "aa": "å", "AA": "Å",
    "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "i": "ı", "j": "ȷ",
}
_ACCENT = re.compile(r"""\\(['`^"~=.]|[cvuHkr](?![A-Za-z]))\s*\{?\\?([A-Za-z])\}?""")
_LETTER = re.compile(r"\\(ss|aa|AA|ae|AE|oe|OE|o|O|l|L|i|j)(?![A-Za-z])\s?")


def detex(text: str) -> str:
    """Turn TeX accents in names into Unicode: ``Jo\\~ao`` becomes ``João``."""
    if "\\" not in text and "{" not in text:
        return text
    text = _ACCENT.sub(lambda m: m.group(2) + _ACCENTS[m.group(1)], text)
    text = _LETTER.sub(lambda m: _LETTERS[m.group(1)], text)
    text = text.replace("{", "").replace("}", "")
    return unicodedata.normalize("NFC", text)


def parse_identifier(guid: str) -> tuple[str, int]:
    """Split ``oai:arXiv.org:2612.02562v1`` into (``2612.02562``, 1)."""
    match = _GUID.match(guid.strip())
    if not match or not match.group("id"):
        raise FeedError(f"Unrecognised arXiv identifier: {guid!r}")
    return match.group("id"), int(match.group("version") or 1)


def _split_description(description: str) -> tuple[str | None, str]:
    """Return (announce type, abstract) from an item description."""
    announce = _ANNOUNCE.search(description)
    _, marker, abstract = description.partition("Abstract:")
    return (announce.group(1) if announce else None, _clean(abstract if marker else description))


def parse_rss(xml: bytes | str) -> tuple[dt.date | None, list[ArxivEntry]]:
    """Parse one arXiv RSS document into its announcement date and entries.

    The date is the feed's own publication date (US Eastern), so that a run
    late in the day elsewhere in the world still files papers under the
    announcement they belong to.
    """
    try:
        root = ElementTree.fromstring(xml)
    except Exception as exc:  # defusedxml raises several unrelated types
        raise FeedError(f"Feed is not valid XML: {exc}") from exc

    channel = root.find("channel")
    if channel is None:
        raise FeedError("Feed has no <channel> element")

    feed_date: dt.date | None = None
    pub = channel.findtext("pubDate")
    if pub:
        feed_date = parsedate_to_datetime(pub).date()

    entries: dict[tuple[str, str], ArxivEntry] = {}
    for item in channel.findall("item"):
        guid = item.findtext("guid") or ""
        arxiv_id, version = parse_identifier(guid)

        described_type, abstract = _split_description(item.findtext("description") or "")
        announce_type = _clean(item.findtext("arxiv:announce_type", namespaces=_NS)) or (
            described_type or ""
        )
        if announce_type not in ANNOUNCE_TYPES:
            raise FeedError(f"{arxiv_id}: unknown announce type {announce_type!r}")

        item_pub = item.findtext("pubDate")
        item_date = parsedate_to_datetime(item_pub).date() if item_pub else feed_date
        if item_date is None:
            raise FeedError(f"{arxiv_id}: no publication date on the item or the feed")

        creators = _clean(item.findtext("dc:creator", namespaces=_NS))
        entry = ArxivEntry(
            arxiv_id=arxiv_id,
            version=version,
            title=_clean(item.findtext("title")),
            abstract=abstract,
            authors=[detex(name.strip()) for name in creators.split(", ") if name.strip()],
            categories=[_clean(c.text) for c in item.findall("category") if _clean(c.text)],
            announce_type=announce_type,
            announce_date=item_date,
            license=_clean(item.findtext("dc:rights", namespaces=_NS)) or None,
        )
        entries.setdefault((entry.arxiv_id, entry.announce_type), entry)

    return feed_date, list(entries.values())


def fetch_feed(feed: str, *, client: httpx.Client | None = None, attempts: int = 4) -> bytes:
    """Download one feed, backing off politely on transient failures."""
    owns_client = client is None
    client = client or httpx.Client(
        timeout=60.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    )
    url = FEED_URL.format(feed=feed)
    try:
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response = client.get(url)
                if response.status_code == 200:
                    return response.content
                last_error = FeedError(f"{url} returned HTTP {response.status_code}")
                if response.status_code not in (429, 500, 502, 503, 504):
                    break
            except httpx.HTTPError as exc:
                if is_certificate_error(exc):
                    raise FeedError(CERTIFICATE_HELP) from None  # retrying cannot help
                last_error = exc
            if attempt < attempts - 1:
                time.sleep(5 * 2**attempt)
        raise FeedError(f"Could not fetch {url}: {last_error}")
    finally:
        if owns_client:
            client.close()


def matches_categories(entry: ArxivEntry, wanted: list[str]) -> bool:
    """True if the entry has a wanted category. ``astro-ph`` matches ``astro-ph.GA``."""
    if not wanted:
        return True
    for category in entry.categories:
        for want in wanted:
            if category == want or category.startswith(want + "."):
                return True
    return False


def store_entries(
    session: Session, entries: list[ArxivEntry], *, source: str = "rss"
) -> IngestStats:
    """Upsert papers and record announcements. Safe to run repeatedly."""
    stats = IngestStats(kept=len(entries))
    for entry in entries:
        stats.announce_date = max(stats.announce_date or entry.announce_date, entry.announce_date)
        stats.by_type[entry.announce_type] = stats.by_type.get(entry.announce_type, 0) + 1

        paper = session.get(Paper, entry.arxiv_id)
        if paper is None:
            session.add(
                Paper(
                    arxiv_id=entry.arxiv_id,
                    title=entry.title,
                    abstract=entry.abstract,
                    authors=entry.authors,
                    primary_category=entry.primary_category,
                    categories=entry.categories,
                    latest_version=entry.version,
                    license=entry.license,
                    first_announced=entry.announce_date,
                    last_announced=entry.announce_date,
                )
            )
            stats.new_papers += 1
        elif entry.version > paper.latest_version or (
            entry.version == paper.latest_version
            and (paper.title, paper.abstract) != (entry.title, entry.abstract)
        ):
            paper.title = entry.title
            paper.abstract = entry.abstract
            paper.authors = entry.authors
            paper.categories = entry.categories
            paper.primary_category = entry.primary_category
            paper.latest_version = entry.version
            paper.license = entry.license
            paper.last_announced = max(paper.last_announced, entry.announce_date)
            stats.updated_papers += 1
        else:
            paper.last_announced = max(paper.last_announced, entry.announce_date)

        seen = session.scalar(
            select(Announcement.id).where(
                Announcement.arxiv_id == entry.arxiv_id,
                Announcement.announce_date == entry.announce_date,
                Announcement.announce_type == entry.announce_type,
            )
        )
        if seen is None:
            session.add(
                Announcement(
                    arxiv_id=entry.arxiv_id,
                    announce_date=entry.announce_date,
                    announce_type=entry.announce_type,
                    version=entry.version,
                    source=source,
                )
            )
            stats.new_announcements += 1
        session.flush()
    return stats


def ingest_feeds(
    session: Session,
    feeds: list[str],
    *,
    categories: list[str] | None = None,
    client: httpx.Client | None = None,
) -> IngestStats:
    """Fetch every configured feed and store what it announces."""
    merged: dict[tuple[str, str], ArxivEntry] = {}
    in_feed = 0
    feed_date: dt.date | None = None
    for index, feed in enumerate(feeds):
        if index:
            time.sleep(3)  # arXiv asks for at most one request every three seconds
        published, entries = parse_rss(fetch_feed(feed, client=client))
        if published and (feed_date is None or published > feed_date):
            feed_date = published
        in_feed += len(entries)
        for entry in entries:
            if matches_categories(entry, categories or []):
                merged.setdefault((entry.arxiv_id, entry.announce_type), entry)
    stats = store_entries(session, list(merged.values()))
    stats.in_feed = in_feed
    stats.feed_date = feed_date
    return stats
