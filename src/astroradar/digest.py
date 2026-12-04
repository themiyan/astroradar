"""Build the daily digest from stored records.

The digest is assembled from the database only. It makes no model calls, so
it can be regenerated at any time and costs nothing.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from astroradar.config import Config, Profile, load_profile
from astroradar.db import Announcement, LLMCall, Paper, Screening
from astroradar.screen import PROMPT_VERSION, watch_hits


class DigestItem(BaseModel):
    arxiv_id: str
    version: int = 1
    title: str
    # At most the first ten names; n_authors holds the true count.
    authors: list[str] = Field(default_factory=list)
    n_authors: int = 0
    primary_category: str = ""
    announce_type: str = "new"
    tier: str | None = None
    discovery: bool = False
    reason: str = ""
    topics: list[str] = Field(default_factory=list)
    watch_hits: list[str] = Field(default_factory=list)

    @property
    def abs_url(self) -> str:
        return f"https://arxiv.org/abs/{self.arxiv_id}"

    @property
    def html_url(self) -> str:
        return f"https://arxiv.org/html/{self.arxiv_id}v{self.version}"

    @property
    def pdf_url(self) -> str:
        return f"https://arxiv.org/pdf/{self.arxiv_id}v{self.version}"

    @property
    def byline(self) -> str:
        if not self.authors:
            return ""
        total = max(self.n_authors, len(self.authors))
        if total <= 3:
            return ", ".join(self.authors)
        return f"{self.authors[0]} et al. ({total} authors)"


class Digest(BaseModel):
    announce_date: dt.date
    announced: dict[str, int] = Field(default_factory=dict)
    must_read: list[DigestItem] = Field(default_factory=list)
    discovery: list[DigestItem] = Field(default_factory=list)
    skim: list[DigestItem] = Field(default_factory=list)
    skim_hidden: int = 0
    archived: int = 0
    unscreened: list[DigestItem] = Field(default_factory=list)
    model: str | None = None
    prompt_version: str = PROMPT_VERSION
    cost_usd: float = 0.0
    note: str | None = None

    @property
    def total_announced(self) -> int:
        return sum(self.announced.values())


def build_digest(
    session: Session,
    config: Config,
    date: dt.date,
    *,
    profile: Profile | None = None,
    note: str | None = None,
) -> Digest:
    profile = profile or load_profile(config.screening.profile)
    digest = Digest(announce_date=date, note=note)

    rows = session.execute(
        select(Paper, Announcement, Screening)
        .join(Announcement, Announcement.arxiv_id == Paper.arxiv_id)
        .outerjoin(
            Screening,
            (Screening.arxiv_id == Paper.arxiv_id) & (Screening.prompt_version == PROMPT_VERSION),
        )
        .where(Announcement.announce_date == date)
        .order_by(Paper.arxiv_id)
    ).all()

    screen_types = {"new", "cross"}
    if config.arxiv.screen_replacements:
        screen_types |= {"replace", "replace-cross"}

    seen: set[str] = set()
    skim: list[DigestItem] = []
    discovery: list[DigestItem] = []
    for paper, announcement, screening in rows:
        digest.announced[announcement.announce_type] = (
            digest.announced.get(announcement.announce_type, 0) + 1
        )
        if announcement.announce_type not in screen_types or paper.arxiv_id in seen:
            continue
        seen.add(paper.arxiv_id)
        item = DigestItem(
            arxiv_id=paper.arxiv_id,
            version=announcement.version,
            title=paper.title,
            authors=paper.authors[:10],
            n_authors=len(paper.authors),
            primary_category=paper.primary_category,
            announce_type=announcement.announce_type,
        )
        if screening is None:
            item.watch_hits = watch_hits(paper, profile.watchlist)
            digest.unscreened.append(item)
            continue
        item.tier = screening.tier
        item.discovery = screening.discovery
        item.reason = screening.reason
        item.topics = screening.topics or []
        item.watch_hits = screening.watch_hits or []
        digest.model = screening.model
        if screening.tier == "must_read":
            digest.must_read.append(item)
        elif screening.discovery:
            discovery.append(item)
        elif screening.tier == "skim":
            skim.append(item)
        else:
            digest.archived += 1

    # Watchlist matches lead each list; the model's order is kept otherwise.
    digest.must_read.sort(key=lambda i: not i.watch_hits)
    skim.sort(key=lambda i: not i.watch_hits)
    digest.unscreened.sort(key=lambda i: (not i.watch_hits, i.announce_type != "new"))

    digest.discovery = discovery[: config.screening.discovery_max]
    overflow = discovery[config.screening.discovery_max :]
    skim += [i for i in overflow if i.tier == "skim"]
    digest.archived += sum(1 for i in overflow if i.tier != "skim")
    digest.skim = skim[: config.screening.skim_max]
    digest.skim_hidden = max(0, len(skim) - config.screening.skim_max)

    day_start = dt.datetime.combine(dt.datetime.now(dt.UTC).date(), dt.time())
    digest.cost_usd = float(
        session.scalar(
            select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                LLMCall.created_at >= day_start
            )
        )
        or 0.0
    )
    return digest


def _md(text: str) -> str:
    """Keep square brackets in a title from breaking the Markdown link around it."""
    return text.replace("[", "\\[").replace("]", "\\]")


def _card(item: DigestItem) -> list[str]:
    lines = [f"### [{_md(item.title)}]({item.abs_url})"]
    meta = [m for m in (item.byline, item.primary_category) if m]
    if item.announce_type != "new":
        meta.append(item.announce_type)
    lines.append(" · ".join(meta))
    if item.reason:
        lines += ["", f"**Why:** {item.reason}"]
    if item.watch_hits:
        lines += ["", f"**Watchlist:** {', '.join(item.watch_hits)}"]
    links = f"[abstract]({item.abs_url}) · [full text]({item.html_url}) · [pdf]({item.pdf_url})"
    lines += ["", links, ""]
    return lines


def _line(item: DigestItem) -> str:
    parts = [f"- [{_md(item.title)}]({item.abs_url})"]
    if item.reason:
        parts.append(f"— {item.reason}")
    tail = [t for t in (item.byline, item.primary_category) if t]
    if item.watch_hits:
        tail.append("watchlist: " + ", ".join(item.watch_hits))
    if tail:
        parts.append(f"({'; '.join(tail)})")
    return " ".join(parts)


def render_markdown(digest: Digest) -> str:
    date = digest.announce_date
    out: list[str] = [f"# AstroRadar · {date:%a} {date.day} {date:%b %Y}", ""]

    counts = ", ".join(f"{n} {kind}" for kind, n in sorted(digest.announced.items()))
    summary = f"{digest.total_announced} announced ({counts})."
    if digest.unscreened and not (digest.must_read or digest.skim or digest.archived):
        summary += " Not screened by a model."
    else:
        summary += (
            f" {len(digest.must_read)} must-read, {len(digest.discovery)} discovery, "
            f"{len(digest.skim) + digest.skim_hidden} skim, {digest.archived} archived."
        )
    out += [summary, ""]
    if digest.note:
        out += [f"> {digest.note}", ""]

    if digest.must_read:
        out += ["## Must-read", ""]
        for item in digest.must_read:
            out += _card(item)
    if digest.discovery:
        out += ["## Discovery watch", ""]
        for item in digest.discovery:
            out += _card(item)
    if digest.skim:
        out += ["## Skim", ""]
        out += [_line(item) for item in digest.skim]
        if digest.skim_hidden:
            out.append(f"- …and {digest.skim_hidden} more in the database.")
        out.append("")

    if digest.unscreened:
        flagged = [i for i in digest.unscreened if i.watch_hits]
        rest = [i for i in digest.unscreened if not i.watch_hits]
        if flagged:
            out += ["## Watchlist matches (not screened)", ""]
            out += [_line(item) for item in flagged]
            out.append("")
        if rest:
            out += [f"## Not screened ({len(rest)})", ""]
            shown = rest[:40]
            out += [_line(item) for item in shown]
            if len(rest) > len(shown):
                out.append(f"- …and {len(rest) - len(shown)} more in the database.")
            out.append("")

    footer = ["---"]
    if digest.model:
        footer.append(
            f"Screened from titles and abstracts only by `{digest.model}` "
            f"(prompt `{digest.prompt_version}`). Model spend today: ${digest.cost_usd:.3f}."
        )
    footer.append("Tiers are a reading priority, not a judgement of quality.")
    out += footer
    return "\n".join(out).rstrip() + "\n"


def write_digest(digest: Digest, output_dir: str | Path) -> tuple[Path, Path]:
    """Write the digest as Markdown and JSON. Returns both paths."""
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stem = digest.announce_date.isoformat()
    md_path = directory / f"{stem}.md"
    json_path = directory / f"{stem}.json"
    md_path.write_text(render_markdown(digest), encoding="utf-8")
    json_path.write_text(
        json.dumps(digest.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return md_path, json_path
