#!/usr/bin/env python3
"""
News Digest — daily AI/ML summary from 5 TG channels + analysis for our projects.

Pipeline:
1. HTTP parsing of t.me/s/{channel} — posts from the last 24h
2. Claude CLI (opus) — short digest + detailed "what fits us" analysis
3. Auto-save findings to notes/digest-picks.md
4. Gemini TTS — voice (narration of findings)
5. Telegram Bot API — text + voice

Channels (by priority):
1. @example_channel_1 — Example Channel 1
2. @example_channel_2 — Example Channel 2
3. @example_channel_3 — Example Channel 3
4. @example_channel_4 — Example Channel 4
5. @example_channel_5 — Example Channel 5

Crontab:
0 13 * * * /usr/bin/python3 /home/user/projects/personal/scripts/news_digest.py
"""

import asyncio
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from lxml import html

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import (
    PERSONAL_DIR,
    MSK,
    call_claude,
    datetime_context,
    gemini_tts,
    load_env,
    log_msg,
    now_msk,
    send_text,
    send_voice,
    setup_proxy,
)

LOG_FILE = PERSONAL_DIR / "scripts" / "news_digest.log"
REPORT_FILE = PERSONAL_DIR / "scripts" / "news_digest-last-report.html"
DASHBOARD_FILE = PERSONAL_DIR / "dashboard.md"
PICKS_FILE = PERSONAL_DIR / "notes" / "digest-picks.md"

# TG channels are taken from strategy/sources.json (edited by oracle_sources.py / the cadre).
# If the file is unavailable/empty — fall back to the built-in list below.
CHANNELS_DEFAULT = [
    ("example_channel_1", "Example Channel 1"),
    ("example_channel_2", "Example Channel 2"),
    ("example_channel_3", "Example Channel 3"),
    ("example_channel_4", "Example Channel 4"),
    ("example_channel_5", "Example Channel 5"),
]

try:
    import oracle_sources
    CHANNELS = oracle_sources.telegram() or CHANNELS_DEFAULT
except Exception:
    CHANNELS = CHANNELS_DEFAULT

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
}


def _log(msg: str):
    log_msg(LOG_FILE, msg)


ORACLE_LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"


def _trigger_brief(reason: str):
    """Asynchronously restart oracle_brief.py — keep the L1 snapshot fresh."""
    log_msg(ORACLE_LOG_FILE, f"🔄 brief auto-rebuild trigger: {reason}")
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
# Phase 1: Collect posts from TG channels
# ---------------------------------------------------------------------------

def fetch_channel_posts(channel: str, hours: int = 24) -> list[dict]:
    """Fetch recent posts from public TG channel via t.me/s/ preview page."""
    url = f"https://t.me/s/{channel}"

    try:
        resp = requests.get(url, timeout=30, headers=HEADERS)
        resp.raise_for_status()
    except Exception as e:
        _log(f"fetch {channel}: {e}")
        return []

    tree = html.fromstring(resp.text)
    posts = []
    cutoff = now_msk() - timedelta(hours=hours)

    for msg in tree.xpath("//div[contains(@class, 'tgme_widget_message_wrap')]"):
        # Date
        time_els = msg.xpath(".//time[@datetime]")
        if not time_els:
            continue
        try:
            dt_str = time_els[0].get("datetime")
            post_dt = datetime.fromisoformat(dt_str)
            if post_dt.tzinfo is None:
                post_dt = post_dt.replace(tzinfo=timezone.utc)
            post_dt_msk = post_dt.astimezone(MSK)
        except (ValueError, TypeError):
            continue

        if post_dt_msk < cutoff:
            continue

        # Text + embedded URLs
        text_els = msg.xpath(".//*[contains(@class, 'tgme_widget_message_text')]")
        if not text_els:
            continue
        text = text_els[0].text_content().strip()
        if not text:
            continue

        # Extract URLs from <a href="..."> inside the post
        urls = []
        for a in text_els[0].xpath(".//a[@href]"):
            href = a.get("href", "")
            if href and not href.startswith("tg://") and "t.me/s/" not in href:
                urls.append(href)

        # Link to post itself
        link_els = msg.xpath(".//*[contains(@class, 'tgme_widget_message_date')]")
        link = link_els[0].get("href", "") if link_els else ""

        posts.append({
            "datetime": post_dt_msk.strftime("%Y-%m-%d %H:%M"),
            "text": text[:2000],
            "link": link,
            "urls": urls,
        })

    return posts


def collect_all_posts() -> tuple[dict[str, list[dict]], int]:
    """Fetch posts from all channels. Returns (posts_by_channel, total_count)."""
    all_posts = {}
    total = 0
    for ch_id, ch_name in CHANNELS:
        posts = fetch_channel_posts(ch_id)
        all_posts[ch_id] = posts
        total += len(posts)
        _log(f"  {ch_id}: {len(posts)} posts")
    return all_posts, total


def format_posts_for_prompt(all_posts: dict[str, list[dict]]) -> str:
    """Format collected posts into text block for Claude prompt."""
    parts = []
    total = 0

    for ch_id, ch_name in CHANNELS:
        posts = all_posts.get(ch_id, [])
        if not posts:
            parts.append(f"\n### {ch_name} (@{ch_id})\nNo new posts.\n")
            continue

        parts.append(f"\n### {ch_name} (@{ch_id}) — {len(posts)} posts\n")
        for i, p in enumerate(posts, 1):
            parts.append(f"**Post {i}** ({p['datetime']}):")
            parts.append(p["text"])
            if p.get("urls"):
                parts.append("Links from post: " + " , ".join(p["urls"]))
            if p["link"]:
                parts.append(f"Post: {p['link']}")
            parts.append("")
            total += 1

    return f"Collected {total} posts from {len(CHANNELS)} channels in total.\n" + "\n".join(parts)


# ---------------------------------------------------------------------------
# Phase 2: Claude Opus — digest + project analysis
# ---------------------------------------------------------------------------

DIGEST_PROMPT = """[DateTime]
{datetime}

[Skill: News Digest — TIGHT MODE]

[Purpose]
From the posts of 5 AI/ML TG channels over 24 hours, extract ONLY what is right on target for our projects.
A digest-by-categories is NO LONGER NEEDED. Only dry, exact hits, briefly, with links.

[Collected posts]
{posts}

[Our context — current projects and tasks]
{dashboard}

[Previous findings (do not duplicate!)]
{prev_picks}

[Output — two blocks in one response]

BLOCK 1: TELEGRAM MESSAGE (HTML, parse_mode=HTML)

Format — compact, no long paragraphs. Template:

<b>🎯 Right on target — DD.MM.YYYY</b>

• <b>Name</b> — what it is in one phrase. <i>Where for us:</i> 🍥/🛠/🚀/⚙️ specific project/task. (<a href="resource-url">Source</a> · <a href="post-url">Post</a>)

• <b>Name</b> — …

RULES:
- Maximum 5 items. Better 2-3 precise than 6 vague
- Each item — ONE bullet line. Do not expand into a paragraph
- In parentheses — 2 links if available: the primary resource (GitHub/article/demo) and the source post from the TG channel
- A project connection is mandatory — drop the item without one
- Businesslike tone, no exclamation marks and no emoji in captions except the 4 directions (🍥 work, 🛠 dev, 🚀 own, ⚙️ tech)
- If there is not a single precise finding: instead of a list, a single line <i>Nothing right on target today.</i>

BLOCK 2: DATA FOR THE FILE (markdown, picks)

Between markers for auto-saving to notes/digest-picks.md:

---PICKS_START---
### 🔥 Right on target — DD.MM.YYYY

| Finding | Where to apply | Link | Status |
|---------|---------------|--------|--------|
| **Name** (1-phrase) | 🍥/🛠/🚀/⚙️ Project — application | [Link](url) | 🆕 |
---PICKS_END---

If nothing fits — empty:
---PICKS_START---
No suitable findings.
---PICKS_END---

BLOCK 3: ORACLE CORPUS (into the archive DB, NOT into the message)

This does NOT go to the user in DMs — it accumulates in the Oracle corpus so the stack is not lost.
There is NO limit of 5 here. Put HERE everything worthwhile for his interests from today's posts,
even if not "right on target for a project". In particular, CATCH and do NOT drop:
- 🎤 multimodal models: omni (Qwen-Omni etc.), TTS, STT, voice/vision/video,
  GigaChat multimodal releases → dimension=multimodal
- 🕶 AR / smart glasses → dimension=ar
- 🤖 robotics, hardware/GPU → dimension=hardware
- 🧱 opensource/tools/agents/local AI → dimension=tools
- 🌍 major announcements from the giants, where the industry is heading → dimension=direction
Only truly significant (a release, a breakthrough, a notable tool). Hype and "version x.y.1" — skip.
Do NOT duplicate what is already in the previous findings.

---CORPUS_START---
| Finding | dimension | Link | Gist in one phrase |
|---------|-----------|--------|-------------------|
| Name | multimodal | url | what it is and why it's interesting |
---CORPUS_END---

If there is nothing to put in the corpus:
---CORPUS_START---
Empty.
---CORPUS_END---

[Rules]
- Do NOT fabricate relevance. If there is no connection — drop the item
- Do not miraculously merge different news into one
- Links to the resource (not only to the TG post) — mandatory if present in the source post
- If there are no posts or all are irrelevant: NO_NEWS"""

VOICE_PROMPT = """[DateTime]
{datetime}

[Task]
You are a businesslike AI assistant. Narrate the most useful findings from the digest and EXPLAIN how to apply them (~40-60 seconds).

[Findings]
{picks}

[Rules]
- Cover the 2-4 most useful findings
- For EACH finding explain: what it is, why we need it, and HOW SPECIFICALLY to apply it — the first step, what to try, where to integrate it
- Style: a daytime briefing — "Today we found something interesting, let's take a look..."
- In Russian, conversational, as if telling a colleague
- Target duration: 40-60 seconds (~8-12 sentences)
- ONLY the text for narration, no formatting"""


# ---------------------------------------------------------------------------
# Helpers: context loading and picks parsing
# ---------------------------------------------------------------------------

DASHBOARD_CAP = 8000   # dashboard.md grew to ~28KB and inflated the prompt to a timeout

def _read_context() -> tuple[str, str]:
    """Read dashboard.md and recent picks for prompt context."""
    dashboard = ""
    if DASHBOARD_FILE.exists():
        dashboard = DASHBOARD_FILE.read_text(encoding="utf-8")
        if len(dashboard) > DASHBOARD_CAP:
            dashboard = dashboard[:DASHBOARD_CAP] + "\n…(dashboard truncated for the prompt)"

    prev_picks = ""
    if PICKS_FILE.exists():
        content = PICKS_FILE.read_text(encoding="utf-8")
        # Last 60 lines to keep recent history without bloating prompt
        lines = content.strip().split("\n")
        prev_picks = "\n".join(lines[-60:]) if len(lines) > 60 else content

    return dashboard, prev_picks


def _parse_response(result: str) -> tuple[str, str, str]:
    """Parse Claude response into (telegram_html, picks_md, picks_html).

    Returns:
        telegram_html: Full HTML message for Telegram (digest + picks analysis)
        picks_md: Markdown table rows for digest-picks.md
        picks_html: HTML picks section for voice prompt
    """
    # Extract PICKS markdown block
    picks_md = ""
    m = re.search(r"---PICKS_START---\s*(.+?)\s*---PICKS_END---", result, re.DOTALL)
    if m:
        picks_md = m.group(1).strip()
        if "No suitable findings" in picks_md:
            picks_md = ""

    # Telegram HTML = everything before PICKS markers
    telegram_html = re.sub(r"\s*---PICKS_START---.*", "", result, flags=re.DOTALL).strip()

    # Extract "What fits us" section from HTML for voice prompt
    picks_html = ""
    m2 = re.search(r"(<b>🎯 What fits us</b>.+?)$", telegram_html, re.DOTALL)
    if m2:
        picks_html = m2.group(1).strip()

    return telegram_html, picks_md, picks_html


_META_HALLUCINATION_PATTERNS = (
    "Sent (message_id",
    "Sent to chat",
    "BLOCK 2 — data for the file",
    "BLOCK 2 - data for the file",
    "BLOCK 3 — corpus",
    "message_id:",
)


def _looks_like_meta_hallucination(html: str) -> bool:
    """The model sometimes returns not BLOCK 1 but meta-lines like 'Sent (message_id: N)'.
    We do not send that to the chat — instead we rebuild the HTML from picks_md."""
    if len(html) < 200:
        return True
    return any(p in html for p in _META_HALLUCINATION_PATTERNS)


def _rebuild_html_from_picks(picks_md: str) -> str:
    """Build a simple HTML digest from picks_md if the model hallucinated BLOCK 1.

    picks_md — table:
        | Finding | Where to apply | Link | Status |
        | **Name** — phrase | 🍥 Project — application | [Link](url) | 🆕 |
    """
    from datetime import datetime as _dt
    today = _dt.now().strftime("%d.%m.%Y")

    lines = [f"<b>🎯 Right on target — {today}</b>", ""]
    row_re = re.compile(r"^\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|$")
    link_re = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

    for raw in picks_md.splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            continue
        # skip header and separator rows
        if "Finding" in line and "Where to apply" in line:
            continue
        if set(line.replace("|", "").strip()) <= {"-", " ", ":"}:
            continue
        m = row_re.match(line)
        if not m:
            continue
        finding, target, link, _status = m.groups()

        # markdown bold ** → <b>
        finding_html = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", finding)

        # markdown link → HTML link
        link_html = ""
        lm = link_re.search(link)
        if lm and lm.group(2).startswith(("http://", "https://")):
            link_html = f' (<a href="{lm.group(2)}">{lm.group(1)}</a>)'

        lines.append(f"• {finding_html} <i>Where for us:</i> {target}.{link_html}")

    if len(lines) <= 2:
        return ""  # picks_md is empty or unparsed
    return "\n".join(lines)


def _save_picks(picks_md: str):
    """Append today's picks to digest-picks.md."""
    if not picks_md:
        _log("picks: nothing to save")
        return

    today = now_msk().strftime("%Y-%m-%d")
    entry = f"\n## {today}\n\n{picks_md}\n"

    if PICKS_FILE.exists():
        content = PICKS_FILE.read_text(encoding="utf-8")
        if f"## {today}" in content:
            _log(f"picks: {today} already exists, skipping")
            return
        content += entry
    else:
        content = (
            "# 🎯 Findings from the digests — what fits us\n\n"
            "Persistent section: useful tools, models, approaches from the daily "
            "AI/ML digests, tied to our projects and tasks.\n\n"
            "Format: date → what we found → where to apply → status "
            "(🆕 / ✅ tried / ❌ didn't fit)\n\n---\n"
            + entry
        )

    PICKS_FILE.write_text(content, encoding="utf-8")
    _log(f"picks saved to {PICKS_FILE.name}")


CORPUS_DIMENSIONS = {"direction", "tools", "hardware", "independence", "multimodal", "ar"}


def _parse_corpus(result: str) -> list[dict]:
    """Extracts BLOCK 3 (---CORPUS_START/END---) — wide capture into the corpus.

    Table row format: | Finding | dimension | Link | Gist |
    Returns a list of {title, dimension, url, summary_ru}.
    """
    m = re.search(r"---CORPUS_START---(.*?)---CORPUS_END---", result, re.DOTALL)
    if not m:
        return []
    body = m.group(1).strip()
    if not body or body.lower().startswith("empty"):
        return []
    items: list[dict] = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        title = cells[0]
        # skip header and separator rows
        if not title or title.lower() in ("finding", "name") or set(title) <= {"-"}:
            continue
        dim = cells[1].lower()
        if dim not in CORPUS_DIMENSIONS:
            dim = "tools"
        # url may be in markdown [txt](url) or bare
        url_cell = cells[2]
        um = re.search(r"\((https?://[^)]+)\)", url_cell) or re.search(r"(https?://\S+)", url_cell)
        url = um.group(1) if um else None
        summary = cells[3] if len(cells) > 3 else None
        items.append({"title": title, "dimension": dim, "url": url, "summary_ru": summary})
    return items


def _save_corpus_to_db(result: str) -> int:
    """Writes the wide CORPUS capture into oracle.db, each with its own dimension.

    Does not go to TG — only accumulates the stack (AR/multimodal/hardware/tools).
    """
    items = _parse_corpus(result)
    if not items:
        return 0
    try:
        import oracle_db
    except Exception as e:
        _log(f"oracle_db corpus skip (import): {e}")
        return 0
    today = now_msk().strftime("%Y-%m-%d")
    inserted = 0
    for it in items:
        item = {"title": it["title"], "url": it["url"], "video_id": None,
                "published": today}
        analysis = {"valuable": True, "priority": "medium", "category": "tg_corpus",
                    "summary_ru": it.get("summary_ru"), "what_it_means": None,
                    "key_facts": [], "quotes": []}
        try:
            oracle_db.insert_finding(
                item, source_name="news_digest", source_type="tg_corpus",
                analysis=analysis, captured_via="news_digest",
                dimension=it["dimension"],
            )
            inserted += 1
        except Exception as e:
            _log(f"oracle_db corpus fail '{it['title'][:50]}': {e}")
    _log(f"oracle_db: corpus inserted={inserted} of {len(items)}")
    return inserted


def _save_raw_posts_to_db(all_posts: dict[str, list[dict]]) -> int:
    """Emergency capture: if the LLM selection did not work (timeout/failure), we put raw
    TG posts into oracle.db so the daily catch is not lost. We mark priority=low and
    category=tg_raw — to be triaged later; the material is already saved.
    """
    try:
        import oracle_db
    except Exception as e:
        _log(f"oracle_db raw skip (import): {e}")
        return 0
    today = now_msk().strftime("%Y-%m-%d")
    ch_names = dict(CHANNELS)
    inserted = 0
    for ch_id, posts in all_posts.items():
        for p in posts:
            text = (p.get("text") or "").strip()
            if not text:
                continue
            title = text.split("\n", 1)[0][:120] or f"post @{ch_id}"
            url = p.get("link") or (p.get("urls") or [""])[0]
            if not url:
                continue
            item = {"title": title, "url": url, "video_id": None, "published": today}
            analysis = {"valuable": True, "priority": "low", "category": "tg_raw",
                        "summary_ru": text[:500], "what_it_means": None,
                        "key_facts": [], "quotes": []}
            try:
                oracle_db.insert_finding(
                    item, source_name=ch_names.get(ch_id, ch_id),
                    source_type="tg_raw", analysis=analysis,
                    captured_via="news_digest", dimension="tools",
                )
                inserted += 1
            except Exception as e:
                _log(f"oracle_db raw fail '{title[:40]}': {e}")
    _log(f"oracle_db: raw fallback inserted={inserted}")
    return inserted


def _save_picks_to_db(picks_md: str) -> int:
    """Dual-write: insert each parsed pick into oracle.db with dimension='tools'.

    Returns: count of successfully inserted findings.
    """
    if not picks_md:
        return 0
    try:
        import oracle_db
        from oracle_etl_picks_to_db import parse_picks_text
    except Exception as e:
        _log(f"oracle_db dual-write skip (import): {e}")
        return 0

    today = now_msk().strftime("%Y-%m-%d")
    findings = parse_picks_text(picks_md, default_date=today)
    inserted = 0
    failed = 0
    for fn in findings:
        item = {
            "title": fn["title"],
            "url": fn["url"],
            "video_id": None,
            "published": fn["published"],
        }
        analysis = {
            "valuable": True,
            "priority": fn["priority"],
            "category": "tg_pick",
            "summary_ru": fn.get("summary_ru"),
            "what_it_means": fn.get("what_it_means"),
            "key_facts": [],
            "quotes": [],
        }
        try:
            oracle_db.insert_finding(
                item,
                source_name="news_digest",
                source_type="tg_digest",
                analysis=analysis,
                captured_via="news_digest",
                dimension="tools",
            )
            inserted += 1
        except Exception as e:
            failed += 1
            _log(f"oracle_db news_digest pick fail '{fn['title'][:50]}': {e}")
    _log(f"oracle_db: dual-write picks inserted={inserted} failed={failed}")
    return inserted


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main():
    env = load_env()
    setup_proxy(env)

    bot_token = env.get("BOT_TOKEN")
    gemini_key = env.get("GEMINI_API_KEY")
    chat_id = "TELEGRAM_CHAT_ID"

    if not bot_token:
        _log("no BOT_TOKEN")
        return

    _log("=== news digest start ===")
    t0 = time.time()

    # Phase 1: Collect
    all_posts, total = collect_all_posts()
    _log(f"total: {total} posts")

    if total == 0:
        elapsed = time.time() - t0
        await send_text(
            bot_token, chat_id,
            f"📰 <b>AI/ML Digest</b>\n\n"
            f"No new posts in the last 24 hours.\n⏱ {elapsed:.0f}s",
        )
        _log(f"empty digest sent ({elapsed:.0f}s)")
        return

    # Phase 2: Claude Opus — digest + project analysis (single call)
    posts_text = format_posts_for_prompt(all_posts)
    dashboard, prev_picks = _read_context()
    _log(f"context: dashboard {len(dashboard)} chars, prev_picks {len(prev_picks)} chars")

    prompt = DIGEST_PROMPT.format(
        datetime=datetime_context(),
        posts=posts_text,
        dashboard=dashboard,
        prev_picks=prev_picks or "No previous findings yet.",
    )
    _log(f"prompt: {len(prompt)} chars")

    result = call_claude(prompt, model="claude-opus-4-8", timeout=600, log_file=LOG_FILE)
    if not result:
        _log("claude opus returned no result — retrying on sonnet")
        result = call_claude(prompt, model="claude-sonnet-4-6", timeout=600, log_file=LOG_FILE)

    if not result:
        # LLM selection did not work — do not lose the catch: raw posts into oracle.db
        raw_saved = _save_raw_posts_to_db(all_posts)
        elapsed = time.time() - t0
        await send_text(
            bot_token, chat_id,
            f"📰 <b>AI/ML Digest</b>\n\n"
            f"⚠️ Failed to build the summary (LLM did not respond). "
            f"Raw posts ({raw_saved}) saved to the corpus for later triage.\n"
            f"⏱ {elapsed:.0f}s",
        )
        _log(f"claude failed, raw fallback={raw_saved} ({elapsed:.0f}s)")
        return

    _log(f"claude: {len(result)} chars")

    if "NO_NEWS" in result:
        elapsed = time.time() - t0
        await send_text(
            bot_token, chat_id,
            f"📰 <b>AI/ML Digest</b>\n\n"
            f"Nothing significant in the last 24 hours.\n⏱ {elapsed:.0f}s",
        )
        _log(f"no news ({elapsed:.0f}s)")
        return

    # Parse response into telegram HTML + picks data
    telegram_html, picks_md, picks_html = _parse_response(result)
    _log(f"parsed: html {len(telegram_html)}, picks_md {len(picks_md)}, picks_html {len(picks_html)}")

    # Safety: if the model hallucinated meta-lines instead of BLOCK 1, rebuild the HTML from picks_md
    if _looks_like_meta_hallucination(telegram_html):
        rebuilt = _rebuild_html_from_picks(picks_md)
        if rebuilt:
            _log(f"telegram_html looked like meta-halluc ({len(telegram_html)}ch), rebuilt from picks_md → {len(rebuilt)}ch")
            telegram_html = rebuilt
        else:
            _log(f"telegram_html looked like meta-halluc but picks_md is empty — leaving as is")

    elapsed = time.time() - t0
    digest = (
        f"{telegram_html}\n\n"
        f"⏱ {elapsed:.0f}s · 📊 {total} posts from {len(CHANNELS)} channels"
    )

    # Save report to file (always, before sending)
    REPORT_FILE.write_text(digest, encoding="utf-8")
    _log(f"report saved to {REPORT_FILE.name}")

    # Save picks to digest-picks.md + dual-write to oracle.db
    _save_picks(picks_md)
    picks_inserted = _save_picks_to_db(picks_md)
    corpus_inserted = _save_corpus_to_db(result)
    if corpus_inserted:
        _log(f"corpus: +{corpus_inserted} findings in oracle.db (wide capture)")
    if picks_inserted > 0:
        _trigger_brief(reason=f"news_digest: {picks_inserted} picks")

    # Phase 3: Send text digest
    ok = await send_text(bot_token, chat_id, digest)
    _log(f"text: {'OK' if ok else 'FAIL'} ({elapsed:.0f}s)")

    # Phase 4: Voice summary — narrate picks (Claude Haiku for script, Gemini TTS)
    if not gemini_key:
        _log("voice: no GEMINI_API_KEY, skipping TTS")
    else:
        voice_source = picks_html or telegram_html
        voice_prompt = VOICE_PROMPT.format(
            datetime=datetime_context(), picks=voice_source,
        )
        speech_text = call_claude(
            voice_prompt, model="claude-haiku-4-5-20251001",
            timeout=60, log_file=LOG_FILE,
        )

        if speech_text:
            _log(f"voice script: {len(speech_text)} chars")
            try:
                ogg_data = await gemini_tts(speech_text, gemini_key, log_file=LOG_FILE)
                if ogg_data:
                    _log(f"voice tts done: {len(ogg_data)} bytes")
                    voice_ok = await send_voice(bot_token, chat_id, ogg_data, filename="digest.ogg")
                    _log(f"voice: {'OK' if voice_ok else 'FAIL'}")
                else:
                    _log("voice: TTS failed, skipping")
            except Exception as e:
                _log(f"voice CRASH: {type(e).__name__}: {e}")
        else:
            _log("voice: no speech text from claude, skipping")


if __name__ == "__main__":
    asyncio.run(main())
