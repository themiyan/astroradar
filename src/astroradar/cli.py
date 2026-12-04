"""Command-line interface: ``astroradar <command>``."""

from __future__ import annotations

import datetime as dt
import logging
import os
from pathlib import Path

import typer
from sqlalchemy import func, select

from astroradar import __version__
from astroradar.config import Config, load_config, load_profile
from astroradar.db import (
    Announcement,
    LLMCall,
    Paper,
    Run,
    Screening,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
    utcnow,
)
from astroradar.digest import build_digest, write_digest
from astroradar.ingest.arxiv import FeedError, IngestStats, ingest_feeds, parse_rss, store_entries
from astroradar.keys import ensure_model_key, get_secret, key_name_for_model
from astroradar.llm.provider import LLMClient
from astroradar.screen import ScreenStats, latest_announce_date, screen_date

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="A personal daily arXiv radar with a persistent research database.",
)

ConfigOption = typer.Option(None, "--config", "-c", help="Path to the YAML config file.")


def _setup(config_path: str | None) -> tuple[Config, object]:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("LiteLLM").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config(config_path)
    engine = make_engine(config.database_url)
    init_db(engine)
    return config, make_session_factory(engine)


def _parse_date(value: str | None) -> dt.date | None:
    return dt.date.fromisoformat(value) if value else None


def _record_run(factory, stage: str, date: dt.date | None, status: str, n: int, detail: str = ""):
    with session_scope(factory) as session:
        session.add(
            Run(
                stage=stage,
                announce_date=date,
                status=status,
                n_items=n,
                detail=detail or None,
                finished_at=utcnow(),
            )
        )


def _do_ingest(config: Config, factory, feed_file: Path | None) -> IngestStats:
    with session_scope(factory) as session:
        if feed_file is not None:
            _, entries = parse_rss(feed_file.read_bytes())
            stats = store_entries(session, entries, source="file")
            stats.in_feed = len(entries)
        else:
            stats = ingest_feeds(session, config.arxiv.feeds, categories=config.arxiv.categories)
    _record_run(factory, "ingest", stats.announce_date, "ok", stats.new_announcements)
    return stats


def _print_ingest(stats: IngestStats) -> None:
    kinds = ", ".join(f"{n} {kind}" for kind, n in sorted(stats.by_type.items())) or "nothing"
    typer.echo(
        f"Ingest: feed date {stats.announce_date}, {stats.in_feed} in feed, {stats.kept} kept "
        f"({kinds}); {stats.new_papers} new papers, {stats.updated_papers} updated, "
        f"{stats.new_announcements} new announcements."
    )


def _print_screen(stats: ScreenStats) -> None:
    tiers = ", ".join(f"{n} {tier}" for tier, n in sorted(stats.by_tier.items())) or "none"
    typer.echo(
        f"Screen: {stats.candidates} candidates, {stats.screened} screened ({tiers}), "
        f"{stats.discovery} discovery, {stats.unscreened} unscreened, {stats.calls} model calls."
    )
    if stats.stopped:
        typer.echo(f"Screen stopped early: {stats.stopped}")


def _github_output(**values: object) -> None:
    """Expose step outputs when running inside GitHub Actions."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def init(config_path: str | None = ConfigOption) -> None:
    """Check the setup: config, database, profile and which keys are available."""
    config, factory = _setup(config_path)
    typer.echo(f"Config loaded. Feeds: {', '.join(config.arxiv.feeds)}")
    typer.echo(f"Database ready: {config.database_url.split('@')[-1]}")

    profile = load_profile(config.screening.profile)
    words = len(profile.interests.split())
    typer.echo(
        f"Profile: {words} words of interests, {len(profile.watchlist.terms)} watchlist terms, "
        f"{len(profile.watchlist.authors)} watchlist authors."
    )

    for stage, cfg in config.llm.stages.items():
        name = key_name_for_model(cfg.model)
        if name is None:
            typer.echo(f"Stage '{stage}': {cfg.model} (no key needed)")
            continue
        found = get_secret(name, keychain=config.secrets.keychain) is not None
        typer.echo(f"Stage '{stage}': {cfg.model}, {name} {'found' if found else 'MISSING'}")
    for optional in ("ZOTERO_API_KEY", "ADS_API_TOKEN"):
        found = get_secret(optional, keychain=config.secrets.keychain) is not None
        typer.echo(f"{optional}: {'found' if found else 'not set (needed by later stages)'}")


@app.command()
def ingest(
    config_path: str | None = ConfigOption,
    feed_file: Path | None = typer.Option(
        None, "--feed-file", help="Read a saved RSS file instead of fetching."
    ),
) -> None:
    """Fetch today's arXiv announcements and store them."""
    config, factory = _setup(config_path)
    try:
        stats = _do_ingest(config, factory, feed_file)
    except FeedError as exc:
        _record_run(factory, "ingest", None, "failed", 0, str(exc))
        typer.echo(f"Ingest failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    _print_ingest(stats)


@app.command()
def screen(
    config_path: str | None = ConfigOption,
    date: str | None = typer.Option(None, help="Announcement date, YYYY-MM-DD. Default: latest."),
    limit: int | None = typer.Option(None, help="Screen at most this many papers."),
) -> None:
    """Screen announced papers with the configured model."""
    config, factory = _setup(config_path)
    with session_scope(factory) as session:
        target = _parse_date(date) or latest_announce_date(session)
    if target is None:
        typer.echo("Nothing ingested yet. Run `astroradar ingest` first.")
        raise typer.Exit(1)
    model = config.llm.stage("screen").model
    if not ensure_model_key(model, keychain=config.secrets.keychain):
        typer.echo(f"{key_name_for_model(model)} is not set, so {model} cannot be called.")
        raise typer.Exit(1)
    stats = screen_date(config, factory, LLMClient(config, factory), target, limit=limit)
    _record_run(factory, "screen", target, "ok", stats.screened, stats.stopped or "")
    _print_screen(stats)


@app.command()
def digest(
    config_path: str | None = ConfigOption,
    date: str | None = typer.Option(None, help="Announcement date, YYYY-MM-DD. Default: latest."),
) -> None:
    """Write the digest for a date as Markdown and JSON."""
    config, factory = _setup(config_path)
    with session_scope(factory) as session:
        target = _parse_date(date) or latest_announce_date(session)
        if target is None:
            typer.echo("Nothing ingested yet. Run `astroradar ingest` first.")
            raise typer.Exit(1)
        built = build_digest(session, config, target)
    md_path, _ = write_digest(built, config.digest.output_dir)
    typer.echo(f"Digest written: {md_path}")


@app.command()
def run(
    config_path: str | None = ConfigOption,
    no_llm: bool = typer.Option(False, "--no-llm", help="Ingest and list papers without a model."),
    limit: int | None = typer.Option(None, help="Screen at most this many papers."),
    feed_file: Path | None = typer.Option(
        None, "--feed-file", help="Read a saved RSS file instead of fetching."
    ),
) -> None:
    """Run the daily pipeline: ingest, screen, write the digest.

    The pipeline degrades instead of failing. Without a model key, or once the
    budget is reached, papers are still collected and listed unscreened.
    """
    config, factory = _setup(config_path)
    try:
        ingest_stats = _do_ingest(config, factory, feed_file)
    except FeedError as exc:
        _record_run(factory, "ingest", None, "failed", 0, str(exc))
        typer.echo(f"Ingest failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    _print_ingest(ingest_stats)

    with session_scope(factory) as session:
        target = ingest_stats.announce_date or latest_announce_date(session)
    if target is None:
        typer.echo("The feed is empty and nothing is stored yet. Nothing to do.")
        _github_output(changed="false")
        return

    note: str | None = None
    screened = ScreenStats(announce_date=target)
    model = config.llm.stage("screen").model if "screen" in config.llm.stages else None
    if no_llm:
        note = "Model screening was switched off for this run."
    elif model is None:
        note = "No screening model is configured (llm.stages.screen)."
    elif not ensure_model_key(model, keychain=config.secrets.keychain):
        note = f"{key_name_for_model(model)} is not set, so papers are listed without screening."
    else:
        screened = screen_date(config, factory, LLMClient(config, factory), target, limit=limit)
        _record_run(factory, "screen", target, "ok", screened.screened, screened.stopped or "")
        _print_screen(screened)
        if screened.stopped:
            note = f"Screening stopped early. {screened.stopped}"
    if note:
        typer.echo(note)

    with session_scope(factory) as session:
        built = build_digest(session, config, target, note=note)
    md_path, json_path = write_digest(built, config.digest.output_dir)
    changed = ingest_stats.changed or screened.changed
    typer.echo(f"Digest written: {md_path} ({'new content' if changed else 'no change'})")
    _github_output(
        changed=str(changed).lower(),
        digest_date=target.isoformat(),
        digest_md=md_path,
        digest_json=json_path,
    )


@app.command()
def status(config_path: str | None = ConfigOption) -> None:
    """Show what is stored and what has been spent."""
    config, factory = _setup(config_path)
    with session_scope(factory) as session:
        papers = session.scalar(select(func.count()).select_from(Paper)) or 0
        announcements = session.scalar(select(func.count()).select_from(Announcement)) or 0
        screenings = session.scalar(select(func.count()).select_from(Screening)) or 0
        latest = latest_announce_date(session)
        month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spent = session.scalar(
            select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                LLMCall.created_at >= month_start
            )
        )
        calls = session.scalar(select(func.count()).select_from(LLMCall)) or 0
    typer.echo(f"Papers: {papers}. Announcements: {announcements}. Screenings: {screenings}.")
    typer.echo(f"Latest announcement date: {latest or 'none'}.")
    typer.echo(
        f"Model calls: {calls}. Spend this month: ${float(spent or 0):.2f} "
        f"of ${config.llm.budget.monthly_usd:.2f}."
    )


if __name__ == "__main__":
    app()
