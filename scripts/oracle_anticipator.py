#!/usr/bin/env python3
"""
Oracle Anticipator — catcher of announcements for upcoming AI-leader streams.

Pipeline (runs every 15 minutes):
1. SCAN (once every 6 hours): via YouTube Data API search.list?eventType=upcoming
   finds scheduled streams from channels in YOUTUBE_CHANNELS.
   New ones are added to strategy/pending/release-queue.json and an announce-alert is sent.
2. POLL (every run): for entries with scheduled_at < now, tries to grab the
   transcript via Apify. Success → save_transcript → analyze_item →
   append_to_daily_raw → result-alert. No luck for 24 hours — failed.
3. CLEANUP: done/failed entries older than 7 days are removed.

Why: the giants (Anthropic, OpenAI, Google DeepMind) often announce streams 1-3 days ahead.
The Anticipator spots the announcement early, sends the first notification, and right after the
stream ends it keeps hammering YouTube until it gets the transcript — so the user learns about
the insights as fast as possible, without waiting until Thursday.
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

import requests

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import (
    PERSONAL_DIR,
    MSK,
    load_env,
    log_msg,
    now_msk,
    send_text,
    setup_proxy,
)

# Re-use Oracle Scout's helpers — shared analysis and saving functions
from oracle_scout import (
    YOUTUBE_CHANNELS,
    analyze_item,
    append_to_daily_raw,
    fetch_youtube_transcript_apify,
    save_transcript,
)
import oracle_db

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
STRATEGY_DIR = PERSONAL_DIR / "strategy"
PENDING_DIR = STRATEGY_DIR / "pending"
QUEUE_FILE = PENDING_DIR / "release-queue.json"
STATE_FILE = PERSONAL_DIR / "scripts" / "oracle-anticipator-state.json"

SCAN_INTERVAL_HOURS = 6        # how often to hit search.list (quota expensive)
POLL_TIMEOUT_HOURS = 24        # how long we keep polling for the transcript after scheduled_at
CLEANUP_DAYS = 7               # remove done/failed after N days

# Module-level counter of captured findings for the brief trigger
_BRIEF_TRIGGER_COUNT = 0


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def _trigger_brief(reason: str):
    """Asynchronously restart oracle_brief.py — keep the L1 snapshot fresh."""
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


def _parse_iso(s: str) -> datetime:
    """Parse ISO 8601 timestamp (handles trailing Z)."""
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------------------
# State + Queue persistence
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


def load_queue() -> list[dict]:
    if QUEUE_FILE.exists():
        try:
            return json.loads(QUEUE_FILE.read_text()).get("queue", [])
        except Exception:
            return []
    return []


def save_queue(queue: list[dict]):
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    QUEUE_FILE.write_text(json.dumps({"queue": queue}, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# YouTube — find upcoming live streams per channel
# ---------------------------------------------------------------------------

def fetch_upcoming_for_channel(channel_id: str, api_key: str) -> list[dict]:
    """Find upcoming live streams scheduled by a channel.

    Uses search.list (100 quota units) + videos.list (1 unit) for liveStreamingDetails.
    """
    if not api_key:
        return []

    search_url = (
        "https://www.googleapis.com/youtube/v3/search"
        f"?part=snippet&channelId={channel_id}&eventType=upcoming&type=video"
        f"&maxResults=10&key={api_key}"
    )
    try:
        resp = requests.get(search_url, timeout=20)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        _log(f"anticipator search {channel_id}: {e}")
        return []

    items = data.get("items", [])
    if not items:
        return []

    video_ids = [it["id"]["videoId"] for it in items if it.get("id", {}).get("videoId")]
    if not video_ids:
        return []

    videos_url = (
        "https://www.googleapis.com/youtube/v3/videos"
        f"?part=liveStreamingDetails,snippet&id={','.join(video_ids)}&key={api_key}"
    )
    try:
        resp2 = requests.get(videos_url, timeout=20)
        resp2.raise_for_status()
        data2 = resp2.json()
    except Exception as e:
        _log(f"anticipator videos.list {channel_id}: {e}")
        return []

    upcoming = []
    for v in data2.get("items", []):
        live_details = v.get("liveStreamingDetails", {})
        scheduled_start = live_details.get("scheduledStartTime")
        if not scheduled_start:
            continue
        snippet = v.get("snippet", {})
        upcoming.append({
            "video_id": v["id"],
            "title": snippet.get("title", ""),
            "url": f"https://www.youtube.com/watch?v={v['id']}",
            "scheduled_at": scheduled_start,
            "description": snippet.get("description", "")[:500],
        })
    return upcoming


# ---------------------------------------------------------------------------
# TG alerts — announce + capture
# ---------------------------------------------------------------------------

async def send_announce_alert(bot_token: str, chat_id: str, entry: dict):
    """Announcement notification (once, when added to the queue)."""
    try:
        scheduled = _parse_iso(entry["scheduled_at"]).astimezone(MSK)
        when_str = scheduled.strftime("%d.%m %H:%M MSK")
    except Exception:
        when_str = entry["scheduled_at"]

    msg = (
        f"🔔 <b>Oracle: stream scheduled</b>\n\n"
        f"<b>{entry['title']}</b>\n"
        f"📡 {entry['channel_name']}\n"
        f"📅 {when_str}\n"
        f"🔗 {entry['url']}\n\n"
        f"<i>The Anticipator will grab the transcript right after it's published.</i>"
    )
    await send_text(bot_token, chat_id, msg)


async def send_capture_alert(
    bot_token: str, chat_id: str, entry: dict, analysis: dict, transcript_path: Path
):
    """Notification with insights after a successful capture."""
    msg = (
        f"🎯 <b>Oracle: captured the announced stream</b>\n\n"
        f"<b>{entry['title']}</b>\n"
        f"📡 {entry['channel_name']}\n"
        f"🔗 {entry['url']}\n"
        f"📝 transcript: <code>strategy/transcripts/{transcript_path.name}</code>\n\n"
        f"<b>Summary:</b> {analysis.get('summary_ru', '')}\n\n"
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
# Capture — attempt to get the transcript + analysis
# ---------------------------------------------------------------------------

async def attempt_capture(
    entry: dict, apify_token: str, bot_token: str | None, chat_id: str
) -> bool:
    """Attempt to grab the transcript + analyze it. True on success."""
    snippets = fetch_youtube_transcript_apify(entry["video_id"], apify_token)
    entry["attempts"] = entry.get("attempts", 0) + 1
    entry["last_attempt_at"] = now_msk().isoformat()

    if not snippets:
        _log(
            f"anticipator capture {entry['video_id']}: no transcript "
            f"(attempt #{entry['attempts']})"
        )
        return False

    today = now_msk().strftime("%Y-%m-%d")
    json_path, md_path, full_text = save_transcript(
        entry["video_id"],
        entry["title"],
        entry["url"],
        snippets,
        today,
    )
    _log(
        f"anticipator captured {entry['video_id']}: {len(snippets)} snippets, "
        f"{len(full_text)} chars → {md_path.name}"
    )

    item = {
        "id": f"yt:{entry['video_id']}",
        "title": entry["title"],
        "url": entry["url"],
        "published": now_msk().isoformat(),
    }
    analysis = analyze_item(
        item,
        entry["channel_name"],
        entry.get("priority", "medium"),
        full_text,
        transcript_path=md_path,
    )

    if analysis and analysis.get("valuable"):
        global _BRIEF_TRIGGER_COUNT
        append_to_daily_raw(today, entry["channel_name"], item, analysis)
        try:
            item_with_video = dict(item)
            item_with_video["video_id"] = entry["video_id"]
            oracle_db.insert_finding(
                item_with_video, source_name=entry["channel_name"], source_type="youtube",
                analysis=analysis, transcript_path=md_path,
                captured_via="anticipator",
                dimension="direction",
            )
            _BRIEF_TRIGGER_COUNT += 1
        except Exception as e:
            _log(f"oracle_db anticipator {entry['video_id']}: {e}")
        if bot_token:
            try:
                await send_capture_alert(bot_token, chat_id, entry, analysis, md_path)
            except Exception as e:
                _log(f"anticipator capture-alert {entry['video_id']}: {e}")
    else:
        _log(f"anticipator {entry['video_id']}: not valuable, skipping daily-raw")

    return True


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

async def main():
    env = load_env()
    setup_proxy(env)
    # 2026-07-22: Oracle is decoupled from Claude Can — we don't send announce/capture alerts here.
    # The release queue accumulates in pending/release-queue.json; notifications handled by a separate notifier.
    bot_token = None
    youtube_api_key = env.get("YOUTUBE_API_KEY")
    apify_token = env.get("APIFY_API_TOKEN")
    chat_id = "TELEGRAM_CHAT_ID"

    if not apify_token:
        _log("anticipator: no APIFY_API_TOKEN — capture phase disabled")
    if not youtube_api_key:
        _log("anticipator: no YOUTUBE_API_KEY — scan phase disabled")
        return

    _log("=== oracle anticipator start ===")
    t0 = time.time()

    state = load_state()
    queue = load_queue()
    queue_ids = {e["video_id"] for e in queue}

    # ---- Phase 1: SCAN (once every SCAN_INTERVAL_HOURS) ----------------
    last_scan_str = state.get("last_scan_at")
    last_scan = _parse_iso(last_scan_str) if last_scan_str else None
    should_scan = (
        last_scan is None
        or (now_msk() - last_scan) > timedelta(hours=SCAN_INTERVAL_HOURS)
    )

    new_announcements = 0
    if should_scan:
        for name, channel_id, priority in YOUTUBE_CHANNELS:
            upcoming = fetch_upcoming_for_channel(channel_id, youtube_api_key)
            _log(f"anticipator scan {name}: {len(upcoming)} upcoming")

            for u in upcoming:
                if u["video_id"] in queue_ids:
                    continue
                entry = {
                    "video_id": u["video_id"],
                    "title": u["title"],
                    "url": u["url"],
                    "channel_name": name,
                    "channel_id": channel_id,
                    "priority": priority,
                    "scheduled_at": u["scheduled_at"],
                    "status": "scheduled",
                    "attempts": 0,
                    "added_at": now_msk().isoformat(),
                    "last_attempt_at": None,
                    "announce_alert_sent": False,
                }
                queue.append(entry)
                queue_ids.add(u["video_id"])
                new_announcements += 1

                if bot_token:
                    try:
                        await send_announce_alert(bot_token, chat_id, entry)
                        entry["announce_alert_sent"] = True
                    except Exception as e:
                        _log(f"anticipator announce-alert {u['video_id']}: {e}")

        state["last_scan_at"] = now_msk().isoformat()
    else:
        _log(
            f"anticipator scan skipped — last scan "
            f"{(now_msk() - last_scan).total_seconds() / 3600:.1f}h ago"
        )

    # ---- Phase 2: POLL queue for entries with scheduled_at < now --------
    captured = 0
    if apify_token:
        now = now_msk()
        for entry in queue:
            if entry["status"] not in ("scheduled", "polling"):
                continue

            try:
                scheduled = _parse_iso(entry["scheduled_at"])
            except Exception:
                continue

            if now < scheduled:
                # Stream hasn't started yet — wait
                continue

            # Transition scheduled → polling the first time the time is reached
            if entry["status"] == "scheduled":
                entry["status"] = "polling"

            # Tomorrow check: if >POLL_TIMEOUT_HOURS have passed — failed
            if (now - scheduled) > timedelta(hours=POLL_TIMEOUT_HOURS):
                entry["status"] = "failed"
                _log(
                    f"anticipator {entry['video_id']}: timed out after "
                    f"{POLL_TIMEOUT_HOURS}h, marking failed"
                )
                continue

            ok = await attempt_capture(entry, apify_token, bot_token, chat_id)
            if ok:
                entry["status"] = "done"
                captured += 1

    # ---- Phase 3: CLEANUP — remove done/failed older than CLEANUP_DAYS ---
    now = now_msk()
    cleanup_cutoff = now - timedelta(days=CLEANUP_DAYS)
    before = len(queue)
    queue = [
        e
        for e in queue
        if e["status"] in ("scheduled", "polling")
        or (
            e.get("last_attempt_at")
            and _parse_iso(e["last_attempt_at"]) > cleanup_cutoff
        )
        or _parse_iso(e.get("added_at", now.isoformat())) > cleanup_cutoff
    ]
    cleaned = before - len(queue)

    save_queue(queue)
    save_state(state)

    elapsed = time.time() - t0
    _log(
        f"=== oracle anticipator done in {elapsed:.0f}s — "
        f"announcements={new_announcements} captured={captured} cleaned={cleaned} "
        f"queue_size={len(queue)} ==="
    )

    if _BRIEF_TRIGGER_COUNT > 0:
        _trigger_brief(reason=f"anticipator: {_BRIEF_TRIGGER_COUNT} captures")


if __name__ == "__main__":
    asyncio.run(main())
