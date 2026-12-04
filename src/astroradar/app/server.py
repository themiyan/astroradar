"""The local web app: a small JSON API over the database, plus the static page.

It listens on this computer only. Two guards keep other websites from using
it through the browser: requests must be addressed to localhost, and anything
that changes state or spends money must carry a header that a cross-site
request cannot set.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from astroradar import __version__
from astroradar.ask import Turn, ask
from astroradar.config import Config, load_profile
from astroradar.db import (
    Announcement,
    Feedback,
    LLMCall,
    Paper,
    PaperText,
    Screening,
    session_scope,
    utcnow,
)
from astroradar.fulltext import IMAGE_HOST, FullTextError, ensure_text, fetch_html
from astroradar.keys import ensure_model_key, key_name_for_model
from astroradar.llm.provider import BudgetExceeded, LLMClient, LLMOutputError
from astroradar.net import describe_error
from astroradar.screen import PROMPT_VERSION, SCREENED_TYPES, watch_hits

STATIC = Path(__file__).parent / "static"
# What the page may load: its own files, and figures from arXiv. Paper text is
# only ever inserted as text, and this is the second line of defence if that
# were to slip.
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; connect-src 'self'; "
        f"img-src 'self' data: https://{IMAGE_HOST}; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Always revalidate, so an update to the app is picked up on the next reload.
    "Cache-Control": "no-cache",
}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
GUARD_HEADER = "x-astroradar"
SIGNALS = ("save", "later", "known", "drop")


class FeedbackIn(BaseModel):
    arxiv_id: str = Field(max_length=32)
    signal: Literal["save", "later", "known", "drop", "clear"]


class AskIn(BaseModel):
    arxiv_id: str = Field(max_length=32)
    question: str = Field(min_length=1, max_length=8000)
    history: list[Turn] = Field(default_factory=list, max_length=40)


def _latest_feedback(session: Session, ids: list[str]) -> dict[str, str]:
    """The most recent signal per paper. A later "clear" removes the signal."""
    if not ids:
        return {}
    rows = session.execute(
        select(Feedback.arxiv_id, Feedback.signal)
        .where(Feedback.arxiv_id.in_(ids))
        .order_by(Feedback.created_at, Feedback.id)
    ).all()
    latest: dict[str, str] = {}
    for arxiv_id, signal in rows:
        if signal == "clear":
            latest.pop(arxiv_id, None)
        else:
            latest[arxiv_id] = signal
    return latest


def create_app(
    config: Config,
    session_factory: sessionmaker[Session],
    *,
    llm: LLMClient | None = None,
    fetcher=fetch_html,
    extra_hosts: set[str] | None = None,
) -> FastAPI:
    app = FastAPI(title="AstroRadar", version=__version__, docs_url=None, redoc_url=None)
    allowed_hosts = LOCAL_HOSTS | (extra_hosts or set())
    client = llm or LLMClient(config, session_factory)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.headers.get("host", "").rsplit(":", 1)[0]
        if host not in allowed_hosts:
            return JSONResponse({"detail": "This app only answers on localhost."}, status_code=403)
        if request.method not in ("GET", "HEAD") and request.headers.get(GUARD_HEADER) != "1":
            return JSONResponse({"detail": "Missing request header."}, status_code=403)
        response = await call_next(request)
        for name, value in HEADERS.items():
            response.headers[name] = value
        return response

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    def status() -> dict:
        now = utcnow()
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        with session_scope(session_factory) as session:

            def spent(since: dt.datetime) -> float:
                total = session.scalar(
                    select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                        LLMCall.created_at >= since
                    )
                )
                return round(float(total or 0.0), 4)

            spend = {"today": spent(day), "month": spent(month)}
        stage = "ask" if "ask" in config.llm.stages else "screen"
        model = config.llm.stages[stage].model if stage in config.llm.stages else None
        return {
            "version": __version__,
            "name": load_profile(config.screening.profile).name,
            "spend": spend,
            "caps": {
                "today": config.llm.budget.daily_usd,
                "month": config.llm.budget.monthly_usd,
            },
            "ask_model": model,
            "ask_ready": bool(model)
            and ensure_model_key(model, keychain=config.secrets.keychain),
            "ask_key": key_name_for_model(model) if model else None,
        }

    @app.get("/api/days")
    def days() -> list[dict]:
        with session_scope(session_factory) as session:
            rows = session.execute(
                select(Announcement.announce_date, func.count())
                .where(Announcement.announce_type.in_(SCREENED_TYPES))
                .group_by(Announcement.announce_date)
                .order_by(Announcement.announce_date.desc())
                .limit(120)
            ).all()
            screened = dict(
                session.execute(
                    select(Screening.announce_date, func.count())
                    .where(Screening.prompt_version == PROMPT_VERSION)
                    .group_by(Screening.announce_date)
                ).all()
            )
        return [
            {"date": d.isoformat(), "papers": n, "screened": screened.get(d, 0)} for d, n in rows
        ]

    @app.get("/api/day/{date}")
    def day(date: str) -> dict:
        try:
            target = dt.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(400, "Dates look like 2026-12-04.") from None
        profile = load_profile(config.screening.profile)
        with session_scope(session_factory) as session:
            rows = session.execute(
                select(Paper, Announcement, Screening)
                .join(Announcement, Announcement.arxiv_id == Paper.arxiv_id)
                .outerjoin(
                    Screening,
                    (Screening.arxiv_id == Paper.arxiv_id)
                    & (Screening.prompt_version == PROMPT_VERSION),
                )
                .where(
                    Announcement.announce_date == target,
                    Announcement.announce_type.in_(SCREENED_TYPES),
                )
                .order_by(Paper.arxiv_id)
            ).all()
            feedback = _latest_feedback(session, [paper.arxiv_id for paper, _, _ in rows])
            papers = []
            seen: set[str] = set()
            for paper, announcement, screening in rows:
                if paper.arxiv_id in seen:
                    continue
                seen.add(paper.arxiv_id)
                papers.append(
                    {
                        "id": paper.arxiv_id,
                        "version": announcement.version,
                        "title": paper.title,
                        "authors": paper.authors[:8],
                        "n_authors": len(paper.authors),
                        "primary": paper.primary_category,
                        "categories": paper.categories,
                        "type": announcement.announce_type,
                        "abstract": paper.abstract,
                        "tier": screening.tier if screening else None,
                        "discovery": bool(screening.discovery) if screening else False,
                        "reason": screening.reason if screening else "",
                        "topics": (screening.topics or []) if screening else [],
                        "watch": (screening.watch_hits or [])
                        if screening
                        else watch_hits(paper, profile.watchlist),
                        "feedback": feedback.get(paper.arxiv_id),
                    }
                )
        if not papers:
            raise HTTPException(404, f"Nothing stored for {target}.")
        return {"date": target.isoformat(), "papers": papers}

    @app.post("/api/feedback")
    def feedback(body: FeedbackIn) -> dict:
        with session_scope(session_factory) as session:
            if session.get(Paper, body.arxiv_id) is None:
                raise HTTPException(404, "Unknown paper.")
            session.add(Feedback(arxiv_id=body.arxiv_id, signal=body.signal))
        return {"id": body.arxiv_id, "feedback": None if body.signal == "clear" else body.signal}

    @app.post("/api/paper/{arxiv_id:path}/text")
    def paper_text(arxiv_id: str) -> dict:
        """Fetch the full text and figures if they are not stored yet."""
        try:
            with session_scope(session_factory) as session:
                stored = ensure_text(
                    session, arxiv_id, max_chars=config.app.max_paper_chars, fetcher=fetcher
                )
                return {
                    "id": arxiv_id,
                    "source": stored.source,
                    "version": stored.version,
                    "chars": len(stored.text),
                    "truncated": stored.truncated,
                    "figures": stored.figures or [],
                }
        except KeyError:
            raise HTTPException(404, "Unknown paper.") from None
        except FullTextError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/api/paper/{arxiv_id:path}")
    def paper(arxiv_id: str) -> dict:
        with session_scope(session_factory) as session:
            found = session.get(Paper, arxiv_id)
            if found is None:
                raise HTTPException(404, "Unknown paper.")
            screening = session.scalar(
                select(Screening).where(
                    Screening.arxiv_id == arxiv_id, Screening.prompt_version == PROMPT_VERSION
                )
            )
            stored = session.get(PaperText, arxiv_id)
            return {
                "id": found.arxiv_id,
                "version": found.latest_version,
                "title": found.title,
                "authors": found.authors[:40],
                "n_authors": len(found.authors),
                "primary": found.primary_category,
                "categories": found.categories,
                "abstract": found.abstract,
                "announced": found.first_announced.isoformat(),
                "tier": screening.tier if screening else None,
                "discovery": bool(screening.discovery) if screening else False,
                "reason": screening.reason if screening else "",
                "topics": (screening.topics or []) if screening else [],
                "watch": (screening.watch_hits or []) if screening else [],
                "feedback": _latest_feedback(session, [arxiv_id]).get(arxiv_id),
                "text": None
                if stored is None
                else {
                    "source": stored.source,
                    "version": stored.version,
                    "chars": len(stored.text),
                    "truncated": stored.truncated,
                    "figures": stored.figures or [],
                },
            }

    @app.post("/api/ask")
    def ask_paper(body: AskIn) -> dict:
        stage = "ask" if "ask" in config.llm.stages else "screen"
        if stage not in config.llm.stages:
            raise HTTPException(503, "No model is configured for questions (llm.stages.ask).")
        model = config.llm.stages[stage].model
        if not ensure_model_key(model, keychain=config.secrets.keychain):
            raise HTTPException(503, f"{key_name_for_model(model)} is not set.")
        try:
            answer = ask(
                config,
                session_factory,
                client,
                body.arxiv_id,
                body.question,
                body.history,
                fetcher=fetcher,
            )
        except KeyError:
            raise HTTPException(404, "Unknown paper.") from None
        except BudgetExceeded as exc:
            raise HTTPException(402, str(exc)) from None
        except (FullTextError, LLMOutputError) as exc:
            raise HTTPException(502, str(exc)) from None
        except Exception as exc:  # a provider or network failure: say what, plainly
            key = os.environ.get(key_name_for_model(model) or "", "")
            raise HTTPException(502, f"The model call failed. {describe_error(exc, key)}") from None
        return answer.model_dump()

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
