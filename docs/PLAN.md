# AstroRadar plan

Last updated: 4 December 2026.

## Goals

1. **Stay current.** A daily digest of the arXiv announcement, ranked for one
   researcher, with a separate lane for remarkable work outside their field.
2. **Build memory.** A database of everything screened and read, growing into
   a base for analysis.
3. **Ground new results.** When a paper makes a claim, be able to set it
   against earlier measurements from the wider literature (ADS and beyond).
4. **Make it a pleasure to use.** An interactive app that is quick, visual and
   a little fun, not another list of abstracts.
5. **Stay portable.** Anyone can fork it and run it with their own model
   provider.

## Architecture

```
arXiv RSS ──► ingest ──► database ──► screen ──► digest ──► issue / app
                              ▲           │
  Zotero (taste, shelf) ──────┤           └─► deep read ──► claims ──► verify
  ADS / SciX (earlier work) ──┘
```

- **Scheduler and compute:** GitHub Actions. Nothing runs on a laptop.
- **Models:** any provider, through LiteLLM, chosen per stage in config.
- **Database:** SQLite by default, Postgres through `DATABASE_URL`.
- **Zotero:** a source of taste and the curated shelf. Not the database.
- **ADS:** queried on demand and cached, so the database grows around the
  topics that matter. The whole literature is not mirrored.

## Decisions

| Decision | Choice | Why |
|---|---|---|
| Inference | Direct provider APIs via LiteLLM | Predictable output, token accounting, no agent permissions |
| Ranking output | Three tiers plus a discovery flag | Models are poor at absolute 0–100 scores |
| Watchlist | Deterministic floor of `skim` | A paper surfaces if the model or the rules say so |
| Source for ingestion | arXiv RSS | Sanctioned, one request, carries announcement types |
| Full text | arXiv HTML, then TeX source, then PDF | Structure and tables survive |
| Verification | Source quote + evidence type + second-model check on numbers | String matching alone cannot catch misreadings |
| Structured data | Generic claim records for deeply read papers only | Provenance now, specialised catalogues later |
| Persistence in Actions | SQLite on a release asset | No extra account needed to start |
| App | Local FastAPI server, plain JavaScript page | Keyboard triage and animation without a build step; nothing to host |

## Build order

- [x] **1. Scaffold.** Layout, config, keys, schema, provider layer, CI.
- [x] **2. First pipeline.** RSS ingestion, abstract screening, watchlist,
      digest as Markdown, JSON and a GitHub issue.
- [ ] **3. Ranking.**
  - [x] Read-only Zotero survey (`astroradar zotero-survey`).
  - One interest profile per chosen Zotero collection, scored by best match.
  - Local embeddings computed in the Action, no provider needed.
  - Citation signal: the paper cites your work or several library items.
  - Novelty step: compare shortlisted papers with their nearest earlier
    neighbours and ask what is new.
  - Backtest against Zotero, using only items added before each date.
  - Recovery for fully missed days through the arXiv API.
- [ ] **4. App.**
  - [x] Local app (`astroradar serve`): radar, triage deck, list, paper
        workspace with figures and questions on the full text. Feedback
        (save, later, known, not for me) is stored from day one.
  - Distance on the radar from similarity to the library (needs step 3).
  - Claim chips and threads to cited library papers (need step 5).
  - Stored conversations, and one database shared with the Actions run.
- [ ] **5. Depth.** Full-text reads of top papers, claim records with quotes
      and evidence type, verification levels 1–3, ADS grounding and
      "compare with previous results".
- [ ] **6. Memory.** Catch-up since last visit, weekly synthesis, revision
      and publication tracking, writing mode over saved full texts.
- [ ] **7. Only if it earns it.** Living catalogues, quantitative
      comparisons, trends.

## The app

- **Radar home.** The reader is at the centre. Distance is how far a paper
  sits from their interests, the sector is its topic, brightness is
  importance. Bright blips far out are the discovery lane.
- **Triage deck.** One card at a time, keyboard-driven, ending in a cleared
  radar. Every decision becomes a training label.
- **Paper workspace.** Figures first. Claim chips show detection, limit or
  prediction with the source quote. Chat runs on the full text.
- **Threads.** Lines from a new paper to the library papers it cites or
  contradicts.

Built so far: a small custom front end over a local API. Streamlit was set
aside because it re-runs the script on every interaction, which fights
keyboard triage and animation. In this first version the ring a paper sits on
is its screening tier, not yet a measured distance from the reader's
interests, and the sector is its primary arXiv category.

## Known limits of what is built

- The RSS feed refreshes at midnight US Eastern, about four hours after the
  announcement. Parsing the listing page would bring the digest forward.
- Screening reads titles and abstracts only.
- A day on which both scheduled runs fail is not yet recovered automatically.
- Replacements are recorded but not screened again, and a paper keeps only its
  latest title and abstract. Rebuilding an old digest after a revision therefore
  shows the revised metadata. Per-version snapshots belong with revision
  tracking in step 6.
- The budget check bounds each call before sending it, using a pessimistic
  token estimate, so it can refuse a call that would in fact have fitted.
- The GitHub Models and local-model routes are configured but untested.
- Prompt caching covers the system message of each stage. It will matter most
  for full-text reads and paper chat, where the paper itself is the reused part.
- Schema changes so far are additive and applied by `ensure_columns` when the
  database opens (`llm_calls.cache_read_tokens`, `llm_calls.cache_write_tokens`).
  The app added one new table, `paper_texts`, which is created when the
  database opens. Anything that is not a new table or a new nullable or
  defaulted column needs real migrations.
- Full text comes from arXiv's HTML version only. A paper without one is
  answered from its abstract, and labelled so. The TeX and PDF fallbacks are
  not built.
- Questions are answered from the text and the figure captions. The model does
  not see the images.
- Figures are loaded by the browser straight from arXiv; they are not stored.
- Conversations live in the open page only. Nothing but the cost of each
  answer is stored.
- The app reads the local database. A laptop that was off misses days, because
  the RSS feed carries only the latest announcement; the Actions run keeps its
  own copy. Sharing one hosted database, or recovering missed days through the
  arXiv API, closes this.

## Open questions

- Which Zotero collections represent current research interests?
- The app now writes feedback, so the laptop and the Actions run need one
  database: hosted Postgres through `DATABASE_URL`, or keep them separate?
- Whether the app should also be hosted, and work on a phone.
