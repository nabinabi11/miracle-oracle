# Miracle Oracle

> Part of **Miracle Maker** — a family of open-source AI-agent tools.

Miracle Oracle is an autonomous pipeline that watches the AI industry, extracts
what matters, stores it in a searchable knowledge base, and synthesizes strategic
briefs, outlooks and testable predictions.

It grew from a single news digester into a multi-stage system with a SQLite/FTS5
store, a vector layer for semantic search, and a predictive/calibration loop —
see the commit history for the real, dated evolution.

## Pipeline

1. **scout** (`oracle_scout.py`) — pulls new videos/posts from configured
   YouTube channels, blogs (RSS) and sitemaps; fetches transcripts (Apify),
   scores each item's strategic value with an LLM.
2. **store** (`oracle_db.py`) — SQLite + FTS5, idempotent UPSERT by URL,
   `dimension` classification (direction / tools / hardware / independence …).
3. **vector layer** (`oracle_vector.py`) — embeddings + hybrid (FTS5 + vector)
   search over the corpus.
4. **synthesis** (`oracle_synthesize.py`, `oracle_strategist.py`) — cognitive
   synthesis across findings; briefs, outlooks.
5. **predictive layer** (`oracle_predictions.py`, `oracle_calibrate.py`) —
   testable predictions with a running track record.
6. **digests** (`oracle_digest.py`, `news_digest.py`) — periodic summaries,
   optional Telegram delivery.

## Shared harness

`agent_utils.py` is the small shared harness the modules run on: an LLM client
(`call_claude`), a Telegram sender (`send_text` / `send_voice`), an env loader,
time helpers and proxy setup. It is bundled here and shared with sibling
**Miracle Maker** projects (e.g. Soberdriver) — they grow from the same root.

## Configuration

Copy `.env.example` → `.env` and fill in keys (Anthropic, YouTube Data API,
Apify; Telegram optional). Copy `strategy/sources.example.json` →
`strategy/sources.json` and edit sources for your niche — defaults are the
official channels/blogs of the top AI labs.

Data location is set by `ORACLE_HOME` (default `~/.oracle`).

```bash
pip install -r requirements.txt
cp .env.example .env            # fill in keys
cp strategy/sources.example.json strategy/sources.json
python scripts/oracle_scout.py  # first collection run
```

## License

MIT — see [LICENSE](LICENSE).
