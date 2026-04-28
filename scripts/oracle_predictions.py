#!/usr/bin/env python3
"""
Oracle Predictions — the Oracle's weekly predictive layer.

Goal: the fourth dimension of the Oracle's mission — turn the corpus of facts into
verifiable forecasts with confidence levels and deadlines. Each forecast is later
checked by oracle_calibrate.py to build a track record.

Pipeline:
1. Takes the last 90 days of findings from oracle.db (high/medium/urgent)
2. Pulls in the latest oracle-brief.md and oracle-outlook-snapshot.md (context)
3. Claude Opus generates 5-7 structured forecasts
4. Writes to strategy/oracle-predictions.md (the current list)
5. In parallel, duplicates a copy to strategy/predictions-archive/YYYY-MM-DD.md
   (for later calibration by oracle_calibrate.py)

Run: weekly on Tuesday at 07:00 MSK via oracle-predictions.timer.
Not to be confused with oracle_brief / oracle_outlook — those produce a slice and
a horizon; this one produces verifiable hypotheses.
"""

import fcntl
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import (
    PERSONAL_DIR,
    call_claude,
    load_env,
    log_msg,
    now_msk,
    setup_proxy,
)
import oracle_db

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
LOCK_FILE = Path("/tmp/oracle_predictions.lock")
STRATEGY_DIR = PERSONAL_DIR / "strategy"
PREDICTIONS_FILE = STRATEGY_DIR / "oracle-predictions.md"
ARCHIVE_DIR = STRATEGY_DIR / "predictions-archive"
BRIEF_FILE = STRATEGY_DIR / "oracle-brief.md"
OUTLOOK_FILE = STRATEGY_DIR / "oracle-outlook-snapshot.md"

DAYS_WINDOW = 90
MAX_FINDINGS_PER_DIM = 30

OFFICIAL_SOURCES = {
    "Anthropic", "Anthropic News", "OpenAI", "OpenAI News",
    "Google AI Blog", "Google DeepMind", "Google DeepMind Blog",
    "NVIDIA", "NVIDIA Blog", "NVIDIA Developer", "AMD",
    "AI Engineer",
}


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def collect_findings_by_dim() -> dict[str, list[dict]]:
    since = (now_msk() - timedelta(days=DAYS_WINDOW)).date().isoformat()
    result = {}
    for dim in ("direction", "tools", "independence", "hardware"):
        rows = oracle_db.query(dimension=dim, since=since, limit=300)
        rows = [r for r in rows if (r.get("priority") or "low") in ("high", "medium", "urgent")]
        rows = rows[:MAX_FINDINGS_PER_DIM]
        result[dim] = rows
    return result


def format_findings_block(rows: list[dict]) -> str:
    if not rows:
        return "(no findings in window)"
    sorted_rows = sorted(rows, key=lambda r: r.get("published_at") or "", reverse=True)
    today = now_msk().date()
    lines = []
    for r in sorted_rows:
        date_full = r.get("published_at") or ""
        date_short = date_full[:10]
        try:
            d = datetime.fromisoformat(date_full.replace("Z", "+00:00")).date()
            age_str = f"{(today - d).days}d ago"
        except Exception:
            age_str = ""
        priority = (r.get("priority") or "low").upper()
        source = r.get("source_name") or "?"
        is_official = source in OFFICIAL_SOURCES
        tags = []
        if is_official:
            tags.append("OFFICIAL")
        tag_str = " [" + " ".join(tags) + "]" if tags else ""

        line = f"[{date_short} / {age_str}] [{priority}]{tag_str} ({source}) {r['title']}"
        if r.get("summary_ru"):
            line += f"\n  → {r['summary_ru'][:280]}"
        if r.get("what_it_means"):
            line += f"\n  → means: {r['what_it_means'][:180]}"
        lines.append(line)
    return "\n\n".join(lines)


def load_recent_context() -> str:
    """Pulls in the fresh brief and outlook — context of the current picture."""
    parts = []
    for label, p in (("BRIEF", BRIEF_FILE), ("OUTLOOK", OUTLOOK_FILE)):
        if not p.exists():
            continue
        try:
            content = p.read_text(encoding="utf-8")
            if len(content) > 5000:
                content = content[:5000] + "\n... (truncated)"
            parts.append(f"=== {label} ({p.name}) ===\n{content}")
        except Exception as e:
            _log(f"predictions: cannot read {p}: {e}")
    return "\n\n".join(parts)


PROMPT = """⚠️ CRITICAL: DO NOT use any tools (Write, Edit, Bash, etc.). Just return the finished markdown as the final answer in a plain message. There is no need to write files — the calling script does that itself.

You are a strategic analyst of the AI industry. Your task is to formulate 5-7 VERIFIABLE FORECASTS based on the Oracle's corpus of facts.

Today is {today}. This is not a slice or general conclusions — these are concrete bets that in N weeks/months can be checked against new facts: did they come true or not.

═══════════════════════════════════════════════
📐 EXEMPLAR OF A QUALITY FORECAST
═══════════════════════════════════════════════

The Habr article "AI subscriptions are a time bomb" (2026-05-16):

FORECAST: AI subscription prices will rise 2-10× within 18 months.

WHAT CONFIRMS IT:
- Microsoft loses >$20/mo per Copilot user (Marketplace, 2026)
- Anthropic spends $8 per $1 of revenue (analysis)
- Nick Turley (VP OpenAI) called subscriptions "an accidental mistake" (Marketplace)
- GitHub moves to per-token billing from 2026-06-01
- OpenAI launched Pro at $100/mo as "the real price"
- OpenAI $665B compute commitments by 2030

WHAT REFUTES IT:
- No counter-signals (none of the giants is lowering prices)

LOGICAL BRIDGE:
Subscriptions are loss-making by orders of magnitude → infrastructure commitments are enormous → IPO squeezes margins → the subscription/reality gap will be closed via price → the first signs of increases are visible right now

LEVEL: 🔴 (bridge of 6 facts, mechanism described, visible confirmations, verifiable deadline)

VERIFICATION DEADLINE: by 2027-11-16

THIS IS THE STRUCTURE EVERY FORECAST OF YOURS SHOULD HAVE.

═══════════════════════════════════════════════
🎯 CONFIDENCE LEVELS
═══════════════════════════════════════════════

🟢 OBSERVATION — something that already happened (not a forecast, an anchor fact, you may give 1-2 for context)
🟡 HYPOTHESIS — weak signal, 1-2 facts, direction unclear
🟠 FORECAST — a bridge of 3+ consistent facts, direction is present
🔴 CONFIDENT FORECAST — bridge + timing + mechanism + visible confirmations

═══════════════════════════════════════════════
ORACLE CORPUS from the last {days} days:
═══════════════════════════════════════════════

▶ DIRECTION (where the industry is heading + announcements from the giants):
{direction_block}

▶ TOOLS (top models/tools):
{tools_block}

▶ INDEPENDENCE (technological independence, open-source):
{independence_block}

▶ HARDWARE (hardware/GPU/chips/robotics):
{hardware_block}

═══════════════════════════════════════════════
FRESH BRIEF + OUTLOOK (for the overall picture):
═══════════════════════════════════════════════

{context_block}

═══════════════════════════════════════════════
OUTPUT — markdown of the following structure:
═══════════════════════════════════════════════

# Oracle Predictions — {today}

<i>5-7 verifiable forecasts based on the corpus. Each — with an evidence base, a logical bridge and a verification deadline. Archive copy: predictions-archive/{today}.md</i>

## Summary

Briefly (3-4 lines): which topics became the basis for forecasts on this iteration (e.g.: subscription model, open-source stack, autonomous agents, hardware bottlenecks). No analysis, just a thematic overview.

---

## 🔴 Forecast 1: [short one-line thesis]

<b>Level:</b> 🔴 (or 🟠 / 🟡 — choose honestly)
<b>Verification deadline:</b> by YYYY-MM-DD (a concrete date, 2-12 months ahead of today)

<b>What confirms it:</b>
- F1: fact + source + date
- F2: fact + source + date
- F3: fact + source + date

<b>What refutes it:</b>
- F4: counter-signal or "no counter-signals in the corpus"

<b>Logical bridge:</b>
1-3 sentences on how the thesis is derived from these facts. This is the most important part — the connection between facts and the forecast, so that in 6 months one can come back and check the logic.

<b>What it means for verification:</b>
1-2 sentences — which fresh facts in the future will confirm/refute the forecast (what to look for in the corpus by the verification deadline).

---

## 🟠 Forecast 2: ...

[same structure]

---

[5-7 forecasts total. Distribution across levels: roughly 1-2 🔴, 2-3 🟠, 1-2 🟡. If there are no facts for 🔴 — do not stretch artificially, better to tag honestly 🟡 or 🟠]

═══════════════════════════════════════════════

RULES:
- 5-7 forecasts. Fewer = underloaded, more = diluted
- EVERY forecast with a concrete verification date (not "in the future", but by 2026-08-31)
- A one-line thesis — a verifiable bet, not "something will change"
- At least 3 facts in support for 🟠 and 🔴; for 🟡 you may have 1-2 + honestly tag "weak signal"
- Counter-signals are a serious part, do not skip them. "No counter-signals" is also valid
- The logical bridge is mandatory. Without it a forecast = guesswork
- Choose the level HONESTLY. If the corpus is not enough for 🔴 — set 🟠 or 🟡, do not overreach
- Forecasts vary by topic (models / economics / architecture / hardware / standards) — not all about one thing
- No "sales/products/what it means for the user personally" — this is standalone industry analysis
- No "not X, but Y" constructions

Write the predictions now. Only markdown in the format above. No preamble or commentary."""


def build_prompt(by_dim: dict[str, list[dict]]) -> str:
    today = now_msk().strftime("%Y-%m-%d")
    return PROMPT.format(
        today=today,
        days=DAYS_WINDOW,
        direction_block=format_findings_block(by_dim.get("direction", [])),
        tools_block=format_findings_block(by_dim.get("tools", [])),
        independence_block=format_findings_block(by_dim.get("independence", [])),
        hardware_block=format_findings_block(by_dim.get("hardware", [])),
        context_block=load_recent_context() or "(no fresh brief/outlook)",
    )


def main():
    lock_fp = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("predictions: another instance is running, skip")
        return

    env = load_env()
    setup_proxy(env)

    _log("=== oracle predictions start ===")
    t0 = time.time()

    by_dim = collect_findings_by_dim()
    counts = {k: len(v) for k, v in by_dim.items()}
    total = sum(counts.values())
    _log(f"predictions: collected {total} findings — {counts}")

    if total == 0:
        _log("predictions: empty corpus, skipping")
        return

    prompt = build_prompt(by_dim)
    _log(f"predictions: prompt {len(prompt)} chars")

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=12,
        timeout=600,
        log_file=LOG_FILE,
    )

    if not result:
        _log("predictions: claude empty result")
        return

    if len(result) < 300:
        _log(f"predictions: claude returned too little ({len(result)} chars), skipping write")
        return

    STRATEGY_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    PREDICTIONS_FILE.write_text(result, encoding="utf-8")
    _log(f"predictions: saved to {PREDICTIONS_FILE} ({len(result)} chars)")

    today = now_msk().strftime("%Y-%m-%d")
    archive_file = ARCHIVE_DIR / f"{today}.md"
    archive_file.write_text(result, encoding="utf-8")
    _log(f"predictions: archived to {archive_file}")

    elapsed = time.time() - t0
    _log(f"=== oracle predictions done in {elapsed:.0f}s ===")


if __name__ == "__main__":
    main()
