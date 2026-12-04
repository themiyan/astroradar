# AstroRadar

A personal daily arXiv radar. Every announcement day it reads the new papers in
your field, decides which ones deserve your attention and why, and keeps
everything in a database you own, so the record builds up into something you
can search and compare against when you write.

It is built to be forked: bring your own model provider, your own research
profile and your own arXiv categories. Nothing in the code is specific to
astronomy except the defaults.

> **Status: early.** Ingestion, abstract screening, the daily digest and a
> first version of the app work. Zotero-based ranking, claim extraction and
> the literature grounding are planned in [docs/PLAN.md](docs/PLAN.md).

## What it does today

1. **Ingests** the official arXiv RSS feed for your archive once a day. This
   step is deterministic: identifiers, versions and categories come only from
   arXiv, never from a model.
2. **Screens** every new and cross-listed abstract into `must_read`, `skim` or
   `archive`, with a one-sentence reason. A separate **discovery** flag marks
   remarkable work outside your interests.
3. **Applies a watchlist** of terms and authors. A match guarantees at least
   `skim`, whatever the model says.
4. **Writes a digest** as Markdown and JSON, and in GitHub Actions posts it as
   an issue in your repository, which also emails it to you.
5. **Opens as an app** on your own computer: a radar of the day, a keyboard
   triage deck, and a workspace per paper with its figures and questions
   answered from the full text.

If no model key is set, or the budget is reached, it still collects every
paper and lists them unscreened. It never spends past the caps in the config.

## Quick start (GitHub Actions, no laptop needed)

1. Create your own copy of this repository (fork it, or use it as a template).
   Keep it private if you want your digests private.
2. Make it yours. These two files are the only ones you need to change:
   - `config/profile.yaml`: your interests and watchlist. Start from
     `config/profile.example.yaml`.
   - `config/astroradar.yaml`: your arXiv feeds and model.
3. Add one model key under **Settings → Secrets and variables → Actions**
   (see the table below).
4. Open the **Actions** tab, choose **Daily radar** and press **Run workflow**.

After that it runs by itself on weekdays. Each run appears as an issue labelled
`digest`.

## Bring your own model

Models are chosen per stage in `config/astroradar.yaml` using
[LiteLLM](https://docs.litellm.ai/) model strings, so switching provider is a
one-line change.

| You have | Set this secret | Example `model` |
|---|---|---|
| An Anthropic API key (Claude Max and Team plans include API credit) | `ANTHROPIC_API_KEY` | `anthropic/claude-haiku-5-5` |
| An OpenAI API key | `OPENAI_API_KEY` | `openai/<model>` |
| A Google AI Studio key | `GEMINI_API_KEY` | `gemini/<model>` |
| An OpenRouter key | `OPENROUTER_API_KEY` | `openrouter/<vendor>/<model>` |
| Only a GitHub account | none: the workflow's own token is used | `github/<model>` (GitHub Models, rate-limited; not yet tested here) |
| A local model | none | `ollama/<model>` (local runs only) |

A chat subscription on its own is not API access. You need a key from the
provider's developer console, or one of the keyless options above.

## Run it locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

astroradar init            # checks config, database, profile and keys
astroradar run --no-llm    # ingest and list today's papers, no model needed
astroradar run             # full pipeline
astroradar status
```

Keys are read from the environment first. On macOS they can live in the
Keychain instead, so they never sit in a file:

```bash
security add-generic-password -s ANTHROPIC_API_KEY -a "$USER" -w
```

If you saved a key under a different service name, map it in
`config/astroradar.yaml` under `secrets.keychain`.

To copy your keys into the repository's secrets without them ever appearing on
screen (needs the [GitHub CLI](https://cli.github.com/)):

```bash
astroradar secrets-push
```

It reads each key from the environment or the Keychain, skips any it cannot
find, and never stores an empty value.

## The app

```bash
pip install -e ".[app]"
astroradar run      # make sure today's papers are stored and screened
astroradar serve    # opens http://127.0.0.1:8765
```

- **Radar.** Each paper is a mark. The ring is its tier (must-read at the
  centre, then skim, then everything else) and the sector is its arXiv
  category. Discovery papers are the white diamonds on the outside.
- **Triage.** One paper at a time: `S` save, `L` later, `K` known, `X` not for
  me, `U` undo. Every choice is stored; it will train the ranking.
- **List.** The whole day, searchable.
- **Paper workspace.** The figures and captions from arXiv's HTML version, and
  a question box. Questions are answered by the `ask` model in
  `config/astroradar.yaml` from the full text, and count against the same
  budget. The paper is the cached part of the prompt, so follow-up questions
  cost a fraction of the first. When arXiv has no HTML version the app says
  "Abstract only" and answers from the abstract.

The app listens on your computer only and reads the database configured there.
The GitHub Actions run keeps its own copy of the database, so the app shows
what `astroradar run` stored on this machine, unless both point at the same
hosted database through `DATABASE_URL`.

## Zotero

```bash
astroradar zotero-survey
```

reads your library's collections and item metadata and writes a summary to
`data/zotero_survey.json`, which is not committed. It is read-only: nothing in
your library changes. The numeric user id is looked up from the key.

## Where the data lives

AstroRadar keeps its own database. A reference manager such as Zotero holds
the few papers you chose to keep; AstroRadar has to remember every paper it
screened, what it decided and why, your feedback, and what it has spent.

- **Default:** a single SQLite file, `data/astroradar.db`. In GitHub Actions
  the file is stored between runs as an asset on a release tagged
  `astroradar-state`, with dated backups. No extra account is needed.
- **Hosted:** set a `DATABASE_URL` secret to any Postgres database. Use this
  once you want an app to read and write the same data from several devices.

Release assets are as visible as the repository. In a public repository, use
`DATABASE_URL` instead.

## Layout

```
config/            settings, research profile and watchlist (no secrets)
src/astroradar/    ingest/  llm/  screen.py  digest.py  db.py  cli.py
                   fulltext.py  ask.py  app/ (local server and page)
scripts/           state.sh (database persistence in Actions)
tests/             fixture-based tests, no network or keys needed
docs/PLAN.md       where this is going
```

## Development

```bash
ruff check . && pytest
```

Coding agents should read [AGENTS.md](AGENTS.md) first.

## Licence

MIT. arXiv metadata is used under arXiv's API terms of use.
