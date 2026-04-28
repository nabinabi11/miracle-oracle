#!/usr/bin/env python3
"""
Oracle Brief — a compact, human-readable snapshot of the AI industry's state.

Goal: give the user's assistant background knowledge of the industry at the start
of every session. NOT a report, NOT a deadline list, but living, cohesive prose.

Pipeline:
1. Takes the last 30 days of findings from oracle.db across all dimensions
2. Pulls in the latest 2 synthesis files + the latest weekly-digest
3. Claude Opus condenses into ≤2 KB of cohesive text (4 short sections by dim)
4. Writes to strategy/oracle-brief.md

Run: daily (~05:30) via oracle-brief.timer.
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
LOCK_FILE = Path("/tmp/oracle_brief.lock")
STRATEGY_DIR = PERSONAL_DIR / "strategy"
BRIEF_FILE = STRATEGY_DIR / "oracle-brief.md"
SYNTHESIS_DIR = STRATEGY_DIR / "synthesis"
WEEKLY_DIR = STRATEGY_DIR / "weekly-digest"

DAYS_WINDOW = 30
MAX_FINDINGS_PER_DIM = 40


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def collect_findings_by_dim() -> dict[str, list[dict]]:
    """Take fresh findings per dimension, excluding low-priority."""
    since = (now_msk() - timedelta(days=DAYS_WINDOW)).date().isoformat()
    result = {}
    for dim in ("direction", "tools", "independence", "hardware"):
        dim_filter = dim if dim != "independence" else None
        rows = oracle_db.query(
            dimension=dim_filter,
            since=since,
            limit=200,
        )
        rows = [r for r in rows if (r.get("priority") or "low") in ("high", "medium", "urgent")]
        rows = rows[:MAX_FINDINGS_PER_DIM]
        if dim == "independence":
            keys = ("Qwen", "Kimi", "MiMo", "DeepSeek", "GLM", "Llama", "Mistral",
                    "ollama", "vllm", "open-weight", "opensource", "self-host", "local")
            rows = [
                r for r in rows
                if any(k.lower() in (r.get("title") or "").lower() or
                       k.lower() in (r.get("summary_ru") or "").lower()
                       for k in keys)
            ][:MAX_FINDINGS_PER_DIM]
        result[dim] = rows
    return result


OFFICIAL_SOURCES = {
    "Anthropic", "Anthropic News", "OpenAI", "OpenAI News",
    "Google AI Blog", "Google DeepMind", "Google DeepMind Blog",
    "NVIDIA", "NVIDIA Blog", "NVIDIA Developer", "AMD",
    "AI Engineer",  # official conference
}


def format_findings_block(rows: list[dict]) -> str:
    """Format findings for the prompt. Sorts by date DESC (freshest on top).
    Each entry carries a date and "N days ago" (explicit temporal distance).
    [OFFICIAL] marks official company sources.
    [OLDER] marks entries older than 7 days — a signal that it is already historical.
    """
    if not rows:
        return "(no findings in window)"

    sorted_rows = sorted(
        rows,
        key=lambda r: r.get("published_at") or "",
        reverse=True,
    )

    today = now_msk().date()
    lines = []
    for r in sorted_rows:
        date_full = (r.get("published_at") or "")
        date_short = date_full[:10]

        # Temporal distance
        age_str = ""
        try:
            d = datetime.fromisoformat(date_full.replace("Z", "+00:00")).date()
            days = (today - d).days
            age_str = f"{days}d ago"
        except Exception:
            pass

        priority = (r.get("priority") or "low").upper()
        source = r.get("source_name") or "?"
        is_official = source in OFFICIAL_SOURCES

        tags = []
        if is_official:
            tags.append("OFFICIAL")
        if age_str and age_str.startswith(tuple(str(n) for n in range(8, 100))):
            # 8d ago and older → OLDER (7d and younger is fresh)
            tags.append("OLDER")
        tag_str = " [" + " ".join(tags) + "]" if tags else ""

        line = f"[{date_short} / {age_str}] [{priority}]{tag_str} ({source}) {r['title']}"
        if r.get("summary_ru"):
            line += f"\n  → {r['summary_ru'][:300]}"
        if r.get("what_it_means"):
            line += f"\n  → means: {r['what_it_means'][:200]}"
        lines.append(line)
    return "\n\n".join(lines)


def collect_recent_synthesis(limit: int = 2) -> str:
    if not SYNTHESIS_DIR.exists():
        return ""
    files = sorted(SYNTHESIS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    parts = []
    for f in files[:limit]:
        content = f.read_text(encoding="utf-8")
        if len(content) > 4000:
            content = content[:4000] + "\n... (truncated)"
        parts.append(f"=== {f.name} ===\n{content}")
    return "\n\n".join(parts)


def collect_last_weekly_digest() -> str:
    if not WEEKLY_DIR.exists():
        return ""
    files = sorted(WEEKLY_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return ""
    content = files[0].read_text(encoding="utf-8")
    if len(content) > 4000:
        content = content[:4000] + "\n... (truncated)"
    return f"=== {files[0].name} ===\n{content}"


PROMPT = """⚠️ CRITICAL: DO NOT use tools (Write, Edit, Bash, etc.). Just return the finished markdown as a plain text response. The calling script will write it to a file.

You are a strategic analyst of the AI industry. Your task is to write an ANALYTICAL BRIEF that reads in a minute and leaves the sense of "I understand where the industry is heading and why".

A brief is NOT a dump of facts. NOT a news list. NOT a report.

It is analysis: THESIS → EVIDENCE BASE → LOGICAL BRIDGE → FORECAST WITH A CONFIDENCE LEVEL. A dump of terms destroys the reader's attention.

═══════════════════════════════════════════════
📐 STYLE EXEMPLAR (what quality analysis should look like)
═══════════════════════════════════════════════

The Habr article "Every AI subscription is a time bomb" (2026-05-16) is the gold standard:

— Main thesis: "AI companies sell compute below cost. After IPO, prices will rise 2-10× over 18 months"
— Evidence base (6 heterogeneous facts with sources):
  • Microsoft loses >$20/mo per Copilot user (Marketplace, 2026)
  • Anthropic spends $8 per $1 of subscription revenue
  • Nick Turley (VP OpenAI) called subscriptions "an accidental mistake" (Marketplace)
  • GitHub moves to per-token billing from June 1, 2026
  • OpenAI projects burning $115B by 2029
  • OpenAI launched a Pro tier at $100/mo as "the real price"
— Logical bridge (5 steps):
  1) Unprofitability confirmed by executives
  2) $665B compute commitments require returns
  3) IPO = investor pressure on margins
  4) Mechanism: the pressure to close the price→cost gap becomes existential
  5) First signals already visible (GitHub, Microsoft, OpenAI raising prices)
— Forecast: 2-10× growth over 18 months. The most disruptive line item in IT budgets

The structure works because there is a CONNECTION between the facts, not a mere listing of them. Your task is to do the same.

═══════════════════════════════════════════════
🎯 CONFIDENCE LEVELS — tag every analytical statement
═══════════════════════════════════════════════

🟢 OBSERVATION — something that already happened, with direct evidence
🟡 HYPOTHESIS — weak signal, 1-2 facts, direction unclear
🟠 FORECAST — a bridge of 3+ consistent facts, direction is clear
🔴 CONFIDENT FORECAST — bridge + timing + mechanism + visible confirmations

Tag in parentheses after a statement: <code>(🟠 forecast)</code>, <code>(🔴 ~6 mo)</code>. Not every sentence, but every significant analytical statement.

═══════════════════════════════════════════════
⚠️ FRESHNESS PRIORITY + CHRONOLOGY
═══════════════════════════════════════════════

Each entry is tagged `[YYYY-MM-DD / Nd ago]` plus tags:
• `[OFFICIAL]` — official company channel (Anthropic News, OpenAI News, Google AI Blog, DeepMind, NVIDIA)
• `[OLDER]` — entry older than 7 days (historical context)

Chronology rule:
1. The current situation is defined by the freshest entry; [OFFICIAL] outweighs an aggregator when dates are equal
2. Older items are not ignored — they show the trajectory ("was X in April → became Y after Z")
3. Entries are sorted DESC, freshest on top

═══════════════════════════════════════════════
SOURCES — findings from the last {days} days:
═══════════════════════════════════════════════

▶ DIRECTION (where the industry is heading + announcements from the giants):
{direction_block}

▶ TOOLS (top models/tools):
{tools_block}

▶ INDEPENDENCE (technological independence, open-source stack):
{independence_block}

▶ HARDWARE (hardware/GPU/chips/robotics):
{hardware_block}

═══════════════════════════════════════════════
RECENT SYNTHESES (context, do not retell):
═══════════════════════════════════════════════

{synthesis_block}

═══════════════════════════════════════════════
LATEST WEEKLY DIGEST:
═══════════════════════════════════════════════

{weekly_block}

═══════════════════════════════════════════════
OUTPUT — ONLY the following structure (markdown):
═══════════════════════════════════════════════

# Oracle Brief — {today}

<i>Analytical slice of the industry. Theses with an evidence base and forecasts.</i>

## 🆕 WHAT HAPPENED (last 1-2 days)
A cohesive paragraph ~50-80 words. ONLY [OFFICIAL] and age ≤ 2d. What shipped from Anthropic / OpenAI / DeepMind / Google / NVIDIA. If 48h of silence — a single line "In the last day the official channels are quiet." This is a hand on the pulse — no analysis, just a fresh fact.

## 🧭 MAIN THESIS OF THE HALF-YEAR
One cohesive paragraph ~120-180 words, STRUCTURED as analysis:

1. First the THESIS in 1-2 sentences — where the industry is heading, what is happening RIGHT NOW that matters most
2. Then 3-5 facts from the corpus as an evidence base (with dates, names, sources)
3. Logical bridge — why these facts lead to exactly this thesis
4. Forecast with a confidence level and timing — what happens next and when

This is the CORE of the brief. Not an event dump, but cohesive analysis. Example phrasing: "The industrialization of agents in the enterprise has become a fact (🟢): Intercom runs 90% of PRs through Claude Code with 17.6% auto-approval under SOC2/HIPAA, PFF dismantled scrum (2 engineers = 10× over 4 months), NVIDIA rolled out Codex to 23K engineers. All three are independent confirmations from April-May. By the end of 2026 (🟠) the agent-developer at large companies will become a background process with a mobile supervisor — Codex /goal set the bar at weeks of autonomy, OpenAI moved the approval loop into the ChatGPT app."

## 🛠 TOOLING STACK
A cohesive paragraph ~70-100 words. Thesis: which models/frameworks are currently the de facto standard, and on what basis that is evident. Concrete names in the flow. One or two forecasts with a confidence level — what becomes the norm in 2-3 months.

## 🔓 VENDOR INDEPENDENCE
A cohesive paragraph ~70-100 words. Thesis: where open-source has caught up with / overtaken closed models, and what confirms it. The Qwen/MiMo/DeepSeek/GLM/Kimi stack — what is current. Forecast: window/risk zone (e.g. MiMo Orbit Grant until 05-27, then DeepSeek V4 via ANTHROPIC_BASE_URL).

## ⚙️ HARDWARE AND FORM FACTOR
A cohesive paragraph ~50-80 words. Thesis about compute availability and form factor. If the corpus is thin — say so honestly: "accumulating, we only see X (🟡 hypothesis)".

## 📰 CORPORATE BACKGROUND
2-4 compact bullets (one line each, marker "• "). Deals/partnerships/product announcements — just the fact, no analysis. This is company status, not an industry shift.

═══════════════════════════════════════════════

RULES:
- ANALYSIS, not a dump. Thesis → facts as evidence → bridge → forecast
- Tag the confidence level 🟢🟡🟠🔴 on significant statements
- In sections 🧭/🛠/🔓/⚙️ — cohesive text. In 🆕 and 📰 — short bullets are acceptable
- No deadlines or advice — this is industry analysis, not the user's plan
- No empty generalizations ("the industry is developing fast") — concrete names, figures, sources, dates
- Do not make things up. No data — "the corpus is still thin on this topic"
- No "not X, but Y" constructions. Describe without oppositions
- Target length — 400-550 words
- Today is {today}

Write the brief now. Only markdown in the format above. No preamble or commentary."""


def build_prompt(by_dim: dict[str, list[dict]]) -> str:
    today = now_msk().strftime("%Y-%m-%d")
    return PROMPT.format(
        today=today,
        days=DAYS_WINDOW,
        direction_block=format_findings_block(by_dim.get("direction", [])),
        tools_block=format_findings_block(by_dim.get("tools", [])),
        independence_block=format_findings_block(by_dim.get("independence", [])),
        hardware_block=format_findings_block(by_dim.get("hardware", [])),
        synthesis_block=collect_recent_synthesis(limit=2) or "(no recent syntheses)",
        weekly_block=collect_last_weekly_digest() or "(no weekly digest)",
    )


def main():
    lock_fp = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("brief: another instance is running, skip")
        return

    env = load_env()
    setup_proxy(env)

    _log("=== oracle brief start ===")
    t0 = time.time()

    by_dim = collect_findings_by_dim()
    counts = {k: len(v) for k, v in by_dim.items()}
    total = sum(counts.values())
    _log(f"brief: collected {total} findings — {counts}")

    if total == 0:
        _log("brief: empty corpus, skipping")
        return

    prompt = build_prompt(by_dim)
    _log(f"brief: prompt {len(prompt)} chars")

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=12,
        timeout=480,
        log_file=LOG_FILE,
    )

    if not result:
        _log("brief: claude empty result")
        return

    if len(result) < 200:
        _log(f"brief: claude returned too little ({len(result)} chars), skipping write")
        return

    STRATEGY_DIR.mkdir(parents=True, exist_ok=True)
    BRIEF_FILE.write_text(result, encoding="utf-8")
    _log(f"brief: saved to {BRIEF_FILE} ({len(result)} chars)")

    elapsed = time.time() - t0
    _log(f"=== oracle brief done in {elapsed:.0f}s ===")


if __name__ == "__main__":
    main()
