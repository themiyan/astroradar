"""Read-only access to a Zotero library.

Zotero plays two roles for AstroRadar: it is the record of what the reader
chose to keep (a signal of taste), and later the place saved papers are sent.
This module only reads. It issues GET requests and nothing else.

The numeric user id is looked up from the API key itself, so the key is the
only thing a user has to provide.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
from pydantic import BaseModel, Field

from astroradar import __version__
from astroradar.net import CERTIFICATE_HELP, describe_error, is_certificate_error

API_BASE = "https://api.zotero.org"
PAGE_SIZE = 100
# The longest pause this client will sit through when Zotero asks for one.
MAX_WAIT_SECONDS = 600
# Child records and free-standing files are not papers.
SKIPPED_TYPES = {"attachment", "note", "annotation"}

_ARXIV = re.compile(
    r"arxiv(?:\.org)?[:/.\s]*(?:abs/|pdf/)?\s*"
    r"((?:\d{4}\.\d{4,5})|(?:[a-z-]+(?:\.[a-z]{2})?/\d{7}))",
    re.IGNORECASE,
)


class ZoteroError(RuntimeError):
    """The Zotero API could not be reached or refused the request."""


class ZoteroNotFound(ZoteroError):
    """The requested path does not exist."""


class KeyInfo(BaseModel):
    user_id: int
    username: str = ""
    can_write: bool = False


class Collection(BaseModel):
    key: str
    name: str
    parent: str | None = None


class Item(BaseModel):
    key: str
    item_type: str
    title: str = ""
    creators: list[str] = Field(default_factory=list)
    year: str | None = None
    date_added: dt.datetime | None = None
    collections: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    arxiv_id: str | None = None
    doi: str | None = None
    abstract: str = ""


class LibrarySurvey(BaseModel):
    """A snapshot of a library's structure. Holds no notes, files or keys."""

    user_id: int
    username: str = ""
    key_can_write: bool = False
    fetched_at: dt.datetime
    collections: list[Collection] = Field(default_factory=list)
    items: list[Item] = Field(default_factory=list)


def extract_arxiv_id(*fields: str | None) -> str | None:
    """Find an arXiv identifier in the fields where Zotero tends to keep one.

    Only text that mentions arXiv is searched, so a DOI or page range that
    happens to look like an identifier is not mistaken for one.
    """
    for field in fields:
        if not field:
            continue
        match = _ARXIV.search(field)
        if match:
            return match.group(1)
    return None


def _creator_name(creator: dict[str, Any]) -> str:
    if creator.get("name"):
        return str(creator["name"]).strip()
    return " ".join(p for p in (creator.get("firstName"), creator.get("lastName")) if p).strip()


def _parse_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_item(raw: dict[str, Any], *, abstract_chars: int = 1000) -> Item | None:
    """Convert one API record. Returns None for attachments and notes."""
    data = raw.get("data", {})
    item_type = data.get("itemType", "")
    if item_type in SKIPPED_TYPES:
        return None
    parsed_date = (raw.get("meta") or {}).get("parsedDate") or data.get("date") or ""
    year = re.search(r"\b(1[89]|20)\d{2}\b", parsed_date)
    abstract = re.sub(r"\s+", " ", data.get("abstractNote") or "").strip()
    return Item(
        key=data.get("key") or raw.get("key", ""),
        item_type=item_type,
        title=re.sub(r"\s+", " ", data.get("title") or "").strip(),
        creators=[n for n in (_creator_name(c) for c in data.get("creators") or []) if n],
        year=year.group(0) if year else None,
        date_added=_parse_time(data.get("dateAdded")),
        collections=list(data.get("collections") or []),
        tags=[t["tag"] for t in data.get("tags") or [] if t.get("tag")],
        arxiv_id=extract_arxiv_id(
            data.get("archiveID"),
            data.get("url"),
            data.get("DOI"),
            data.get("extra"),
            data.get("reportNumber"),
            data.get("number"),
        ),
        doi=(data.get("DOI") or "").strip() or None,
        abstract=abstract[:abstract_chars] if abstract_chars > 0 else "",
    )


class ZoteroClient:
    def __init__(
        self,
        api_key: str,
        *,
        user_id: int | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise ZoteroError("A Zotero API key is required")
        self._client = client or httpx.Client(timeout=60.0)
        self._headers = {
            "Zotero-API-Key": api_key,
            "Zotero-API-Version": "3",
            "User-Agent": f"astroradar/{__version__}",
        }
        self._user_id = user_id
        self._sleep = sleep

    def _get(
        self, path: str, params: dict[str, Any] | None = None, *, label: str | None = None
    ) -> httpx.Response:
        """GET with the backoff Zotero asks for. This client never writes.

        ``label`` replaces the path in error messages, for the one path that
        contains the key itself.
        """
        url = f"{API_BASE}{path}"
        path = label or path
        last = ""
        attempts = 4
        for attempt in range(attempts):
            try:
                response = self._client.get(url, params=params, headers=self._headers)
            except httpx.HTTPError as exc:
                if is_certificate_error(exc):
                    raise ZoteroError(CERTIFICATE_HELP) from None  # retrying cannot help
                last = describe_error(exc, self._headers["Zotero-API-Key"])
                if attempt < attempts - 1:
                    self._sleep(2.0 * (attempt + 1))
                continue
            if response.status_code == 200:
                backoff = response.headers.get("Backoff")
                if backoff:
                    self._wait(float(backoff))
                return response
            if response.status_code in (429, 503):
                self._wait(float(response.headers.get("Retry-After") or 5 * (attempt + 1)))
                last = f"HTTP {response.status_code}"
                continue
            if response.status_code == 403:
                raise ZoteroError(
                    "Zotero refused the key (403). Check that it can read the library."
                )
            if response.status_code == 404:
                raise ZoteroNotFound(f"Zotero has nothing at {path}")
            raise ZoteroError(f"Zotero returned HTTP {response.status_code} for {path}")
        raise ZoteroError(f"Could not reach Zotero for {path}. {last}")

    def _wait(self, seconds: float) -> None:
        """Pause for as long as Zotero asks. Give up if that is unreasonably long."""
        if seconds > MAX_WAIT_SECONDS:
            raise ZoteroError(
                f"Zotero asked for a pause of {seconds:.0f} seconds. Try again later."
            )
        self._sleep(seconds)

    def key_info(self) -> KeyInfo:
        try:
            data = self._get("/keys/current").json()
        except ZoteroNotFound:
            # The documented form carries the key in the path.
            key = self._headers["Zotero-API-Key"]
            data = self._get(f"/keys/{key}", label="/keys/<key>").json()
        user_access = (data.get("access") or {}).get("user") or {}
        info = KeyInfo(
            user_id=int(data["userID"]),
            username=data.get("username") or "",
            can_write=bool(user_access.get("write")),
        )
        self._user_id = info.user_id
        return info

    @property
    def user_id(self) -> int:
        if self._user_id is None:
            self.key_info()
        assert self._user_id is not None
        return self._user_id

    def _paged(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        on_page: Callable[[int, int], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        start = 0
        while True:
            page_params = {"format": "json", "limit": PAGE_SIZE, "start": start, **(params or {})}
            response = self._get(path, page_params)
            rows = response.json()
            yield from rows
            start += len(rows)
            total = int(response.headers.get("Total-Results") or 0)
            if on_page is not None:
                on_page(start, total)
            if not rows:
                return
            if total:
                if start >= total:
                    return
            elif len(rows) < PAGE_SIZE:
                return

    def collections(self) -> list[Collection]:
        found = []
        for raw in self._paged(f"/users/{self.user_id}/collections"):
            data = raw.get("data", {})
            found.append(
                Collection(
                    key=data.get("key") or raw.get("key", ""),
                    name=data.get("name") or "",
                    parent=data.get("parentCollection") or None,
                )
            )
        return found

    def items(
        self,
        *,
        abstract_chars: int = 1000,
        progress: Callable[[str], None] | None = None,
    ) -> list[Item]:
        """Top-level bibliographic items, oldest additions first."""
        params = {"sort": "dateAdded", "direction": "asc"}

        def report(done: int, total: int) -> None:
            if progress is not None:
                progress(f"  items: {done:,}" + (f" of {total:,}" if total else ""))

        items = []
        for raw in self._paged(f"/users/{self.user_id}/items/top", params, on_page=report):
            item = parse_item(raw, abstract_chars=abstract_chars)
            if item is not None:
                items.append(item)
        return items

    def survey(
        self,
        *,
        abstract_chars: int = 1000,
        progress: Callable[[str], None] | None = None,
    ) -> LibrarySurvey:
        info = self.key_info()
        collections = self.collections()
        if progress is not None:
            progress(f"  collections: {len(collections)}")
        return LibrarySurvey(
            user_id=info.user_id,
            username=info.username,
            key_can_write=info.can_write,
            fetched_at=dt.datetime.now(dt.UTC),
            collections=collections,
            items=self.items(abstract_chars=abstract_chars, progress=progress),
        )


def summarise(survey: LibrarySurvey) -> list[str]:
    """Plain-text lines describing the library, for the terminal."""
    items = survey.items
    lines = [
        f"Zotero library of {survey.username or 'user'} (id {survey.user_id}). This key "
        + ("can write, but AstroRadar only reads." if survey.key_can_write else "is read-only.")
    ]
    if not items:
        return lines + ["No items found."]

    def share(n: int) -> str:
        return f"{n} ({100 * n // len(items)}%)"

    added = sorted(i.date_added for i in items if i.date_added)
    span = f"{added[0]:%b %Y} to {added[-1]:%b %Y}" if added else "unknown dates"
    lines.append(
        f"{len(items)} items, added {span}. "
        f"With abstract: {share(sum(bool(i.abstract) for i in items))}. "
        f"With arXiv id: {share(sum(bool(i.arxiv_id) for i in items))}. "
        f"With DOI: {share(sum(bool(i.doi) for i in items))}."
    )

    counts: dict[str, int] = {}
    newest: dict[str, dt.datetime] = {}
    for item in items:
        for key in item.collections:
            counts[key] = counts.get(key, 0) + 1
            if item.date_added and (key not in newest or item.date_added > newest[key]):
                newest[key] = item.date_added
    children: dict[str | None, list[Collection]] = {}
    known = {c.key for c in survey.collections}
    for collection in survey.collections:
        parent = collection.parent if collection.parent in known else None
        children.setdefault(parent, []).append(collection)

    lines.append(f"Collections ({len(survey.collections)}), with items and the latest addition:")

    def walk(parent: str | None, depth: int) -> None:
        for collection in sorted(children.get(parent, []), key=lambda c: c.name.casefold()):
            last = f"{newest[collection.key]:%b %Y}" if collection.key in newest else "-"
            label = "  " * (depth + 1) + collection.name
            lines.append(f"{label:<52}{counts.get(collection.key, 0):>5}   {last}")
            walk(collection.key, depth + 1)

    walk(None, 0)
    unfiled = sum(1 for i in items if not i.collections)
    lines.append(f"{'  (not in any collection)':<52}{unfiled:>5}")
    multi = sum(1 for i in items if len(i.collections) > 1)
    lines.append(f"{multi} items sit in more than one collection.")
    return lines
