#!/usr/bin/env python3
"""
Oracle Digest — Thursday's detailed weekly analysis.

Pipeline:
1. Reads all strategy/daily-raw/*.md from the last 7 days
2. Claude (opus) produces a detailed weekly analysis
3. Writes to strategy/weekly-digest/YYYY-WNN.md
4. Updates strategy/insights.md (accumulated base) and strategy/dashboard.md (snapshot)
5. TG message with a TL;DR and a link to the digest

Runs every Thursday at 09:00 MSK via oracle-digest.timer.
"""

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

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

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
STRATEGY_DIR = PERSONAL_DIR / "strategy"
DAILY_RAW_DIR = STRATEGY_DIR / "daily-raw"
WEEKLY_DIGEST_DIR = STRATEGY_DIR / "weekly-digest"
INSIGHTS_FILE = STRATEGY_DIR / "insights.md"
DASHBOARD_FILE = STRATEGY_DIR / "dashboard.md"


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def collect_weekly_raw(days: int = 7) -> tuple[str, list[Path]]:
    """Collects all daily-raw files from the last N days. Returns (joined text, list of paths)."""
    cutoff = now_msk() - timedelta(days=days)
    files = []
    for f in sorted(DAILY_RAW_DIR.glob("*.md")):
        try:
            date_str = f.stem  # YYYY-MM-DD
            file_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=MSK)
            if file_date >= cutoff:
                files.append(f)
        except Exception:
            continue

    parts = []
    for f in files:
        parts.append(f"\n=== {f.name} ===\n")
        parts.append(f.read_text())
    return "".join(parts), files


WEEKLY_PROMPT = """You are the Oracle, a strategic scout of the AI industry for the user.

Today is {today}. A weekly digest is being prepared for the period from {start} to {end}.

BELOW are all the findings for the week (summaries from AI-leader YouTube channels, Anthropic/OpenAI blogs, etc.):

{raw_content}

---

YOUR TASK — produce a detailed weekly analysis in Telegram HTML format (parse_mode=HTML).

STRUCTURE:

🔮 <b>Oracle — strategic digest</b>
<i>Week {start} — {end}</i>

📊 <b>TL;DR for the week</b>
3-5 bullets with the most important things.

🔥 <b>Key events</b>
For each major announcement:
- What came out, where, when
- Key numbers/facts
- Direct quotes from leaders if any
- What it means for a developer of AI agents in production

📈 <b>Shifts of the week</b>
- Task horizon — did it change? Which way?
- Architectural patterns — what's new
- Business metrics — which numbers were surprising
- Opensource — is there any movement

💡 <b>What to build into our work</b>
3-5 practical takeaways: what the user should adopt/try this week or fold into their narrative (talks, articles, projects).

🔗 <b>Source links</b>
A list with titles and URLs.

---

Style: partnerly, no promotional pathos. Use industry terms (task horizon, multi-agent, dreaming, outcomes, MCP, LLM Ops). Cite specific numbers with a source. Don't make up facts — if something isn't in the sources, don't write it.

If nothing strategically significant happened during the week — say so: "a week with no loud announcements", and mention 2-3 minor events.

Length — no hard limit, but no fluff. ~300-600 words is optimal."""


def generate_digest(raw_content: str) -> str | None:
    today = now_msk()
    start = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")

    prompt = WEEKLY_PROMPT.format(
        today=today.strftime("%Y-%m-%d %A"),
        start=start,
        end=end,
        raw_content=raw_content[:80000],  # cap to avoid token explosion
    )

    return call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=5,
        timeout=300,
        log_file=LOG_FILE,
    )


INSIGHTS_PROMPT = """You are updating the file strategy/insights.md — the accumulated base of strategic insights.

CURRENT CONTENTS of the file:
{current_insights}

---

NEW WEEKLY DIGEST:
{digest}

---

Task: add 1-3 new entries for the most significant insights of the week at the top of the file (after the "Entry format" block). Use the format:

```
## YYYY-MM-DD — title
**Source:** name (link)
**Category:** task_horizon / agentic / models / business / industry / tools
**Summary:** 2-3 sentences
**Quote:** "..." (if any)
**What it means for us:** one line
```

Today's date: {today}

Return the FULL updated contents of the insights.md file (with the header, format, new entries at the top and the old ones below unchanged). Only the file contents, no explanations."""


DASHBOARD_PROMPT = """You are updating the file strategy/dashboard.md — a snapshot of current AI-industry trends.

CURRENT CONTENTS:
{current_dashboard}

---

NEW WEEKLY DIGEST:
{digest}

---

Task: update dashboard.md to reflect the current state of the industry as of {today}:
- If the task horizon changed — update it
- If new leader metrics appeared — update them
- Keep active directions, open questions, and upcoming events current

Return the FULL updated contents of the dashboard.md file. Only the contents, no explanations."""


def update_insights(digest: str):
    if not INSIGHTS_FILE.exists():
        _log("insights.md missing")
        return
    current = INSIGHTS_FILE.read_text()
    prompt = INSIGHTS_PROMPT.format(
        current_insights=current[:20000],
        digest=digest[:8000],
        today=now_msk().strftime("%Y-%m-%d"),
    )
    new_content = call_claude(
        prompt, model="claude-opus-4-7", max_turns=3, timeout=180, log_file=LOG_FILE,
    )
    if new_content and len(new_content) > 200:
        # Strip code fences if Claude wrapped it
        if new_content.startswith("```"):
            lines = new_content.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            new_content = "\n".join(lines)
        INSIGHTS_FILE.write_text(new_content)
        _log("insights.md updated")
    else:
        _log("insights.md update skipped (claude returned too little)")


def update_dashboard(digest: str):
    if not DASHBOARD_FILE.exists():
        _log("dashboard.md missing")
        return
    current = DASHBOARD_FILE.read_text()
    prompt = DASHBOARD_PROMPT.format(
        current_dashboard=current[:8000],
        digest=digest[:8000],
        today=now_msk().strftime("%Y-%m-%d"),
    )
    new_content = call_claude(
        prompt, model="claude-opus-4-7", max_turns=3, timeout=180, log_file=LOG_FILE,
    )
    if new_content and len(new_content) > 200:
        if new_content.startswith("```"):
            lines = new_content.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            new_content = "\n".join(lines)
        DASHBOARD_FILE.write_text(new_content)
        _log("dashboard.md updated")
    else:
        _log("dashboard.md update skipped")


def save_weekly_digest(digest: str) -> Path:
    today = now_msk()
    iso = today.isocalendar()
    week_str = f"{iso.year}-W{iso.week:02d}"
    WEEKLY_DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    file_path = WEEKLY_DIGEST_DIR / f"{week_str}.md"
    file_path.write_text(digest)
    return file_path


async def main():
    env = load_env()
    setup_proxy(env)
    bot_token = env.get("BOT_TOKEN")
    chat_id = "TELEGRAM_CHAT_ID"

    _log("=== oracle digest start ===")
    t0 = time.time()

    raw, files = collect_weekly_raw(days=7)

    if not raw or len(raw) < 200:
        _log(f"empty week — only {len(raw)} chars from {len(files)} files")
        if bot_token:
            await send_text(
                bot_token, chat_id,
                "🔮 <b>Oracle — weekly digest</b>\n\n"
                "This week had no significant findings from the sources. "
                "You may want to check sources.md or expand the list.",
            )
        return

    _log(f"collected {len(raw)} chars from {len(files)} daily-raw files")

    digest = generate_digest(raw)
    if not digest:
        _log("claude failed to generate digest")
        if bot_token:
            await send_text(
                bot_token, chat_id,
                "🔮 <b>Oracle</b>\n\n⚠️ Failed to generate the digest (Claude timeout).",
            )
        return

    digest_path = save_weekly_digest(digest)
    _log(f"weekly digest saved to {digest_path}")

    update_insights(digest)
    update_dashboard(digest)

    # Dual-write: weekly digest as a synthesis-finding in the DB
    try:
        import oracle_db
        today = now_msk()
        iso = today.isocalendar()
        week_str = f"{iso.year}-W{iso.week:02d}"
        item = {
            "title": f"Weekly synthesis {week_str}",
            "url": f"file://{digest_path}",
            "video_id": None,
            "published": today.isoformat(),
        }
        analysis = {
            "valuable": True,
            "priority": "high",
            "category": "weekly_synthesis",
            "summary_ru": digest[:1500],
            "what_it_means": "Oracle weekly aggregate: trends + quotes + task horizon shifts",
            "key_facts": [],
            "quotes": [],
        }
        oracle_db.insert_finding(
            item, source_name="oracle_digest", source_type="synthesis",
            analysis=analysis, captured_via="digest",
            dimension="direction",
        )
        _log("oracle_db: weekly synthesis saved")
    except Exception as e:
        _log(f"oracle_db digest insert failed: {e}")

    if bot_token:
        await send_text(bot_token, chat_id, digest)
        _log("digest sent to TG")

    elapsed = time.time() - t0
    _log(f"=== oracle digest done in {elapsed:.0f}s ===")


if __name__ == "__main__":
    asyncio.run(main())
