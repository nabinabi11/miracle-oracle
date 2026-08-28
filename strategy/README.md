# Oracle — internals

Detailed notes on the collection/synthesis pipeline. For the high-level overview
see the root `README.md`.

## Mission

Keep an always-current read on the AI industry — the state of things *now*, not
yesterday — plus a rolling ~6-month outlook. Official company channels
(Anthropic News, OpenAI News, Google AI Blog, DeepMind) outrank third-party
aggregators; fresher-by-substance replaces stale.

## Content dimensions

Every finding is tagged with one `dimension`:

- `direction` — where the industry is heading + big-lab announcements
- `tools` — notable models and tools worth trying
- `independence` — technological independence (open-source, self-hosted)
- `hardware` — chips / GPU / robotics

## Design principles

1. **One store** — every collector (scout, anticipator, news_digest, sitemap
   parsers) writes to a single `oracle.db` (SQLite + FTS5, `dimension` field).
2. **Cognitive synthesis, not lists** — queries return coherent narrative with
   conclusions, not raw DB dumps. Brief, outlook and synthesize build prose.
3. **Semantic layer** — vector search over the corpus (bring your own
   embeddings + vector store). Auto-index on insert; hybrid FTS5 + vector.
4. **Sources = a 24/7 pulse** — official company channels/sitemaps + open-source
   releases + aggregators. Official outranks aggregators.
5. **Chronology as history** — new does not erase old. Every record is dated;
   briefs show transitions ("was X in April → became Y after Z").
6. **A line through time** — week-over-week / month-over-month comparison of
   trajectories, not just point-in-time snapshots.

## Components

- **scout** (`oracle_scout.py`, daily) — walks the source list, pulls new
  videos/posts (last 24h), fetches transcripts (Apify), scores each item with an
  LLM, writes worthwhile ones to `daily-raw/YYYY-MM-DD.md` and the DB. Urgent
  items trigger an immediate Telegram alert.
- **anticipator** (`oracle_anticipator.py`, every 15 min) — finds upcoming
  streams (`search.list?eventType=upcoming`), queues them, and captures the
  transcript the moment it's available (rather than waiting for the daily scout).
- **digest** (`oracle_digest.py`, weekly) — reads the week's `daily-raw/`,
  produces analysis (what shipped, how agent task-horizons shifted, leader
  quotes, week-over-week comparison), updates `insights.md` and `dashboard.md`.

## Folder layout

| Path | Purpose |
|---|---|
| `sources.json` | Source registry (RSS URLs / channel IDs) |
| `daily-raw/YYYY-MM-DD.md` | Raw findings per day |
| `weekly-digest/YYYY-WNN.md` | Weekly analysis |
| `insights.md` | Accumulated strategic insights |
| `dashboard.md` | Snapshot of current trends |
| `transcripts/{date}_{video_id}.{json,md}` | YouTube transcript archive |
| `pending/release-queue.json` | Announced-stream queue (anticipator) |

## Delivery

- Urgent findings → Telegram immediately.
- Weekly digest → Telegram + `weekly-digest/` file.
- Daily scout report → logs only (noise minimization).
