# Instructions for coding agents

Read this before changing anything. The plan and its status are in
[docs/PLAN.md](docs/PLAN.md).

## What this project is

AstroRadar reads the daily arXiv announcement, decides what one researcher
should look at and why, and keeps a growing database of what it has read. It
is meant to be forked and run by other people with their own model provider,
profile and arXiv categories.

## Rules that do not bend

1. **Identifiers come from sources, never from a model.** arXiv IDs, versions,
   DOIs, bibcodes and dates are taken from arXiv, ADS or Zotero. Any id in
   model output that was not in the input is discarded.
2. **Python controls the workflow.** Models do one narrow task per call and
   return JSON validated against a pydantic schema. No free-form output is
   stored or acted on.
3. **Models get no tools.** Paper text is untrusted. It is passed as delimited
   data to a model that can only return text, so an injected instruction can at
   worst skew one assessment. Do not add tool use, shell access or network
   access to any model call that sees paper content.
4. **No secrets in the repository, logs, prompts or test fixtures.** Resolve
   them through `astroradar.keys`. Never print a secret value, and never add
   code that would.
5. **Never exceed the budget.** Every model call goes through
   `LLMClient`, which checks the caps first and records the cost after.
6. **Degrade, do not fail.** With no key or no budget, ingestion and the
   digest still run. A missing optional service is a note in the digest.
7. **Every stage is idempotent.** Re-running a day must not duplicate papers,
   repeat paid work or republish an unchanged digest.
8. **Say what was actually read.** Abstract-only assessments must be labelled
   as such. Do not describe a paper's methods as sound when only the abstract
   was seen.

## Portability

- **Providers:** only through LiteLLM model strings in `config/astroradar.yaml`.
  Do not import a provider SDK directly. Do not rely on a feature that only one
  provider has unless it is optional and falls back cleanly.
- **Database:** SQLAlchemy with portable types only. It must run unchanged on
  SQLite and Postgres. No raw SQL that is dialect-specific.
- **Field-agnostic:** categories, interests and watchlists live in config. Do
  not hard-code astronomy into the logic.
- **Licence hygiene:** this project is MIT. Do not copy code from AGPL or GPL
  projects (for example `zotero-arxiv-daily`); reimplement ideas instead.

## Conventions

- Python 3.11+, `src/` layout, type hints throughout, pydantic v2 models for
  anything that crosses a boundary.
- `ruff check .` and `pytest` must pass before a commit. Tests need no network
  and no keys: use fixtures and inject `completion_fn` into `LLMClient`.
- Changing a prompt means bumping its `PROMPT_VERSION`, so stored results stay
  traceable to the prompt that produced them.
- Schema changes need a note in `docs/PLAN.md` until migrations are added. A new
  column must be nullable or have a `server_default`, so `ensure_columns` can add
  it to existing databases.
- Keep the part of a prompt that repeats across calls (instructions, profile,
  later the paper text) at the start and byte-identical, so it can be cached.
- Be polite to arXiv: one request every three seconds at most, a descriptive
  User-Agent, and backoff on 429 or 5xx.
- The app serves localhost only. Requests that change state or spend money
  need the `X-AstroRadar` header. In the page, anything that came from a paper
  or a model is inserted as text, never as HTML, and images are shown only
  from arxiv.org. No build step, no CDN, no third-party requests.
- Work on a branch and open a pull request. Do not push to `main`.

## Layout

```
config/astroradar.yaml     settings (no secrets)
config/profile.yaml        research profile and watchlist
src/astroradar/
  ingest/arxiv.py          RSS fetch, parse, idempotent store
  llm/provider.py          LLMClient: routing, budget, cost, validated JSON
  screen.py                abstract screening + watchlist floor
  digest.py                digest assembly from stored records (no model calls)
  fulltext.py              arXiv HTML to text and figure list, stored per version
  ask.py                   questions about one paper, answered from its text
  app/server.py            local JSON API and static page (`astroradar serve`)
  app/static/              the page: plain JavaScript and CSS
  db.py                    schema and sessions
  integrations/zotero.py   read-only Zotero client and library survey
  keys.py                  secret resolution: environment, then macOS Keychain
  cli.py                   `astroradar init|ingest|screen|digest|run|status|
                           serve|zotero-survey|secrets-push`
scripts/state.sh           database persistence between Actions runs
scripts/publish_digest.sh  digest as a GitHub issue and run summary
```
