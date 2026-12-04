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
    describe_database,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
    utcnow,
)
from astroradar.digest import build_digest, write_digest
from astroradar.ingest.arxiv import FeedError, IngestStats, ingest_feeds, parse_rss, store_entries
from astroradar.integrations.zotero import ZoteroClient, ZoteroError, summarise
from astroradar.keys import (
    SecretPushError,
    ensure_model_key,
    get_secret,
    key_name_for_model,
    load_dotenv,
    provider_of,
    push_secret,
)
from astroradar.llm.provider import LLMClient
from astroradar.net import PROVIDER_HOSTS, check_url, use_system_certificates
from astroradar.screen import ScreenStats, latest_announce_date, screen_date

# Applies to every connection this process makes, including the model provider's.
use_system_certificates()
# Keys kept in a local .env file. Real environment variables take precedence.
load_dotenv()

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
            feed_date, entries = parse_rss(feed_file.read_bytes())
            stats = store_entries(session, entries, source="file")
            stats.in_feed = len(entries)
            stats.feed_date = feed_date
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
    if stats.cache_read_tokens:
        share = 100 * stats.cache_read_tokens // max(1, stats.input_tokens)
        typer.echo(
            f"Prompt cache: {stats.cache_read_tokens:,} of {stats.input_tokens:,} "
            f"input tokens reused ({share}%)."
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
def init(
    config_path: str | None = ConfigOption,
    offline: bool = typer.Option(False, "--offline", help="Skip the connection checks."),
) -> None:
    """Check the setup: config, database, profile, keys and connections."""
    config, factory = _setup(config_path)
    typer.echo(f"Config loaded. Feeds: {', '.join(config.arxiv.feeds)}")
    typer.echo(f"Database ready: {describe_database(config.database_url)}")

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

    if offline:
        return
    hosts = {"arXiv": "https://rss.arxiv.org", "Zotero": "https://api.zotero.org"}
    for cfg in config.llm.stages.values():
        provider = provider_of(cfg.model)
        if provider in PROVIDER_HOSTS:
            hosts[f"Model provider ({provider})"] = PROVIDER_HOSTS[provider]
    for label, url in hosts.items():
        _, message = check_url(url)
        typer.echo(f"{label}: {message}")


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

    if ingest_stats.announce_date is None and ingest_stats.feed_date is not None:
        # An empty feed (a holiday, or nothing kept by the category filter).
        # There is no announcement to screen, and older digests are left alone.
        typer.echo(f"Nothing announced for {ingest_stats.feed_date}. Nothing to do.")
        _github_output(changed="false")
        return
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
        digest_dir=md_path.parent,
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
        tokens_in = session.scalar(select(func.coalesce(func.sum(LLMCall.input_tokens), 0))) or 0
        cached = session.scalar(select(func.coalesce(func.sum(LLMCall.cache_read_tokens), 0))) or 0
    typer.echo(f"Papers: {papers}. Announcements: {announcements}. Screenings: {screenings}.")
    typer.echo(f"Latest announcement date: {latest or 'none'}.")
    typer.echo(
        f"Model calls: {calls}. Spend this month: ${float(spent or 0):.4f} "
        f"of ${config.llm.budget.monthly_usd:.2f}."
    )
    if tokens_in:
        typer.echo(
            f"Input tokens: {tokens_in:,}, of which {cached:,} "
            f"({100 * cached // tokens_in}%) were reused from the prompt cache."
        )


@app.command("zotero-survey")
def zotero_survey(
    config_path: str | None = ConfigOption,
    out: Path = typer.Option(Path("data/zotero_survey.json"), "--out", help="Where to write it."),
    no_abstracts: bool = typer.Option(False, "--no-abstracts", help="Leave abstracts out."),
) -> None:
    """Summarise your Zotero library: collections, counts and item metadata.

    Read-only. The summary is written to a local file that is not committed.
    It contains titles, authors, dates and abstracts, but no notes or files.
    """
    config = load_config(config_path)
    key = get_secret("ZOTERO_API_KEY", keychain=config.secrets.keychain)
    if not key:
        typer.echo("ZOTERO_API_KEY is not set in the environment or the Keychain.", err=True)
        raise typer.Exit(1)
    user_id = os.environ.get("ZOTERO_USER_ID", "").strip()
    client = ZoteroClient(key, user_id=int(user_id) if user_id.isdigit() else None)
    typer.echo("Reading your Zotero library. Nothing is changed. This can take a minute...")
    try:
        survey = client.survey(
            abstract_chars=0 if no_abstracts else 1000,
            progress=lambda message: typer.echo(message, err=True),
        )
    except ZoteroError as exc:
        typer.echo(f"Zotero survey failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(survey.model_dump_json(indent=1) + "\n", encoding="utf-8")
    for line in summarise(survey):
        typer.echo(line)
    typer.echo(f"Written to {out}. Nothing in your library was changed.")


@app.command("secrets-push")
def secrets_push(
    names: list[str] = typer.Argument(None, help="Secret names. Default: every key found."),
    repo: str | None = typer.Option(None, "--repo", "-R", help="owner/name. Default: this repo."),
    config_path: str | None = ConfigOption,
) -> None:
    """Copy keys from this machine into the repository's GitHub Actions secrets.

    Values are read from the environment or the macOS Keychain and handed to
    the GitHub CLI directly. They are never displayed, and a key that cannot be
    found is skipped instead of being stored empty.
    """
    config = load_config(config_path)
    wanted = list(names or [])
    if not wanted:
        wanted = [key_name_for_model(cfg.model) or "" for cfg in config.llm.stages.values()]
        wanted += ["ZOTERO_API_KEY", "ADS_API_TOKEN"]
    failed = False
    for name in dict.fromkeys(n for n in wanted if n):
        if name.startswith("GITHUB_"):
            continue  # GitHub reserves this prefix; workflows use their own token
        value = get_secret(name, keychain=config.secrets.keychain)
        if not value:
            typer.echo(f"{name}: not found on this machine, skipped")
            continue
        try:
            push_secret(name, value, repo=repo)
            typer.echo(f"{name}: stored")
        except SecretPushError as exc:
            typer.echo(str(exc), err=True)
            failed = True
    if failed:
        raise typer.Exit(1)


@app.command()
def serve(
    config_path: str | None = ConfigOption,
    port: int | None = typer.Option(None, "--port", help="Port to listen on."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open the browser."),
) -> None:
    """Open the app: radar, triage, and questions about each paper.

    It runs on this computer only and reads the same database as the pipeline.
    """
    try:
        import uvicorn

        from astroradar.app.server import create_app
    except ImportError as exc:
        typer.echo('The app needs two extra packages. Run: pip install -e ".[app]"', err=True)
        raise typer.Exit(1) from exc

    config, factory = _setup(config_path)
    with session_scope(factory) as session:
        if latest_announce_date(session) is None:
            typer.echo("Nothing is stored yet. Run `astroradar run` first.")
            raise typer.Exit(1)
    chosen = port or config.app.port
    url = f"http://127.0.0.1:{chosen}"
    typer.echo(f"AstroRadar is at {url}  (Ctrl-C to stop)")
    if not no_open:
        import threading
        import webbrowser

        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    uvicorn.run(create_app(config, factory), host="127.0.0.1", port=chosen, log_level="warning")


if __name__ == "__main__":
    app()
