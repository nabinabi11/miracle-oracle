#!/usr/bin/env python3
"""
Oracle Calibrate — monthly verification of past predictions and the Oracle's track record.

Goal: build a trust instrument for the Oracle's predictions. Once a month it walks
through the prediction archive, picks the ones whose check date has already arrived, and via
Claude Opus checks them against the current corpus of findings — came true / didn't come true /
weak signal. The result accumulates in oracle-track-record.md.

Pipeline:
1. Scans strategy/predictions-archive/*.md — all archived predictions
2. Parses metadata for each (thesis, level, check date)
3. Picks the ones whose check date has passed and which have NOT been verified yet
4. For each, searches oracle.db for recent findings on the topic (via the thesis in FTS)
5. Claude Opus evaluates: ✅ came true / ❌ didn't come true / ⏳ weak signal
6. Writes the verdict to oracle-track-record.md (cumulative)
7. Updates .verified-status in the archive file so it isn't checked again

Runs: monthly on the 1st at 07:00 MSK via oracle-calibrate.timer.
"""

import json
import os
import re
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
ARCHIVE_DIR = STRATEGY_DIR / "predictions-archive"
TRACK_RECORD_FILE = STRATEGY_DIR / "oracle-track-record.md"
VERIFIED_MARKER = ".verified-status.json"


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def get_verified_status() -> dict:
    """Stores {archive_filename: {prediction_id: verdict}} to avoid re-checking."""
    p = ARCHIVE_DIR / VERIFIED_MARKER
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_verified_status(status: dict):
    p = ARCHIVE_DIR / VERIFIED_MARKER
    p.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")


PREDICTION_BLOCK_RE = re.compile(
    r"##\s+(🟢|🟡|🟠|🔴)\s+Prediction\s+(\d+):\s+(.+?)\n(.*?)(?=\n##\s+|\Z)",
    re.DOTALL,
)
DATE_RE = re.compile(r"<b>Check date:</b>\s*by\s*(\d{4}-\d{2}-\d{2})")


def parse_archive_file(path: Path) -> list[dict]:
    """Parses an archive file and returns a list of predictions."""
    text = path.read_text(encoding="utf-8")
    result = []
    for m in PREDICTION_BLOCK_RE.finditer(text):
        level, idx, tezis, body = m.group(1), m.group(2), m.group(3).strip(), m.group(4)
        date_match = DATE_RE.search(body)
        deadline = date_match.group(1) if date_match else None
        result.append({
            "id": f"{path.stem}_p{idx}",
            "level": level,
            "tezis": tezis,
            "body": body.strip(),
            "deadline": deadline,
            "source_file": path.name,
        })
    return result


def collect_predictions_due_for_check() -> list[dict]:
    """Collects predictions from the archive whose deadline has passed and which are unverified."""
    if not ARCHIVE_DIR.exists():
        return []
    verified = get_verified_status()
    today = now_msk().date().isoformat()
    result = []
    for f in sorted(ARCHIVE_DIR.glob("*.md")):
        already_verified = verified.get(f.name, {})
        for pred in parse_archive_file(f):
            if not pred["deadline"]:
                continue
            if pred["deadline"] > today:
                continue  # too early
            if pred["id"] in already_verified:
                continue  # already checked
            result.append(pred)
    return result


def search_corpus_for_topic(tezis: str, since_days: int = 180) -> list[dict]:
    """Rough search for relevant findings — pick nouns/names from the thesis
    and search via FTS. Input covers the last 180 days."""
    since = (now_msk() - timedelta(days=since_days)).date().isoformat()
    rows = oracle_db.query(since=since, limit=500)
    # Simple relevance — by keyword matches from the thesis
    # (smarter would be via oracle_vector, but we avoid the dependency)
    keywords = [w.strip(".,;:()[]") for w in tezis.split() if len(w) > 4]
    matched = []
    for r in rows:
        text = " ".join([
            (r.get("title") or ""),
            (r.get("summary_ru") or ""),
            (r.get("what_it_means") or ""),
        ]).lower()
        score = sum(1 for k in keywords if k.lower() in text)
        if score >= 2:  # at least 2 keys match
            matched.append((score, r))
    matched.sort(key=lambda t: (-t[0], t[1].get("published_at") or ""))
    return [r for _, r in matched[:30]]


CALIBRATION_PROMPT = """⚠️ CRITICAL: do NOT use tools (Write, Edit, Bash, etc.). Just return finished markdown as a plain text response.

You are a calibrator of AI-industry predictions. Before you is a prediction made N days/weeks/months ago, and a fresh corpus of relevant facts.

Your task is to deliver an HONEST verdict: the prediction came true, didn't come true, or is a weak signal.

═══════════════════════════════════════════════
PREDICTION FROM THE ARCHIVE
═══════════════════════════════════════════════

Created on: {created}
Check date: {deadline}
Confidence level: {level}

Thesis: {tezis}

Body:
{body}

═══════════════════════════════════════════════
FRESH FACTS FROM THE CORPUS (presumably relevant to the thesis)
═══════════════════════════════════════════════

{facts_block}

═══════════════════════════════════════════════
DELIVER A VERDICT — markdown with the following structure
═══════════════════════════════════════════════

<b>Verdict:</b> ✅ came true / ❌ didn't come true / ⏳ weak signal / ❓ insufficient data

<b>Rationale:</b>
1-3 sentences. Which of the fresh facts confirm or refute the thesis. If there's little data — say so honestly: "insufficient data for a verdict, need N more months of observation".

<b>Supporting quotes:</b>
- F1: fact with date and source (from the fresh ones, not from the old prediction)
- F2: ...
- F3: ...

<b>Calibration lesson:</b>
1-2 sentences. What this case says about how the Oracle works — where it was accurate, where it overestimated, what to learn (for example: "level 🔴 was justified, the bridge of 6 facts held" or "should have set 🟠 — the corpus was incomplete").

═══════════════════════════════════════════════
Only this block. No preamble or commentary."""


def calibrate_prediction(pred: dict) -> str:
    facts = search_corpus_for_topic(pred["tezis"], since_days=180)
    if not facts:
        facts_block = "(no relevant facts in the corpus over the last 180 days)"
    else:
        lines = []
        for r in facts:
            date_short = (r.get("published_at") or "")[:10]
            source = r.get("source_name") or "?"
            line = f"[{date_short}] ({source}) {r['title']}"
            if r.get("summary_ru"):
                line += f"\n  → {r['summary_ru'][:280]}"
            lines.append(line)
        facts_block = "\n\n".join(lines)

    # source_file has the format YYYY-MM-DD.md, hence the created date
    created = pred["source_file"].replace(".md", "")

    prompt = CALIBRATION_PROMPT.format(
        created=created,
        deadline=pred["deadline"],
        level=pred["level"],
        tezis=pred["tezis"],
        body=pred["body"][:3000],
        facts_block=facts_block[:8000],
    )

    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=2,
        timeout=180,
        log_file=LOG_FILE,
    )
    return result or "(calibration error — Claude returned an empty response)"


def append_to_track_record(pred: dict, verdict_text: str):
    today = now_msk().strftime("%Y-%m-%d")
    if not TRACK_RECORD_FILE.exists():
        TRACK_RECORD_FILE.write_text(
            "# Oracle Track Record\n\n<i>Cumulative log of Oracle prediction verification. "
            "Each entry is a prediction from predictions-archive/ + a verdict via fresh facts.</i>\n\n",
            encoding="utf-8",
        )

    entry = (
        f"\n---\n\n"
        f"## {pred['level']} «{pred['tezis']}»\n\n"
        f"<b>Archive:</b> <code>{pred['source_file']}</code> (id {pred['id']})\n"
        f"<b>Created:</b> {pred['source_file'].replace('.md', '')}\n"
        f"<b>Check date:</b> {pred['deadline']}\n"
        f"<b>Verified:</b> {today}\n\n"
        f"{verdict_text}\n"
    )

    with open(TRACK_RECORD_FILE, "a", encoding="utf-8") as f:
        f.write(entry)


def extract_verdict_emoji(verdict_text: str) -> str:
    for marker in ("✅", "❌", "⏳", "❓"):
        if marker in verdict_text:
            return marker
    return "❓"


def main():
    env = load_env()
    setup_proxy(env)

    _log("=== oracle calibrate start ===")
    t0 = time.time()

    if not ARCHIVE_DIR.exists():
        _log("calibrate: no archive dir, skipping")
        return

    due = collect_predictions_due_for_check()
    _log(f"calibrate: {len(due)} predictions due for check")

    if not due:
        return

    verified = get_verified_status()

    for pred in due:
        _log(f"calibrate: checking {pred['id']} ({pred['level']} — {pred['tezis'][:60]})")
        try:
            verdict_text = calibrate_prediction(pred)
            if not verdict_text or len(verdict_text) < 50:
                _log(f"calibrate: skipping {pred['id']} — empty verdict")
                continue
            append_to_track_record(pred, verdict_text)
            emoji = extract_verdict_emoji(verdict_text)
            verified.setdefault(pred["source_file"], {})[pred["id"]] = {
                "verdict": emoji,
                "checked_at": now_msk().isoformat(),
            }
            save_verified_status(verified)
            _log(f"calibrate: {pred['id']} → {emoji}")
        except Exception as e:
            _log(f"calibrate: error on {pred['id']}: {e}")

    elapsed = time.time() - t0
    _log(f"=== oracle calibrate done in {elapsed:.0f}s, {len(due)} checked ===")


if __name__ == "__main__":
    main()
