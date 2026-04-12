#!/usr/bin/env python3
"""
Oracle Reclassify Dimensions — a one-off script for re-tagging old records.

Context: during the backfill of 160 news_digest picks, all of them ended up with dimension='tools'.
Among them there are direction items (announcements from the giants), independence items (opensource models),
and hardware items (GPU/chips). This script classifies each record via Claude Haiku
in batches and assigns the correct dimension.

Usage:
    oracle_reclassify_dimensions.py --dry            # dry run
    oracle_reclassify_dimensions.py                   # live run
    oracle_reclassify_dimensions.py --batch-size 25   # tuning
    oracle_reclassify_dimensions.py --limit 50        # for testing
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

os.environ.pop("CLAUDECODE", None)

sys.path.insert(0, str(Path(__file__).parent))
from agent_utils import PERSONAL_DIR, call_claude, load_env, log_msg, setup_proxy
import oracle_db

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"


def _log(msg: str):
    log_msg(LOG_FILE, msg)


CLASSIFY_PROMPT = """You classify Oracle records (a database of AI-industry findings) into 4 dimensions.

DEFINITIONS:

1) **direction** — announcements and moves by the industry giants (Anthropic, OpenAI, Google DeepMind, Meta, xAI, Microsoft Research). What they released, which limits/prices they changed, which trends they set. This also includes strategic reporting on where the industry is heading.

2) **tools** — concrete tools, frameworks, libraries, extensions, development patterns you can pick up and try. Pydantic Logfire, GraphRAG-SDK, Mirage (a virtual FS for agents), Claude Code plugins, RAG frameworks, MCP servers, prompting techniques. NOT the models themselves.

3) **independence** — opensource models, local stacks, tools for escaping vendor lock-in. Qwen, Kimi, MiMo, DeepSeek, GLM, Llama, Mistral, vLLM, Ollama, llama.cpp, self-hosting, Apache/MIT weights, ANTHROPIC_BASE_URL workarounds, OpenRouter, Cloud.ru OpenAI-compatible. Everything that helps "move away from Opus".

4) **hardware** — GPUs, chips, data centers, server hardware, robotics. NVIDIA Blackwell, H100/H200, AMD Instinct, Tesla Dojo/Optimus, Boston Dynamics, Figure AI, Unitree, data centers, GPU-cluster rental, edge devices.

PRIORITIES for borderline cases:
- hardware > independence > direction > tools
- If a record is about an opensource model (Qwen 3.6, MiMo V2.5, DeepSeek V4) — it's **independence**, even if it's a "tool"
- If a record is about an NVIDIA cluster of 220K GPUs rented by Anthropic — it's **hardware**, not direction
- If a record is about Anthropic Routines / OpenAI Codex / Google Gemini — it's **direction**
- Everything else — **tools**

═══════════════════════════════════════════════
RECORDS TO CLASSIFY:
═══════════════════════════════════════════════

{records_block}

═══════════════════════════════════════════════
OUTPUT — STRICTLY a JSON array with no text before or after:
═══════════════════════════════════════════════

[{{"id": 1, "dim": "tools"}}, {{"id": 2, "dim": "independence"}}, ...]

RULES:
- Cover ALL records from the input, do not skip any
- dim ∈ {{"direction", "tools", "independence", "hardware"}} — no other values
- No text except JSON. No ```json fences. Start straight with [
"""


def collect_records(only_unknown: bool, limit: int | None) -> list[dict]:
    """Returns records to be reclassified.

    only_unknown=True → only dimension='unknown' (never classified)
    only_unknown=False → 'tools' + 'unknown' (backfilled + unclassified)
    """
    conn = oracle_db.get_conn()
    try:
        if only_unknown:
            sql = "SELECT id, title, summary_ru, what_it_means, url, source_name, dimension FROM findings WHERE dimension = 'unknown'"
        else:
            sql = "SELECT id, title, summary_ru, what_it_means, url, source_name, dimension FROM findings WHERE dimension IN ('tools', 'unknown')"
        sql += " ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def format_record_for_prompt(rec: dict) -> str:
    parts = [f"[id={rec['id']}] [{rec.get('source_name', '?')}] {rec['title']}"]
    if rec.get("summary_ru"):
        parts.append(f"  Summary: {rec['summary_ru'][:300]}")
    if rec.get("what_it_means"):
        parts.append(f"  Means: {rec['what_it_means'][:200]}")
    if rec.get("url"):
        parts.append(f"  URL: {rec['url']}")
    return "\n".join(parts)


JSON_RE = re.compile(r"\[\s*\{.*?\}\s*\]", re.DOTALL)


def parse_classification(raw: str) -> dict[int, str]:
    """Parses a JSON array [{id, dim}, ...] → {id: dim}."""
    if not raw:
        return {}
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw)
    m = JSON_RE.search(raw)
    if m:
        raw = m.group(0)
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as e:
        _log(f"reclassify: JSON parse fail — {e}; raw[:300]={raw[:300]}")
        return {}
    out = {}
    valid = {"direction", "tools", "independence", "hardware"}
    for item in items:
        if not isinstance(item, dict):
            continue
        rid = item.get("id")
        dim = item.get("dim")
        if isinstance(rid, int) and dim in valid:
            out[rid] = dim
    return out


def classify_batch(batch: list[dict]) -> dict[int, str]:
    """Run a single batch through Haiku."""
    records_block = "\n\n".join(format_record_for_prompt(r) for r in batch)
    prompt = CLASSIFY_PROMPT.format(records_block=records_block)
    result = call_claude(
        prompt,
        model="claude-haiku-4-5-20251001",
        max_turns=2,
        timeout=120,
        log_file=LOG_FILE,
    )
    if not result:
        _log(f"reclassify: empty result for batch of {len(batch)}")
        return {}
    return parse_classification(result)


def apply_updates(updates: dict[int, str]):
    if not updates:
        return 0
    conn = oracle_db.get_conn()
    n = 0
    try:
        for rid, dim in updates.items():
            cur = conn.execute(
                "UPDATE findings SET dimension = ? WHERE id = ?", (dim, rid)
            )
            n += cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Re-classify Oracle findings dimensions via Claude Haiku")
    parser.add_argument("--dry", action="store_true", help="Do not write to the DB, only show")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--limit", type=int, default=None, help="Limit the number of records (for testing)")
    parser.add_argument("--only-unknown", action="store_true", help="Only records with dimension='unknown'")
    args = parser.parse_args()

    env = load_env()
    setup_proxy(env)

    records = collect_records(only_unknown=args.only_unknown, limit=args.limit)
    _log(f"=== reclassify start: {len(records)} records, batch={args.batch_size}, dry={args.dry} ===")
    print(f"📊 To reclassify: {len(records)} records. Batches: {(len(records) + args.batch_size - 1) // args.batch_size}")

    if not records:
        print("Nothing to reclassify.")
        return

    all_updates: dict[int, str] = {}
    t0 = time.time()
    failed_ids: list[int] = []

    for i in range(0, len(records), args.batch_size):
        batch = records[i : i + args.batch_size]
        batch_no = i // args.batch_size + 1
        print(f"  Batch {batch_no}/{(len(records) + args.batch_size - 1) // args.batch_size} ({len(batch)} records)... ", end="", flush=True)
        updates = classify_batch(batch)
        if not updates:
            print("FAIL")
            failed_ids.extend(r["id"] for r in batch)
            continue
        # Which items in the batch got no classification
        missing = [r["id"] for r in batch if r["id"] not in updates]
        if missing:
            failed_ids.extend(missing)
        all_updates.update(updates)
        elapsed = time.time() - t0
        print(f"OK ({len(updates)}/{len(batch)}, {elapsed:.0f}s)")

    print(f"\n📋 Total classified: {len(all_updates)}/{len(records)}")
    if failed_ids:
        print(f"⚠ Not classified: {len(failed_ids)} (id: {failed_ids[:10]}{'...' if len(failed_ids) > 10 else ''})")

    # Distribution over the new dims
    dim_counts: dict[str, int] = {}
    changes_count = 0
    by_id = {r["id"]: r for r in records}
    for rid, new_dim in all_updates.items():
        dim_counts[new_dim] = dim_counts.get(new_dim, 0) + 1
        old = by_id[rid].get("dimension") or "?"
        if old != new_dim:
            changes_count += 1
    print(f"📊 Distribution: {dim_counts}")
    print(f"🔄 Changes against the current dimension: {changes_count}")

    # Examples of changes
    print("\n=== Examples of changes ===")
    shown = 0
    for rid, new_dim in all_updates.items():
        old = by_id[rid].get("dimension") or "?"
        if old != new_dim and shown < 8:
            title = by_id[rid].get("title", "?")[:60]
            print(f"  [{rid}] {old} → {new_dim}: {title}")
            shown += 1

    if args.dry:
        print("\n--dry — not touching the DB.")
        return

    n = apply_updates(all_updates)
    print(f"\n✅ Written to DB: {n} rows")
    _log(f"=== reclassify done: updated {n} rows, changes {changes_count} ===")


if __name__ == "__main__":
    main()
