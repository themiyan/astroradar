"""Database schema and session helpers.

The same schema runs on SQLite (the default, a single local file) and on
Postgres (set DATABASE_URL). Only portable column types are used.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.schema import CreateColumn


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Paper(Base):
    """One arXiv paper, keyed by its version-less identifier."""

    __tablename__ = "papers"

    arxiv_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    abstract: Mapped[str] = mapped_column(Text)
    authors: Mapped[list[str]] = mapped_column(JSON, default=list)
    primary_category: Mapped[str] = mapped_column(String(32))
    categories: Mapped[list[str]] = mapped_column(JSON, default=list)
    latest_version: Mapped[int] = mapped_column(Integer, default=1)
    license: Mapped[str | None] = mapped_column(String(128), nullable=True)
    first_announced: Mapped[dt.date] = mapped_column(Date)
    last_announced: Mapped[dt.date] = mapped_column(Date)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Announcement(Base):
    """One appearance of a paper in a daily arXiv announcement."""

    __tablename__ = "announcements"
    __table_args__ = (UniqueConstraint("arxiv_id", "announce_date", "announce_type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    arxiv_id: Mapped[str] = mapped_column(ForeignKey("papers.arxiv_id"), index=True)
    announce_date: Mapped[dt.date] = mapped_column(Date, index=True)
    # new | cross | replace | replace-cross
    announce_type: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(16), default="rss")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Screening(Base):
    """The abstract-level assessment of a paper under one prompt version."""

    __tablename__ = "screenings"
    __table_args__ = (UniqueConstraint("arxiv_id", "prompt_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    arxiv_id: Mapped[str] = mapped_column(ForeignKey("papers.arxiv_id"), index=True)
    announce_date: Mapped[dt.date] = mapped_column(Date, index=True)
    # must_read | skim | archive
    tier: Mapped[str] = mapped_column(String(16))
    # The tier the model gave before any watchlist floor was applied.
    model_tier: Mapped[str] = mapped_column(String(16))
    discovery: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    topics: Mapped[list[str]] = mapped_column(JSON, default=list)
    watch_hits: Mapped[list[str]] = mapped_column(JSON, default=list)
    model: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class PaperText(Base):
    """The readable text of one version of a paper, with its figures.

    ``source`` says what was actually obtained: ``html`` for the full text, or
    ``abstract`` when no full text could be fetched.
    """

    __tablename__ = "paper_texts"

    arxiv_id: Mapped[str] = mapped_column(ForeignKey("papers.arxiv_id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    figures: Mapped[list[dict]] = mapped_column(JSON, default=list)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Feedback(Base):
    """An explicit signal from the reader. Used later to train the ranker."""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    arxiv_id: Mapped[str] = mapped_column(ForeignKey("papers.arxiv_id"), index=True)
    # up | down | save | known
    signal: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class LLMCall(Base):
    """One model call, kept for cost accounting and reproducibility."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stage: Mapped[str] = mapped_column(String(32), index=True)
    model: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Parts of input_tokens that were read from, or written to, the prompt cache.
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # False when the provider's price is unknown and cost_usd is a placeholder.
    cost_known: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Run(Base):
    """One pipeline stage execution, for coverage and failure tracking."""

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stage: Mapped[str] = mapped_column(String(32), index=True)
    announce_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True, index=True)
    # ok | skipped | failed
    status: Mapped[str] = mapped_column(String(16))
    n_items: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


def normalise_url(url: str) -> str:
    """Accept the ``postgres://`` scheme that many hosts hand out."""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


def describe_database(url: str) -> str:
    """Name a database for display, leaving out the user, password and options."""
    parsed = make_url(normalise_url(url))
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        return f"SQLite file {parsed.database or '(in memory)'}"
    return f"{backend} database '{parsed.database or ''}' on {parsed.host or 'an unnamed host'}"


def make_engine(url: str) -> Engine:
    url = normalise_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database not in (None, "", ":memory:"):
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    return create_engine(url, future=True)


def ensure_columns(engine: Engine) -> list[str]:
    """Add columns the models define but an older database lacks.

    This is the whole migration story for now: additive changes only. A new
    column must be nullable or carry a server default, so existing rows stay
    valid. Anything else needs a real migration.
    """
    inspector = inspect(engine)
    added: list[str] = []
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {column["name"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                if not column.nullable and column.server_default is None:
                    raise RuntimeError(
                        f"Cannot add {table.name}.{column.name} to an existing database: "
                        "it is required and has no server default."
                    )
                definition = CreateColumn(column).compile(dialect=engine.dialect)
                connection.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {definition}"))
                added.append(f"{table.name}.{column.name}")
    return added


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    ensure_columns(engine)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False, future=True)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """A transactional scope: commit on success, roll back on error."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
