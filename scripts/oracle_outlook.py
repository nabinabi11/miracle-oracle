#!/usr/bin/env python3
"""
Oracle Outlook — a weekly compact snapshot of the 5-6 month outlook.

Goal: the third dimension of the Oracle's mission — the "~6 month outlook".
Should sit in the assistant's L1 alongside oracle-brief.md, so that in
conversations with the user about horizon/plans the assistant knows where the
industry is heading and what it means for them.

Pipeline:
1. Takes the last 90 days of findings from oracle.db across all dimensions
2. Pulls in the user's vectors (vision, roadmap, smart-2026, identity, habr)
3. Claude Opus generates a ~1.5 KB 6-month outlook snapshot in a lively style
4. Writes to strategy/oracle-outlook-snapshot.md

Run: weekly on Monday at 06:00 MSK via oracle-outlook.timer.
Not to be confused with oracle_strategist.py — that produces a FULL outlook on demand.
"""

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
STRATEGY_DIR = PERSONAL_DIR / "strategy"
OUTLOOK_FILE = STRATEGY_DIR / "oracle-outlook-snapshot.md"

DAYS_WINDOW = 90
MAX_FINDINGS_PER_DIM = 60

VECTOR_FILES = [
    "work/vision.md",
    "work/roadmap.md",
    "work/smart-2026.md",
    "goals/current.md",
    "tasks/active.md",
    "profile/identity.md",
    "habr/strategy.md",
]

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


def load_vectors() -> str:
    parts = []
    for rel in VECTOR_FILES:
        p = PERSONAL_DIR / rel
        if not p.exists():
            continue
        try:
            content = p.read_text(encoding="utf-8")
            if len(content) > 5000:
                content = content[:5000] + "\n... (truncated)"
            parts.append(f"### {rel}\n\n{content}\n")
        except Exception as e:
            _log(f"outlook: cannot read {rel}: {e}")
    return "\n".join(parts)


PROMPT = """⚠️ CRITICAL: DO NOT use tools (Write, Edit, Bash, etc.). Just return the finished markdown as a plain text response. The calling script will write it to a file.

You are a strategic analyst of the AI industry with a 6-month planning horizon.

Your task is to write an ANALYTICAL OUTLOOK SNAPSHOT with forecasts and confidence levels. This is NOT a list of trends, but cohesive analysis: thesis → evidence base → bridge → forecast with a stated verification deadline.

Today is {today}. The snapshot horizon is until {horizon} (~6 months).

═══════════════════════════════════════════════
📐 ANALYSIS STYLE EXEMPLAR
═══════════════════════════════════════════════

The Habr article "Every AI subscription is a time bomb" (2026-05-16) is a model of analyst work:

— THESIS: "AI subscriptions are loss-making; after IPO prices will rise 2-10× over 18 months"
— FACTS (with sources): Microsoft −$20/mo per user (Marketplace 2026), Anthropic $8 of spend per $1 of revenue, Nick Turley/OpenAI: "subscriptions were an accidental mistake", GitHub per-token from 2026-06-01, OpenAI: burn $115B by 2029
— LOGICAL BRIDGE: unprofitability → $665B commitments → IPO squeezes margin → the subscription/reality gap becomes existential → first signals visible
— FORECAST: 2-10× growth / 18-month horizon / mechanism described

This exemplar works because there is a CONNECTION. Do the same — each section of the snapshot should be mini-analysis with this structure.

═══════════════════════════════════════════════
🎯 CONFIDENCE LEVELS — tag forecasts
═══════════════════════════════════════════════

🟢 OBSERVATION — something that already happened
🟡 HYPOTHESIS — weak signal, direction unclear
🟠 FORECAST — a bridge of 3+ consistent facts
🔴 CONFIDENT FORECAST — bridge + timing + mechanism + visible confirmations

Tag in parentheses: <code>(🟠 ~3 mo)</code>, <code>(🔴 by November)</code>. On significant analytical statements.

═══════════════════════════════════════════════
ORACLE CORPUS from the last {days} days (priority high/medium/urgent):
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
USER VECTORS AND GOALS (for the "Planning horizon" section):
═══════════════════════════════════════════════

{vectors_block}

═══════════════════════════════════════════════
OUTPUT — markdown of the following structure:
═══════════════════════════════════════════════

# Oracle Outlook — {today}

<i>Analytical outlook for 6 months (until {horizon}). With forecasts and confidence levels. Updated weekly.</i>

## Where the industry is heading (main thesis of the half-year)
A cohesive paragraph ~120-160 words with an analytical structure:
1. Thesis about the key shift of the half-year (one sentence)
2. 3-5 facts as an evidence base — what Anthropic / OpenAI / Google is doing right now (with dates, names, sources)
3. Logical bridge — why these facts lead to the thesis
4. Forecast with a confidence level — what happens by the end of the horizon and why

## Open source and vendor independence
A cohesive paragraph ~100-130 words. Thesis: which open-source stack will be workable by November. Facts — concrete models (Qwen / GLM / DeepSeek / MiMo / Kimi), benchmarks, licenses, prices. Bridge — what exactly that means for technological independence. Forecast with a confidence level + closing windows (e.g. MiMo Orbit Grant until 05-27).

## Hardware and compute
A cohesive paragraph ~80-110 words. Thesis about compute availability over the horizon. Facts — Anthropic Colossus 1, NVIDIA free API, Agibot/Lyra/HY-Embodied, etc. Bridge — what that means for the barrier to entry. Forecast: where there will be scarcity, where surplus. If data is thin — say so honestly: "the corpus is still small, we only see X (🟡 hypothesis)".

## Planning horizon by strategic direction
A cohesive paragraph ~100-140 words. Tie industry theses to the user's strategic directions (as described in their vectors): the user / speaking at conferences / open-source pipeline / AI agents / technical growth (CV/AR).

IMPORTANT: this is a planning horizon by strategic direction, WITHOUT commercial/product projections. Not "sell X to clients Y", but "continual goal-pursuit architecture is becoming standard → time to rethink the approach to personal agents". The level is growth directions, not product ideas. With confidence levels on forecasts.

═══════════════════════════════════════════════

RULES:
- ANALYSIS with forecasts, tag 🟢🟡🟠🔴
- Cohesive text, WITHOUT bullet lists inside sections
- Target length — 400-550 words across 4 sections
- Concrete names/figures/dates from the corpus
- Fresh (Nd ago < 14) outweighs old; [OFFICIAL] outweighs aggregators
- Chronology of transitions ("was X in April → became Y after Z")
- Do not make things up. Corpus is thin — "insufficient data"
- No "not X, but Y" constructions

Write the snapshot now. Only markdown in the format above. No preamble or commentary."""


def build_prompt(by_dim: dict[str, list[dict]]) -> str:
    today = now_msk().strftime("%Y-%m-%d")
    horizon = (now_msk() + timedelta(days=180)).strftime("%Y-%m-%d")
    return PROMPT.format(
        today=today,
        horizon=horizon,
        days=DAYS_WINDOW,
        direction_block=format_findings_block(by_dim.get("direction", [])),
        tools_block=format_findings_block(by_dim.get("tools", [])),
        independence_block=format_findings_block(by_dim.get("independence", [])),
        hardware_block=format_findings_block(by_dim.get("hardware", [])),
        vectors_block=load_vectors(),
    )


def main():
    env = load_env()
    setup_proxy(env)

    _log("=== oracle outlook start ===")
    t0 = time.time()

    by_dim = collect_findings_by_dim()
    counts = {k: len(v) for k, v in by_dim.items()}
    total = sum(counts.values())
    _log(f"outlook: collected {total} findings — {counts}")

    if total == 0:
        _log("outlook: empty corpus, skipping")
        return

    prompt = build_prompt(by_dim)
    _log(f"outlook: prompt {len(prompt)} chars")

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=12,
        timeout=600,
        log_file=LOG_FILE,
    )

    if not result:
        _log("outlook: claude empty result")
        return

    if len(result) < 200:
        _log(f"outlook: claude returned too little ({len(result)} chars), skipping write")
        return

    STRATEGY_DIR.mkdir(parents=True, exist_ok=True)
    OUTLOOK_FILE.write_text(result, encoding="utf-8")
    _log(f"outlook: saved to {OUTLOOK_FILE} ({len(result)} chars)")

    elapsed = time.time() - t0
    _log(f"=== oracle outlook done in {elapsed:.0f}s ===")


if __name__ == "__main__":
    main()
