#!/usr/bin/env python3
"""
Oracle Scout — daily collection of strategic insights from AI-industry sources.

Pipeline:
1. Iterates over the list of YouTube channels and blogs from strategy/sources.md
2. Pulls new videos/posts from the last 24h via RSS
3. For YouTube — fetches metadata via Data API v3 + transcript via Apify (pintostudio actor)
4. The transcript is saved to strategy/transcripts/{date}_{video_id}.{json,md}
5. For each item — Claude (opus) evaluates strategic value.
   If the transcript is large (>30K chars) — Claude gets the file path and reads it itself.
6. Anything worthwhile → written to strategy/daily-raw/YYYY-MM-DD.md
7. VERY IMPORTANT (priority high/urgent) → instant TG message to the user

Runs daily at 08:00 MSK via oracle-scout.timer.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import (
    PERSONAL_DIR,
    MSK,
    call_claude,
    datetime_context,
    load_env,
    log_msg,
    now_msk,
    send_text,
    setup_proxy,
)
import oracle_db

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
STATE_FILE = PERSONAL_DIR / "scripts" / "oracle-state.json"
STRATEGY_DIR = PERSONAL_DIR / "strategy"
DAILY_RAW_DIR = STRATEGY_DIR / "daily-raw"
TRANSCRIPTS_DIR = STRATEGY_DIR / "transcripts"
SOURCES_FILE = STRATEGY_DIR / "sources.md"

APIFY_TRANSCRIPT_ACTOR = "pintostudio~youtube-transcript-scraper"

# YouTube channels — list of (name, channel_id, priority, dimension)
# DEFAULTS — fallback used when strategy/sources.json is unavailable/corrupt (see _load_sources below).
YOUTUBE_CHANNELS_DEFAULT = [
    # direction — industry and announcements from the big players
    ("Anthropic", "UCrDwWp7EBBv4NwvScIpBDOA", "high", "direction"),
    ("OpenAI", "UCXZCJLdBC09xxGZ6gcdrc6A", "high", "direction"),
    ("Google DeepMind", "UCP7jMXSY2xbc3KCAE0MHQ-A", "high", "direction"),
    ("Andrej Karpathy", "UCPk8m_r6fkUSYmvgCBwq-sw", "medium", "direction"),
    ("Lex Fridman Podcast", "UCSHZKyawb77ixDdsGog4iWA", "medium", "direction"),
    ("AI Engineer", "UCLKPca3kwwd-B59HNr-_lvA", "medium", "direction"),
    # hardware — Phase 2 monitoring (GPU / chips / robotics)
    ("NVIDIA", "UCHuiy8bXnmK5nisYHUd1J5g", "medium", "hardware"),
    ("NVIDIA Developer", "UCBHcMCGaiJhv-ESTcWGJPcw", "medium", "hardware"),
    ("AMD", "UCHQDjDDW8w2RieO-IuqYlyg", "medium", "hardware"),
    ("Boston Dynamics", "UC7vVhkEfw4nOGp8TyDk7RcQ", "medium", "hardware"),
    ("Figure AI", "UCYlq-KmwPjc1DtsGmthFqSQ", "medium", "hardware"),
    ("1X Technologies", "UCSCB0UN0Xh4UD9YxtzcjLvg", "medium", "hardware"),
    ("Unitree Robotics", "UCsMbp4V8oxzHCMdOUP-3oWw", "medium", "hardware"),
    ("Tesla", "UC5WjFrtBdufl6CZojX3D8dQ", "medium", "hardware"),
]

# Blog RSS feeds — list of (name, url, priority, dimension)
# NB: Anthropic news/engineering RSS — 404. Wired in via SITEMAPS below (sitemap.xml + page parsing).
BLOGS_DEFAULT: list[tuple[str, str, str, str]] = [
    # direction — official news from the leaders (priority HIGHER than tg aggregators)
    ("OpenAI News", "https://openai.com/news/rss.xml", "high", "direction"),
    ("Google AI Blog", "https://blog.google/technology/ai/rss/", "high", "direction"),
    ("Google DeepMind Blog", "https://deepmind.google/blog/rss.xml", "high", "direction"),
    # hardware
    ("NVIDIA Blog", "https://blogs.nvidia.com/feed/", "medium", "hardware"),
]

# Sitemap-based sources — for sites without RSS (Anthropic).
# Format: (name, sitemap_url, path_patterns, priority, dimension)
# path_patterns — list of URL prefixes we care about.
SITEMAPS_DEFAULT: list[tuple[str, str, list[str], str, str]] = [
    ("Anthropic News", "https://www.anthropic.com/sitemap.xml",
     ["/news/", "/engineering/"], "high", "direction"),
]


# Sources come from strategy/sources.json (edited by oracle_sources.py / a cadre).
# If the file is unavailable or empty — fall back to the built-in DEFAULTS above.
def _load_sources():
    try:
        import oracle_sources
        yt = oracle_sources.youtube() or YOUTUBE_CHANNELS_DEFAULT
        bl = oracle_sources.blogs() or BLOGS_DEFAULT
        sm = oracle_sources.sitemaps() or SITEMAPS_DEFAULT
        return yt, bl, sm
    except Exception as e:
        log_msg(LOG_FILE, f"⚠️ sources.json unavailable ({e}) — using built-in DEFAULTS")
        return YOUTUBE_CHANNELS_DEFAULT, BLOGS_DEFAULT, SITEMAPS_DEFAULT


YOUTUBE_CHANNELS, BLOGS, SITEMAPS = _load_sources()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 oracle-scout"
}


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def _trigger_brief(reason: str):
    """Asynchronously re-run oracle_brief.py — keep the L1 snapshot fresh."""
    _log(f"🔄 brief auto-rebuild trigger: {reason}")
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).parent / "oracle_brief.py")],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        _log(f"brief trigger failed: {e}")


# ---------------------------------------------------------------------------
# State management — to avoid double-processing already seen items
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Phase 1: Fetch new items from sources
# ---------------------------------------------------------------------------

def fetch_youtube_channel(channel_id: str, hours: int = 24) -> list[dict]:
    """Fetch new YouTube videos via RSS feed (no API key needed).

    YouTube occasionally returns 404/5xx on RSS during burst requests,
    so we retry with backoff. See logs from 14/17.05.2026.
    """
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    backoffs = [3, 7, 15]
    last_err = None
    resp = None
    for delay in [0] + backoffs:
        if delay:
            time.sleep(delay)
            _log(f"fetch yt {channel_id}: retry after {delay}s ({last_err})")
        try:
            r = requests.get(url, timeout=20, headers=HEADERS)
            if r.status_code in (404, 429, 500, 502, 503, 504):
                last_err = f"HTTP {r.status_code}"
                continue
            r.raise_for_status()
            resp = r
            break
        except Exception as e:
            last_err = str(e)
    if resp is None:
        _log(f"fetch yt {channel_id}: gave up after {len(backoffs)+1} attempts — {last_err}")
        return []

    feed = feedparser.parse(resp.content)
    cutoff = now_msk() - timedelta(hours=hours)
    items = []

    for entry in feed.entries:
        try:
            pub_str = entry.get("published") or entry.get("updated")
            if not pub_str:
                continue
            pub_dt = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc).astimezone(MSK)
            if pub_dt < cutoff:
                continue

            video_id = entry.yt_videoid if hasattr(entry, "yt_videoid") else entry.id.split(":")[-1]
            items.append({
                "id": f"yt:{video_id}",
                "type": "youtube",
                "video_id": video_id,
                "title": entry.title,
                "url": entry.link,
                "published": pub_dt.isoformat(),
                "summary": entry.get("summary", "")[:500],
            })
        except Exception as e:
            _log(f"parse yt entry: {e}")
            continue

    return items


def fetch_youtube_metadata_batch(video_ids: list[str], api_key: str) -> dict[str, dict]:
    """Fetch full metadata (description, tags, duration, stats) via YouTube Data API v3.

    Returns dict {video_id: {"description": "...", "tags": [...], "duration": "...", "view_count": int}}.
    1 request = up to 50 videos = 1 quota unit (free limit 10K/day).
    """
    if not video_ids or not api_key:
        return {}

    result = {}
    # Batch up to 50 ids per request
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i:i + 50]
        url = (
            "https://www.googleapis.com/youtube/v3/videos"
            f"?part=snippet,contentDetails,statistics"
            f"&id={','.join(batch)}&key={api_key}"
        )
        try:
            resp = requests.get(url, timeout=20)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            _log(f"yt data api batch: {e}")
            continue

        for item in data.get("items", []):
            vid = item["id"]
            sn = item.get("snippet", {})
            cd = item.get("contentDetails", {})
            st = item.get("statistics", {})
            result[vid] = {
                "description": sn.get("description", ""),
                "tags": sn.get("tags", []),
                "duration": cd.get("duration", ""),
                "view_count": int(st.get("viewCount", 0)) if st.get("viewCount") else 0,
                "like_count": int(st.get("likeCount", 0)) if st.get("likeCount") else 0,
            }

    return result


def fetch_blog_feed(url: str, hours: int = 48) -> list[dict]:
    """Fetch new blog posts via RSS. Wider window since blogs less frequent."""
    try:
        resp = requests.get(url, timeout=20, headers=HEADERS)
        resp.raise_for_status()
    except Exception as e:
        _log(f"fetch blog {url}: {e}")
        return []

    feed = feedparser.parse(resp.content)
    cutoff = now_msk() - timedelta(hours=hours)
    items = []

    for entry in feed.entries:
        try:
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                pub_dt = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc).astimezone(MSK)
            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                pub_dt = datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc).astimezone(MSK)
            else:
                continue

            if pub_dt < cutoff:
                continue

            entry_id = entry.get("id") or entry.get("link")
            items.append({
                "id": f"blog:{entry_id}",
                "type": "blog",
                "title": entry.title,
                "url": entry.link,
                "published": pub_dt.isoformat(),
                "summary": entry.get("summary", "")[:2000],
            })
        except Exception as e:
            _log(f"parse blog entry: {e}")
            continue

    return items


SITEMAP_LOC_RE = re.compile(r"<url>\s*<loc>([^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>", re.MULTILINE)
HTML_OG_TITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"')
HTML_OG_DESC_RE = re.compile(r'<meta\s+property="og:description"\s+content="([^"]+)"')
HTML_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
HTML_ARTICLE_RE = re.compile(r"<article[^>]*>(.*?)</article>", re.S)
HTML_TAG_RE = re.compile(r"<[^>]+>")


def fetch_sitemap_recent(
    name: str, sitemap_url: str, path_patterns: list[str], hours: int = 48
) -> list[dict]:
    """Parse sitemap.xml, return items for URLs with lastmod < cutoff and path matching patterns.

    Each item is lightweight: {id, type, title=URL_slug, url, published, summary}.
    Full content is pulled via fetch_sitemap_page() during analysis.
    """
    try:
        resp = requests.get(sitemap_url, timeout=30, headers=HEADERS)
        resp.raise_for_status()
    except Exception as e:
        _log(f"fetch sitemap {name}: {e}")
        return []

    cutoff = now_msk() - timedelta(hours=hours)
    items = []
    for url, lastmod in SITEMAP_LOC_RE.findall(resp.text):
        if not any(p in url for p in path_patterns):
            continue
        try:
            lm_dt = datetime.fromisoformat(lastmod.replace("Z", "+00:00")).astimezone(MSK)
        except Exception:
            continue
        if lm_dt < cutoff:
            continue

        slug = url.rstrip("/").rsplit("/", 1)[-1]
        items.append({
            "id": f"sitemap:{url}",
            "type": "sitemap",
            "title": slug.replace("-", " ").title(),  # draft title before parsing the page
            "url": url,
            "published": lm_dt.isoformat(),
            "summary": "",  # filled in after fetch_sitemap_page
        })
    return items


def fetch_sitemap_page(url: str) -> tuple[str | None, str | None]:
    """Load the HTML page and extract (title, summary).

    title — from og:title (preferred) or <title>.
    summary — from <article> (flat text, up to 3KB) or og:description.
    """
    try:
        resp = requests.get(url, timeout=30, headers=HEADERS)
        resp.raise_for_status()
    except Exception as e:
        _log(f"fetch sitemap-page {url}: {e}")
        return None, None

    html_text = resp.text

    title = None
    m = HTML_OG_TITLE_RE.search(html_text)
    if m:
        title = m.group(1).strip()
    else:
        m = HTML_TITLE_RE.search(html_text)
        if m:
            title = m.group(1).strip().split(" \\ ")[0].split(" | ")[0].strip()

    summary = ""
    art = HTML_ARTICLE_RE.search(html_text)
    if art:
        body = HTML_TAG_RE.sub(" ", art.group(1))
        body = re.sub(r"\s+", " ", body).strip()
        if body:
            summary = body[:3000]
    if not summary:
        m = HTML_OG_DESC_RE.search(html_text)
        if m:
            summary = m.group(1).strip()[:1000]

    return title, summary


def fetch_youtube_transcript_apify(video_id: str, apify_token: str) -> list[dict] | None:
    """Get transcript snippets via Apify pintostudio actor.

    Returns list of {"start": "...", "dur": "...", "text": "..."} or None on failure.
    The Apify actor works through its own proxy infrastructure and bypasses the YouTube IP block.
    """
    if not apify_token:
        return None

    url = (
        f"https://api.apify.com/v2/acts/{APIFY_TRANSCRIPT_ACTOR}"
        f"/run-sync-get-dataset-items?token={apify_token}"
    )
    payload = {"videoUrl": f"https://www.youtube.com/watch?v={video_id}"}

    try:
        resp = requests.post(url, json=payload, timeout=180)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        _log(f"apify transcript {video_id}: {type(e).__name__}: {e}")
        return None

    if not isinstance(data, list) or not data:
        _log(f"apify transcript {video_id}: empty response")
        return None

    snippets = data[0].get("data") if isinstance(data[0], dict) else None
    if not isinstance(snippets, list) or not snippets:
        _log(f"apify transcript {video_id}: no snippets in response")
        return None

    return snippets


def _format_seconds(s: float) -> str:
    """Format seconds as [HH:MM:SS] or [MM:SS] for compact reading."""
    s = int(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def save_transcript(
    video_id: str,
    item_title: str,
    item_url: str,
    snippets: list[dict],
    date_str: str,
) -> tuple[Path, Path, str]:
    """Persist transcript as raw JSON + flat MD with timestamps.

    Returns (json_path, md_path, full_text).
    """
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = TRANSCRIPTS_DIR / f"{date_str}_{video_id}.json"
    md_path = TRANSCRIPTS_DIR / f"{date_str}_{video_id}.md"

    json_path.write_text(json.dumps(snippets, ensure_ascii=False, indent=2))

    md_lines = [
        f"# {item_title}",
        f"",
        f"- URL: {item_url}",
        f"- Video ID: {video_id}",
        f"- Snippets: {len(snippets)}",
        f"",
        "---",
        "",
    ]
    full_text_parts = []
    for s in snippets:
        start = s.get("start", "0")
        try:
            ts = _format_seconds(float(start))
        except (TypeError, ValueError):
            ts = "00:00"
        text = (s.get("text") or "").strip().replace("\n", " ")
        if not text:
            continue
        md_lines.append(f"[{ts}] {text}")
        full_text_parts.append(text)

    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    full_text = " ".join(full_text_parts)

    return json_path, md_path, full_text


# ---------------------------------------------------------------------------
# Phase 2: Analyze with Claude — strategic value check
# ---------------------------------------------------------------------------

ANALYSIS_PROMPT_TEMPLATE = """You are the Oracle, a strategic AI-industry scout for the user.

Your task is to assess whether this material has any strategic value.

TOPICS THAT ARE VALUABLE:
- Changes in task horizon (how long agents can work autonomously)
- New architectural patterns for agents (memory, orchestration, dreaming, outcomes)
- New models and their capabilities (Claude, GPT, Gemini, opensource)
- Metrics from production AI deployments at large companies
- Predictions from the leaders (Dario, Sam, Demis, etc.) for the next 1-3 years
- Changes in the developer role, MLOps, LLM infrastructure
- Opensource alternatives to Anthropic/OpenAI (DeepSeek, Qwen, GLM, etc.)
- Business metrics of AI startups (revenue, growth, one-person unicorn)
- Interfaces of the future (computer use, AR, robotics + AI)

NOT VALUABLE:
- Generic marketing material
- Tutorials for beginners
- Old news in a new wrapper

SOURCE: {source_name} ({priority} priority)
TITLE: {title}
URL: {url}
DATE: {published}

{content_block}

---

Return a SINGLE JSON object (with no surrounding text):
{{
  "valuable": true/false,
  "priority": "low" | "medium" | "high" | "urgent",
  "category": "task_horizon" | "agentic" | "models" | "business" | "industry" | "tools" | "other",
  "summary_ru": "2-3 sentences in Russian on the essence",
  "key_facts": ["fact 1", "fact 2"],
  "quotes": ["direct quote if any"],
  "what_it_means": "one line: what this means for a developer of AI agents in production"
}}

Priority rating rules:
- "urgent" — a major announcement from Anthropic/OpenAI/Google, a breakthrough model, a significant shift in task horizon. This needs to be known TODAY, not on Thursday.
- "high" — a significant product announcement, important production metrics
- "medium" — an interesting pattern or a new model without loud claims
- "low" — minor, can be covered in the weekly digest

If valuable=false — all the other fields may be empty/default."""


INLINE_CONTENT_LIMIT = 30000  # chars; beyond this — pass the transcript file path instead


def analyze_item(
    item: dict,
    source_name: str,
    priority: str,
    content: str,
    transcript_path: Path | None = None,
) -> dict | None:
    """Ask Claude to evaluate strategic value. Returns parsed JSON or None.

    If transcript_path is set and the content is long — Claude gets the path and reads the file itself
    (via the Read tool in the CLI). This makes it possible to analyze multi-hour streams.
    """
    use_file_ref = (
        transcript_path is not None
        and content
        and len(content) > INLINE_CONTENT_LIMIT
    )

    if use_file_ref:
        content_block = (
            f"CONTENT:\n"
            f"The full transcript is saved in the file: {transcript_path}\n"
            f"Size: {len(content)} characters (~{len(content) // 4} tokens).\n"
            f"Read the whole file via the Read tool and analyze it."
        )
        max_turns = 6
        timeout = 360
    else:
        body = content[:INLINE_CONTENT_LIMIT] if content else "(no content, title only)"
        content_block = f"CONTENT (summary/transcript):\n{body}"
        max_turns = 3
        timeout = 180

    prompt = ANALYSIS_PROMPT_TEMPLATE.format(
        source_name=source_name,
        priority=priority,
        title=item["title"],
        url=item["url"],
        published=item["published"],
        content_block=content_block,
    )

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=max_turns,
        timeout=timeout,
        log_file=LOG_FILE,
    )

    if not result:
        return None

    # Extract JSON from result (Claude may wrap it in ```)
    json_match = re.search(r"\{.*\}", result, re.DOTALL)
    if not json_match:
        _log(f"no JSON in claude response for {item['id']}")
        return None

    try:
        return json.loads(json_match.group())
    except json.JSONDecodeError as e:
        _log(f"JSON parse {item['id']}: {e}")
        return None


# ---------------------------------------------------------------------------
# Phase 3: Persist to daily-raw + send urgent
# ---------------------------------------------------------------------------

def append_to_daily_raw(date_str: str, source_name: str, item: dict, analysis: dict):
    """Append finding to today's daily-raw file."""
    DAILY_RAW_DIR.mkdir(parents=True, exist_ok=True)
    file_path = DAILY_RAW_DIR / f"{date_str}.md"

    is_new = not file_path.exists()

    priority_emoji = {
        "urgent": "🚨",
        "high": "🔥",
        "medium": "⭐",
        "low": "•",
    }.get(analysis.get("priority", "low"), "•")

    block = []
    if is_new:
        block.append(f"# Oracle — summary for {date_str}\n")
        block.append(f"_Generated {now_msk().strftime('%H:%M MSK')}_\n")

    block.append(f"\n## {priority_emoji} {item['title']}\n")
    block.append(f"**Source:** {source_name}\n")
    block.append(f"**URL:** {item['url']}\n")
    block.append(f"**Date:** {item['published']}\n")
    block.append(f"**Category:** {analysis.get('category', 'other')}\n")
    block.append(f"**Priority:** {analysis.get('priority', 'low')}\n\n")
    block.append(f"**Essence:** {analysis.get('summary_ru', '')}\n\n")

    facts = analysis.get("key_facts") or []
    if facts:
        block.append("**Facts:**\n")
        for f in facts:
            block.append(f"- {f}\n")
        block.append("\n")

    quotes = analysis.get("quotes") or []
    if quotes:
        block.append("**Quotes:**\n")
        for q in quotes:
            block.append(f"> {q}\n")
        block.append("\n")

    block.append(f"**What it means:** {analysis.get('what_it_means', '')}\n")
    block.append("\n---\n")

    with open(file_path, "a", encoding="utf-8") as f:
        f.write("".join(block))


async def send_urgent_alert(bot_token: str, chat_id: str, source_name: str, item: dict, analysis: dict):
    """Send an instant TG message for urgent priority."""
    msg = (
        f"🚨 <b>Oracle: urgent insight</b>\n\n"
        f"<b>{item['title']}</b>\n"
        f"📡 {source_name}\n"
        f"🔗 {item['url']}\n\n"
        f"<b>Essence:</b> {analysis.get('summary_ru', '')}\n\n"
    )
    facts = analysis.get("key_facts") or []
    if facts:
        msg += "<b>Facts:</b>\n"
        for f in facts[:5]:
            msg += f"├ {f}\n"
        msg += "\n"
    quotes = analysis.get("quotes") or []
    if quotes:
        msg += f"<i>«{quotes[0]}»</i>\n\n"

    what = analysis.get("what_it_means", "")
    if what:
        msg += f"💡 <b>What it means:</b> {what}\n"

    await send_text(bot_token, chat_id, msg)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main():
    env = load_env()
    setup_proxy(env)
    # Telegram alerts are opt-in; only urgent items are pushed here.
    # Findings accumulate in daily-raw + oracle.db; notifications are delegated to a separate notifier.
    bot_token = None
    youtube_api_key = env.get("YOUTUBE_API_KEY")
    apify_token = env.get("APIFY_API_TOKEN")
    chat_id = "TELEGRAM_CHAT_ID"

    _log("alerts OFF — Oracle writes to the DB; notifications handled by a separate notifier")
    if not youtube_api_key:
        _log("no YOUTUBE_API_KEY — using only RSS summaries (truncated)")
    if not apify_token:
        _log("no APIFY_API_TOKEN — transcripts disabled, falling back to descriptions")

    _log("=== oracle scout start ===")
    t0 = time.time()

    state = load_state()
    seen = set(state.get("seen", []))
    today = now_msk().strftime("%Y-%m-%d")

    found = 0
    urgent_found = 0
    new_seen = set(seen)

    # YouTube channels
    for ch_idx, (name, channel_id, priority, dimension) in enumerate(YOUTUBE_CHANNELS):
        if ch_idx > 0:
            time.sleep(3)  # spread channels apart to avoid hitting the YouTube rate limit
        items = fetch_youtube_channel(channel_id, hours=26)
        _log(f"yt {name} [{dimension}]: {len(items)} items")

        # Filter unseen and batch-fetch metadata (descriptions etc) via YouTube Data API
        new_items = [it for it in items if it["id"] not in seen]
        if new_items and youtube_api_key:
            metadata = fetch_youtube_metadata_batch(
                [it["video_id"] for it in new_items], youtube_api_key
            )
            for it in new_items:
                meta = metadata.get(it["video_id"])
                if meta:
                    it["description"] = meta.get("description", "")
                    it["duration"] = meta.get("duration", "")
                    it["view_count"] = meta.get("view_count", 0)
                    _log(f"yt-data {it['video_id']}: desc={len(it['description'])}ch, views={it['view_count']}")

        for item in new_items:
            new_seen.add(item["id"])

            transcript_path = None
            transcript_text = None
            if apify_token:
                snippets = fetch_youtube_transcript_apify(item["video_id"], apify_token)
                if snippets:
                    _, transcript_path, transcript_text = save_transcript(
                        item["video_id"],
                        item["title"],
                        item["url"],
                        snippets,
                        today,
                    )
                    _log(
                        f"transcript {item['video_id']}: {len(snippets)} snippets, "
                        f"{len(transcript_text)} chars → {transcript_path.name}"
                    )

            description = item.get("description", "")
            content = (
                transcript_text
                or description
                or item.get("summary", "")
                or item.get("title", "")
            )
            if not transcript_text:
                if description:
                    _log(f"fallback: YT Data API description for {item['video_id']} ({len(description)} chars)")
                else:
                    _log(f"no transcript/description for {item['video_id']}, using summary/title only")

            analysis = analyze_item(item, name, priority, content, transcript_path=transcript_path)
            if not analysis:
                continue

            if not analysis.get("valuable"):
                continue

            append_to_daily_raw(today, name, item, analysis)
            try:
                oracle_db.insert_finding(
                    item, source_name=name, source_type="youtube",
                    analysis=analysis,
                    transcript_path=transcript_path,
                    captured_via="scout",
                    dimension=dimension,
                )
            except Exception as e:
                _log(f"oracle_db scout-yt {item['id']}: {e}")
            found += 1

            if analysis.get("priority") == "urgent" and bot_token:
                try:
                    await send_urgent_alert(bot_token, chat_id, name, item, analysis)
                    urgent_found += 1
                except Exception as e:
                    _log(f"send_urgent {item['id']}: {e}")

    # Blog feeds
    for name, url, priority, dimension in BLOGS:
        items = fetch_blog_feed(url, hours=50)
        _log(f"blog {name} [{dimension}]: {len(items)} items")

        for item in items:
            if item["id"] in seen:
                continue
            new_seen.add(item["id"])

            content = item.get("summary", "")
            analysis = analyze_item(item, name, priority, content)
            if not analysis:
                continue

            if not analysis.get("valuable"):
                continue

            append_to_daily_raw(today, name, item, analysis)
            try:
                oracle_db.insert_finding(
                    item, source_name=name, source_type="blog",
                    analysis=analysis, captured_via="scout",
                    dimension=dimension,
                )
            except Exception as e:
                _log(f"oracle_db scout-blog {item['id']}: {e}")
            found += 1

            if analysis.get("priority") == "urgent" and bot_token:
                try:
                    await send_urgent_alert(bot_token, chat_id, name, item, analysis)
                    urgent_found += 1
                except Exception as e:
                    _log(f"send_urgent {item['id']}: {e}")

    # Sitemap-based sources (Anthropic etc — no RSS, parsed from sitemap.xml + page HTML)
    for name, sitemap_url, path_patterns, priority, dimension in SITEMAPS:
        items = fetch_sitemap_recent(name, sitemap_url, path_patterns, hours=50)
        _log(f"sitemap {name} [{dimension}]: {len(items)} items")

        for item in items:
            if item["id"] in seen:
                continue
            new_seen.add(item["id"])

            # Pull title and summary from the page itself
            page_title, page_summary = fetch_sitemap_page(item["url"])
            if page_title:
                item["title"] = page_title
            content = page_summary or item.get("summary", "")
            if not content:
                _log(f"sitemap {name}: empty content for {item['url']}, skipping")
                continue
            item["summary"] = content[:2000]

            analysis = analyze_item(item, name, priority, content)
            if not analysis:
                continue

            if not analysis.get("valuable"):
                continue

            append_to_daily_raw(today, name, item, analysis)
            try:
                oracle_db.insert_finding(
                    item, source_name=name, source_type="blog",
                    analysis=analysis, captured_via="scout",
                    dimension=dimension,
                )
            except Exception as e:
                _log(f"oracle_db scout-sitemap {item['id']}: {e}")
            found += 1

            if analysis.get("priority") == "urgent" and bot_token:
                try:
                    await send_urgent_alert(bot_token, chat_id, name, item, analysis)
                    urgent_found += 1
                except Exception as e:
                    _log(f"send_urgent {item['id']}: {e}")

    state["seen"] = sorted(new_seen)[-1000:]  # cap to last 1000
    state["last_run"] = now_msk().isoformat()
    save_state(state)

    elapsed = time.time() - t0
    _log(f"=== oracle scout done in {elapsed:.0f}s — found={found} urgent={urgent_found} ===")

    if found > 0:
        _trigger_brief(reason=f"scout: {found} new findings")


if __name__ == "__main__":
    asyncio.run(main())
