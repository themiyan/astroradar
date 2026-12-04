from __future__ import annotations

import datetime as dt

import httpx
import pytest

from astroradar.integrations.zotero import (
    ZoteroClient,
    ZoteroError,
    extract_arxiv_id,
    parse_item,
    summarise,
)


def item(key, title, *, collections=(), added="2025-01-01T00:00:00Z", item_type="journalArticle",
         **data):
    return {
        "key": key,
        "meta": {"parsedDate": data.pop("parsed", "2025-01-01")},
        "data": {
            "key": key,
            "itemType": item_type,
            "title": title,
            "creators": [{"firstName": "Ada", "lastName": "Lovelace"}, {"name": "A Collaboration"}],
            "collections": list(collections),
            "dateAdded": added,
            "tags": [{"tag": "to-read"}],
            **data,
        },
    }


ITEMS = [
    item("I1", "A z=14 galaxy", collections=["C1"], added="2024-03-01T10:00:00Z",
         url="https://arxiv.org/abs/2405.18485v2", abstractNote="We  report\na galaxy."),
    item("I2", "An FRB host", collections=["C2", "C1"], added="2025-06-01T10:00:00Z",
         DOI="10.3847/1538-4357/ab1234", extra="arXiv: 2301.01234\nADS Bibcode: 2023ApJ..."),
    item("I3", "Unfiled paper", added="2026-11-30T10:00:00Z"),
    item("A1", "paper.pdf", item_type="attachment"),
    item("N1", "", item_type="note"),
]
COLLECTIONS = [
    {"key": "C1", "data": {"key": "C1", "name": "High-z", "parentCollection": False}},
    {"key": "C2", "data": {"key": "C2", "name": "FRBs", "parentCollection": "C1"}},
    {"key": "C3", "data": {"key": "C3", "name": "Empty", "parentCollection": False}},
]


class FakeZotero:
    """Serves a small library, two records per page, and records every request."""

    def __init__(self, *, page=2, throttle_first=False, write=False):
        self.page = page
        self.throttle = throttle_first
        self.write = write
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Zotero-API-Key"] == "test-key"
        assert request.headers["Zotero-API-Version"] == "3"
        if self.throttle:
            self.throttle = False
            return httpx.Response(429, headers={"Retry-After": "7"})
        path = request.url.path
        if path == "/keys/current":
            return httpx.Response(200, json={
                "userID": 42, "username": "reader",
                "access": {"user": {"library": True, "write": self.write}},
            })
        rows = {"/users/42/collections": COLLECTIONS, "/users/42/items/top": ITEMS}.get(path)
        if rows is None:
            return httpx.Response(404)
        start = int(request.url.params.get("start", 0))
        return httpx.Response(
            200, json=rows[start : start + self.page], headers={"Total-Results": str(len(rows))}
        )


def make_client(fake: FakeZotero, monkeypatch) -> tuple[ZoteroClient, list[float]]:
    monkeypatch.setattr("astroradar.integrations.zotero.PAGE_SIZE", fake.page)
    slept: list[float] = []
    client = ZoteroClient(
        "test-key", client=httpx.Client(transport=httpx.MockTransport(fake)), sleep=slept.append
    )
    return client, slept


def test_survey_reads_the_whole_library_and_only_reads(monkeypatch):
    fake = FakeZotero()
    client, _ = make_client(fake, monkeypatch)

    survey = client.survey()

    assert survey.user_id == 42
    assert survey.username == "reader"
    assert survey.key_can_write is False
    assert [c.name for c in survey.collections] == ["High-z", "FRBs", "Empty"]
    assert survey.collections[1].parent == "C1"
    assert survey.collections[0].parent is None
    # Attachments and notes are not papers.
    assert [i.key for i in survey.items] == ["I1", "I2", "I3"]
    assert {r.method for r in fake.requests} == {"GET"}
    # Three collections and five records at two per page: paging must have happened.
    assert sum(r.url.path.endswith("/items/top") for r in fake.requests) == 3


def test_item_fields(monkeypatch):
    client, _ = make_client(FakeZotero(), monkeypatch)
    first, second, third = client.survey().items

    assert first.title == "A z=14 galaxy"
    assert first.creators == ["Ada Lovelace", "A Collaboration"]
    assert first.arxiv_id == "2405.18485"
    assert first.abstract == "We report a galaxy."
    assert first.year == "2025"
    assert first.date_added == dt.datetime(2024, 3, 1, 10, tzinfo=dt.UTC)
    assert first.tags == ["to-read"]
    assert second.arxiv_id == "2301.01234"
    assert second.doi == "10.3847/1538-4357/ab1234"
    assert second.collections == ["C2", "C1"]
    assert third.arxiv_id is None and third.collections == []


def test_abstracts_can_be_left_out():
    parsed = parse_item(ITEMS[0], abstract_chars=0)
    assert parsed is not None and parsed.abstract == ""


def test_throttling_is_respected(monkeypatch):
    client, slept = make_client(FakeZotero(throttle_first=True), monkeypatch)

    assert client.key_info().user_id == 42
    assert slept == [7.0]


def test_a_refused_key_is_reported(monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    http = httpx.Client(transport=transport)
    client = ZoteroClient("test-key", client=http, sleep=lambda _: None)

    with pytest.raises(ZoteroError, match="refused the key"):
        client.key_info()
    with pytest.raises(ZoteroError):
        ZoteroClient("")


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (("https://arxiv.org/abs/2405.18485v2",), "2405.18485"),
        (("http://arxiv.org/pdf/2301.01234",), "2301.01234"),
        (("arXiv:2612.02562",), "2612.02562"),
        ((None, "", "arXiv: astro-ph/0601001"), "astro-ph/0601001"),
        (("10.48550/arXiv.2209.12345",), "2209.12345"),
        # Not arXiv: a journal DOI and a page range that only look similar.
        (("10.1093/mnras/stab1234", "pages 1234.5678"), None),
        ((), None),
    ],
)
def test_extract_arxiv_id(fields, expected):
    assert extract_arxiv_id(*fields) == expected


def test_summary_counts_and_tree(monkeypatch):
    client, _ = make_client(FakeZotero(write=True), monkeypatch)
    text = "\n".join(summarise(client.survey()))

    assert "can write, but AstroRadar only reads" in text
    assert "3 items, added Mar 2024 to Nov 2026." in text
    assert "With arXiv id: 2 (66%)" in text
    lines = text.splitlines()
    high_z = next(line for line in lines if line.strip().startswith("High-z"))
    frbs = next(line for line in lines if line.strip().startswith("FRBs"))
    assert high_z.split()[1:] == ["2", "Jun", "2025"]
    assert frbs.split()[1:] == ["1", "Jun", "2025"]
    # A child collection is indented under its parent.
    assert len(frbs) - len(frbs.lstrip()) > len(high_z) - len(high_z.lstrip())
    assert any("(not in any collection)" in line and line.rstrip().endswith("1") for line in lines)
    assert "1 items sit in more than one collection." in text


def test_key_lookup_falls_back_to_the_documented_path_without_leaking_the_key():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/keys/test-key":
            return httpx.Response(200, json={"userID": 7, "access": {"user": {"write": True}}})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    info = ZoteroClient("test-key", client=http, sleep=lambda _: None).key_info()

    assert seen == ["/keys/current", "/keys/test-key"]
    assert info.user_id == 7 and info.can_write is True

    # When both forms fail, the error must not contain the key.
    http = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    with pytest.raises(ZoteroError) as caught:
        ZoteroClient("test-key", client=http, sleep=lambda _: None).key_info()
    assert "test-key" not in str(caught.value)

    http = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    with pytest.raises(ZoteroError) as caught:
        ZoteroClient("test-key", client=http, sleep=lambda _: None).key_info()
    assert "test-key" not in str(caught.value)


def test_certificate_failure_is_explained_and_not_retried():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    slept: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ZoteroError, match="certificate is not trusted"):
        ZoteroClient("test-key", client=http, sleep=slept.append).key_info()
    assert slept == []


def test_connection_failure_gives_the_reason_without_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nodename nor servname provided (asked with test-key)")

    slept: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ZoteroError) as caught:
        ZoteroClient("test-key", client=http, sleep=slept.append).key_info()
    message = str(caught.value)
    assert "nodename nor servname" in message
    assert "test-key" not in message and "<hidden>" in message
    assert len(slept) == 3  # no wait after the last attempt


def test_progress_is_reported(monkeypatch):
    client, _ = make_client(FakeZotero(), monkeypatch)
    messages: list[str] = []

    client.survey(progress=messages.append)

    assert messages[0] == "  collections: 3"
    assert messages[-1] == "  items: 5 of 5"
    assert len(messages) == 4  # one line for collections, one per page of items


def test_long_pauses_are_honoured_or_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"userID": 1}, headers={"Backoff": "90"})

    slept: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler))
    ZoteroClient("test-key", client=http, sleep=slept.append).key_info()
    assert slept == [90.0]  # the full pause, not a shortened one

    busy = httpx.Response(429, headers={"Retry-After": "7200"})
    http = httpx.Client(transport=httpx.MockTransport(lambda request: busy))
    with pytest.raises(ZoteroError, match="7200 seconds"):
        ZoteroClient("test-key", client=http, sleep=slept.append).key_info()
