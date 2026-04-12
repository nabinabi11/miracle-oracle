#!/usr/bin/env python3
"""
Oracle Strategist — a strategic outlook 5-6 months ahead.

Once a month (or on manual run) it synthesizes:
- industry findings from the Oracle's DB over the period
- the user's vectors (vision/goals/active.md/identity)
→ Claude opus → strategic outlook .md

Saves to strategy/outlook/{period_label}.md
Optionally sends a TL;DR to Telegram.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import (
    PERSONAL_DIR,
    MSK,
    call_claude,
    load_env,
    log_msg,
    now_msk,
    send_text,
    setup_proxy,
)
import oracle_db

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
OUTLOOK_DIR = PERSONAL_DIR / "strategy" / "outlook"

VECTOR_FILES = [
    "work/vision.md",
    "work/roadmap.md",
    "work/smart-2026.md",
    "goals/current.md",
    "tasks/active.md",
    "profile/identity.md",
    "habr/strategy.md",
    "speaking/strategy.md",
]


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def load_vectors() -> str:
    parts = []
    for rel in VECTOR_FILES:
        p = PERSONAL_DIR / rel
        if not p.exists():
            continue
        try:
            content = p.read_text(encoding="utf-8")
            parts.append(f"\n### File: {rel}\n\n{content}\n")
        except Exception as e:
            _log(f"strategist: cannot read {rel}: {e}")
    return "\n".join(parts)


def load_findings_for_period(days: int) -> list[dict]:
    since = (now_msk() - timedelta(days=days)).date().isoformat()
    return oracle_db.query(since=since, limit=500)


def format_findings(findings: list[dict]) -> str:
    if not findings:
        return "(DB is empty or there are no findings for the period — the Oracle launched on 05-08, the corpus is small)"

    lines = []
    for f in findings:
        priority = (f.get("priority") or "low").upper()
        line = f"- [{priority}] {f.get('source_name', '?')} | {f.get('published_at', '?')[:10]} | {f.get('category', '?')} | {f['title']}"
        if f.get("summary_ru"):
            line += f"\n   Gist: {f['summary_ru']}"
        if f.get("what_it_means"):
            line += f"\n   Means: {f['what_it_means']}"
        if f.get("key_facts"):
            facts = f["key_facts"] if isinstance(f["key_facts"], list) else []
            for fact in facts[:3]:
                line += f"\n   • {fact}"
        if f.get("quotes"):
            quotes = f["quotes"] if isinstance(f["quotes"], list) else []
            if quotes:
                line += f'\n   «{quotes[0]}»'
        lines.append(line)
    return "\n\n".join(lines)


def period_label(period: str, days: int) -> str:
    now = now_msk()
    if period == "quarter":
        q = (now.month - 1) // 3 + 1
        return f"{now.year}-Q{q}"
    if period == "month":
        return f"{now.year}-{now.month:02d}_monthly"
    return f"{now.strftime('%Y-%m-%d')}_last-{days}d"


PROMPT_TEMPLATE = """You are a strategic analyst of the AI industry for the user (the user).

Today's date: {today}.
Planning horizon: the next 5-6 months (until {horizon_date}).

Your task: synthesize a <b>Strategic Outlook</b> — a structured document for the user. They use it for:
1. the user's roadmap sessions with stakeholders — what is in the product by year-end
2. Choosing topics for CFPs (conferences, etc.)
3. Habr articles — riding the wave
4. Personal bets — where to invest learning, which stack to study

RULES:
- NO grandiosity or superlatives ("revolution", "breakthrough", "powerful", "insight")
- NO filler or generic phrases ("important to watch", "must take into account")
- Concrete figures, names, dates — if they are in the data
- If there is not enough data for a point — say so honestly: "little data, keep accumulating"
- Section headings are fixed (see the format)
- DO NOT invent facts that are not in the data

═══════════════════════════════════════════════
ORACLE INDUSTRY FINDINGS from the last {days} days ({findings_count} entries):
═══════════════════════════════════════════════

{findings_block}

═══════════════════════════════════════════════
USER VECTORS AND GOALS (from their memory files):
═══════════════════════════════════════════════

{vectors_block}

═══════════════════════════════════════════════
OUTPUT — markdown of the following structure (headings exactly as shown):
═══════════════════════════════════════════════

# Strategic Outlook — {period_lbl}

**Generated:** {today} | **Corpus:** {findings_count} findings over {days} days

## 🌊 What has settled (a foundation for the roadmap)
3-5 points. Trends/patterns confirmed by several sources. With figures/names/models where available.
If the corpus is small — say so honestly: "a corpus of {findings_count} entries, conclusions are preliminary".

## 🚀 What is on the rise (a bet makes sense)
3-5 points. For each: trend + reason + concrete potential for the user.

## 📉 What is fading or hit a dead end
2-3 points. What not to do or to wind down.
If there is no data — skip the section or a single line "insufficient data".

## 🎯 Alignment with your vector

### 🍥 work
2-4 concrete roadmap actions by year-end.

### 🌍 International level / speaking
Which topics are hot toward September-November. Which CFPs are apt. Tie-in to existing submissions (any conferences present in the vectors).

### 🚀 Own projects
Open-source pipeline / AI freelancer / AI agents — where to focus, which models to take, which templates to borrow from the findings.

### ⚙️ Technical growth
CV/AR/robotics — entry points, what to master.

## 🗺 Roadmap 5-6 months (horizon {horizon_date})
A month-by-month plan. For each month: main topics + 2-3 concrete tasks. Rely on deadlines from the vectors (CFPs, conferences, releases).

## ❓ Watch list (observing, no actions yet)
2-4 points. Topics on the radar, but too early to decide on.

## 🧪 Corpus quality (meta)
A brief assessment: is there enough data, which sources dominate, what is missing in coverage.

═══════════════════════════════════════════════

Write the outlook now. Only markdown in the format above, no preamble or commentary.
"""


def build_prompt(findings: list[dict], days: int, period_lbl: str) -> str:
    today = now_msk().strftime("%Y-%m-%d")
    horizon = (now_msk() + timedelta(days=180)).strftime("%Y-%m-%d")
    return PROMPT_TEMPLATE.format(
        today=today,
        horizon_date=horizon,
        days=days,
        findings_count=len(findings),
        findings_block=format_findings(findings),
        vectors_block=load_vectors(),
        period_lbl=period_lbl,
    )


def save_outlook(content: str, period_lbl: str) -> Path:
    OUTLOOK_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTLOOK_DIR / f"{period_lbl}.md"
    path.write_text(content, encoding="utf-8")
    return path


async def send_tg_summary(
    bot_token: str, chat_id: str, period_lbl: str, path: Path, findings_count: int
):
    msg = (
        f"🗺 <b>Strategic Outlook ready: {period_lbl}</b>\n\n"
        f"📊 Corpus: {findings_count} findings\n"
        f"📝 File: <code>strategy/outlook/{path.name}</code>\n\n"
        f"<i>Strategic sections inside:</i>\n"
        f"• 🌊 What has settled\n"
        f"• 🚀 What is on the rise\n"
        f"• 📉 What is fading\n"
        f"• 🎯 Alignment with the vector (the user's org, speaking, projects, tech growth)\n"
        f"• 🗺 Roadmap 5-6 months\n"
        f"• ❓ Watch list\n\n"
        f"Open the file in Personal — let's discuss."
    )
    await send_text(bot_token, chat_id, msg)


async def main():
    parser = argparse.ArgumentParser(description="Oracle Strategist — outlook for 5-6 months")
    parser.add_argument("--period", default="quarter", choices=["quarter", "month", "custom"])
    parser.add_argument("--days", type=int, default=None, help="If --period=custom, how many days of corpus")
    parser.add_argument("--no-tg", action="store_true", help="Do not send to Telegram")
    args = parser.parse_args()

    if args.period == "quarter":
        days = 90
    elif args.period == "month":
        days = 30
    else:
        days = args.days or 60

    env = load_env()
    setup_proxy(env)
    bot_token = env.get("BOT_TOKEN")
    chat_id = "TELEGRAM_CHAT_ID"

    _log(f"=== oracle strategist start (period={args.period}, days={days}) ===")
    t0 = time.time()

    findings = load_findings_for_period(days)
    _log(f"strategist: loaded {len(findings)} findings for last {days} days")

    period_lbl = period_label(args.period, days)

    prompt = build_prompt(findings, days, period_lbl)
    _log(f"strategist: prompt size {len(prompt)} chars")

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=2,
        timeout=300,
        log_file=LOG_FILE,
    )

    if not result:
        _log("strategist: empty result from Claude")
        return

    path = save_outlook(result, period_lbl)
    _log(f"strategist: saved to {path}")

    if bot_token and not args.no_tg:
        try:
            await send_tg_summary(bot_token, chat_id, period_lbl, path, len(findings))
        except Exception as e:
            _log(f"strategist: tg send failed: {e}")

    elapsed = time.time() - t0
    _log(f"=== oracle strategist done in {elapsed:.0f}s ===")
    print(f"✅ Outlook saved: {path}")


if __name__ == "__main__":
    asyncio.run(main())
