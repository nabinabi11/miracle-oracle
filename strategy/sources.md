# Sources

Registry of channels and blogs to monitor. Runtime lives in `sources.json`
(copy from `sources.example.json`); this file documents the format and defaults.

## Dimensions

Each source is tagged with one `dimension`:

- `direction` — where the industry is heading + big-lab announcements
- `tools` — notable models/tools to try
- `independence` — technological independence (open-source, self-hosted)
- `hardware` — chips / GPU / robotics

## YouTube (via RSS, no API key needed for the feed)

Feed URL format: `https://www.youtube.com/feeds/videos.xml?channel_id=UCXXX`.
Default set = official channels of the top AI labs (Anthropic, OpenAI, Google
DeepMind, Google) plus a few high-signal researchers/conferences. Find a
`channel_id` in a channel page's source: `<meta itemprop="channelId" ...>`.

## Blogs (RSS)

Default set = official lab blogs (OpenAI News, Google AI, Google DeepMind).

## Sitemap sources (for sites without RSS)

Parsed by `fetch_sitemap_recent()` in `oracle_scout.py`: download `sitemap.xml`
→ filter by `lastmod` and `path_patterns` → fetch each fresh page → extract
`og:title` and `<article>` → treat as a blog item. Default: Anthropic News
(`/news/`, `/engineering/`).

## Telegram (via `news_digest.py`)

`news_digest.py` collects the last 24h of posts from a list of channels you
configure. Each pick is written to `oracle.db` with `dimension='tools'`. Add
your own channels in `sources.json` under `telegram`.

## Hardware (dimension=hardware)

Optional channels for chips/GPU/robotics (NVIDIA, AMD, Boston Dynamics, Figure,
1X, Unitree, Tesla, etc.). Scout writes them with `dimension='hardware'` and
digests keep a separate section.

## Notes

- If an RSS feed doesn't respond, the source is skipped — collection never
  crashes on a single bad feed.
- Transcripts are fetched via an Apify actor
  (`pintostudio/youtube-transcript-scraper`); token in `.env` as
  `APIFY_API_TOKEN`. Large transcripts (>30K chars) are passed to the LLM by
  path so it can read them directly.

## Future sources

Company LinkedIn pages, Substacks (Latent Space, Stratechery), tag-based RSS,
and X/Twitter (via a scraping proxy) are natural extensions.
