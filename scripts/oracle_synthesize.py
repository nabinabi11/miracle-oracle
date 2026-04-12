#!/usr/bin/env python3
"""
Oracle Synthesize — on-demand cognitive synthesis.

Logic:
1. Takes a query topic (e.g. "agentic")
2. Pulls findings from the DB (FTS5 + optional filters)
3. Passes them to Claude opus with a synthesis prompt (not a list prompt)
4. Returns a meaningful overview: trends, patterns, connections, tie-in to the strategic vectors
5. Optionally saves to strategy/synthesis/{date}_{topic_slug}.md

Usage:
    oracle_synthesize.py "agentic"
    oracle_synthesize.py "voice models" --since=2026-04-01
    oracle_synthesize.py "opensource alternatives" --priority=high --limit=30
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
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

VMEM_PYTHON = PERSONAL_DIR / "scripts" / ".vmemory_venv" / "bin" / "python"
ORACLE_VECTOR_SCRIPT = PERSONAL_DIR / "scripts" / "oracle_vector.py"


def vector_search(query: str, limit: int = 10, dimension: str | None = None) -> list[dict]:
    """Semantic search via oracle_vector.py (subprocess in .vmemory_venv).
    Returns list[{finding_id, title, similarity, ...}]. On error — [].
    """
    if not VMEM_PYTHON.exists() or not ORACLE_VECTOR_SCRIPT.exists():
        return []
    cmd = [str(VMEM_PYTHON), str(ORACLE_VECTOR_SCRIPT), "search", query,
           "--limit", str(limit), "--json"]
    if dimension:
        cmd.extend(["--dim", dimension])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return []
        # Find the JSON line (last line of stdout; the rest is DeprecationWarning + http logs)
        for line in reversed(r.stdout.strip().split("\n")):
            line = line.strip()
            if line.startswith("["):
                return json.loads(line)
        return []
    except Exception:
        return []


def hydrate_findings_by_ids(finding_ids: list[int]) -> list[dict]:
    """Fetch full records by list of ids from oracle.db, in the order of the id list."""
    if not finding_ids:
        return []
    placeholders = ",".join("?" * len(finding_ids))
    conn = oracle_db.get_conn()
    try:
        cur = conn.execute(
            f"SELECT * FROM findings WHERE id IN ({placeholders})",
            finding_ids,
        )
        rows_by_id = {}
        for row in cur.fetchall():
            d = dict(row)
            for jf in ("key_facts", "quotes"):
                if d.get(jf):
                    try:
                        d[jf] = json.loads(d[jf])
                    except Exception:
                        pass
            rows_by_id[d["id"]] = d
        return [rows_by_id[fid] for fid in finding_ids if fid in rows_by_id]
    finally:
        conn.close()


def hybrid_query(text: str, dimension: str | None = None,
                 since: str | None = None, fts_limit: int = 50,
                 vec_limit: int = 20) -> list[dict]:
    """Hybrid FTS + semantic: merges results by finding_id.

    Returns full records from oracle.db, deduplicated.
    Vector hits first (by semantic proximity), then FTS-only additions.
    """
    fts_results = oracle_db.query(
        text=text, dimension=dimension, since=since, limit=fts_limit,
    )
    fts_ids = [r["id"] for r in fts_results]

    vec_results = vector_search(text, limit=vec_limit, dimension=dimension)
    vec_ids = [v["finding_id"] for v in vec_results]

    # Merge: vector first (semantic relevance), then FTS-only additions
    seen = set()
    ordered_ids: list[int] = []
    for fid in vec_ids:
        if fid not in seen:
            seen.add(fid)
            ordered_ids.append(fid)
    for fid in fts_ids:
        if fid not in seen:
            seen.add(fid)
            ordered_ids.append(fid)

    return hydrate_findings_by_ids(ordered_ids)

LOG_FILE = PERSONAL_DIR / "scripts" / "oracle.log"
SYNTHESIS_DIR = PERSONAL_DIR / "strategy" / "synthesis"
TESTER_QUEUE = PERSONAL_DIR / "strategy" / "tester-queue.md"

VECTOR_FILES = [
    "work/vision.md",
    "goals/current.md",
    "tasks/active.md",
    "habr/strategy.md",
]

INDEPENDENCE_TERMS = (
    "Qwen OR Kimi OR MiMo OR DeepSeek OR GLM OR Llama OR Mistral OR "
    "self OR ollama OR vllm OR hosted OR local OR opensource OR weights OR "
    "MoE OR open"
)


def _log(msg: str):
    log_msg(LOG_FILE, msg)


def slugify(text: str, max_len: int = 40) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^a-zа-яё0-9\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    return text[:max_len].strip("-")


def load_vectors_short() -> str:
    parts = []
    for rel in VECTOR_FILES:
        p = PERSONAL_DIR / rel
        if not p.exists():
            continue
        try:
            content = p.read_text(encoding="utf-8")
            if len(content) > 6000:
                content = content[:6000] + "\n\n... (truncated)"
            parts.append(f"### {rel}\n\n{content}\n")
        except Exception as e:
            _log(f"synthesize: cannot read {rel}: {e}")
    return "\n".join(parts)


def format_findings_for_synthesis(findings: list[dict]) -> str:
    lines = []
    for f in findings:
        priority = (f.get("priority") or "low").upper()
        date = (f.get("published_at") or "")[:10]
        line = f"\n[{priority}] [{date}] [{f.get('source_name', '?')}] {f['title']}"
        line += f"\n  URL: {f.get('url', '?')}"
        if f.get("summary_ru"):
            line += f"\n  Essence: {f['summary_ru']}"
        if f.get("what_it_means"):
            line += f"\n  Means: {f['what_it_means']}"
        if f.get("key_facts"):
            facts = f["key_facts"] if isinstance(f["key_facts"], list) else []
            for fact in facts[:3]:
                line += f"\n  • {fact}"
        if f.get("quotes"):
            quotes = f["quotes"] if isinstance(f["quotes"], list) else []
            if quotes:
                line += f'\n  «{quotes[0]}»'
        lines.append(line)
    return "\n".join(lines)


PROMPT_TEMPLATE = """You are a strategic AI-industry analyst for the user (the user).

QUERY: «{query}»

You have {count} findings from the Oracle DB relevant to the query. They are collected from various sources (YouTube/blog of Anthropic, OpenAI, AI Engineer + TG channels of the AI community), over the period from {date_from} to {date_to}.

Your task is to deliver a <b>cognitive synthesis</b>, not a list. That means:
- Highlight the trends/themes/patterns that emerge across the findings
- Point out connections between different sources («OpenAI did this, and Pydantic already has the pattern — which means...»)
- Find contradictions and gaps
- Tie it to the user's strategic vectors (the user's priorities (roadmap, speaking, open-source, AI agents))
- Give concrete actions that follow from this

RULES:
- NO pathos or superlatives («revolution», «breakthrough», «powerful»)
- NO fluff or generic phrases
- Reference specific findings in the synthesis (by url or title)
- If there is too little data for some conclusion — say honestly «the corpus for this thesis is thin, keep accumulating»
- Do NOT invent facts that are not in the data

═══════════════════════════════════════════════
FINDINGS:
═══════════════════════════════════════════════

{findings_block}

═══════════════════════════════════════════════
USER'S VECTORS AND GOALS:
═══════════════════════════════════════════════

{vectors_block}

═══════════════════════════════════════════════
OUTPUT — markdown with the following structure:
═══════════════════════════════════════════════

# Synthesis: {query}

**Corpus:** {count} findings ({date_from} — {date_to})

## 🌊 Main trends
3-5 thematic clusters. For each: the essence of the trend + which sources confirm it + why it matters. With specifics.

## 🔗 Connections between sources
2-4 links. «X did A, Y already has B — together that means C». Specific names, not generic phrasing.

## 🎯 What this means for the user
- the user: what concrete actions in the roadmap
- Speaking (CFP): which topics have gotten hot, for which venues
- Opensource pipeline: which models/patterns to adopt
- Digital cadres: which architectural decisions to carry over
- Tech growth (CV/AR): entry points

## ❓ Contradictions and gaps
What in the findings contradicts each other or the user's vectors. What is missing for a complete picture.

## ⚡ Concrete actions (3-5 items)
As a list. Each: what to do + why + by when it makes sense to do it.

## 🧪 Tester: to verify (2-4 items)
Only concrete models/tools/recipes that can be run through the Tester cadre. Format strictly like this:
- [ ] Try <name> — <why> (<url>)
- [ ] Try <name> — <why> (<url>)

If there is nothing testable in the findings — a single line: «The corpus contains no testable artifacts.»

═══════════════════════════════════════════════

Write the synthesis now. Only markdown in the format above. No preamble.
"""


INDEPENDENCE_PROMPT_TEMPLATE = """You are a strategic AI-industry analyst for the user (the user).

QUERY: «technological independence» (user context: «{query}»)

You have {count} findings from the Oracle DB — opensource models, local stacks, tools for bypassing vendor lock-in, closed announcements from the leaders for contrast. Period from {date_from} to {date_to}.

The user's goal (his words): «achieve technological independence, find the best tools, learn to combine them so that the quality of results is higher than Claude Opus 4.7, while being able to run these models on my own server hardware independently of anyone». A two-stage strategy: (1) opensource via API, (2) self-hosted on my own hardware.

RULES:
- NO pathos or superlatives
- Concrete models/names/numbers/dates
- If there is little data — be honest
- Do NOT invent

═══════════════════════════════════════════════
FINDINGS:
═══════════════════════════════════════════════

{findings_block}

═══════════════════════════════════════════════
USER'S VECTORS:
═══════════════════════════════════════════════

{vectors_block}

═══════════════════════════════════════════════
OUTPUT — markdown with the following structure:
═══════════════════════════════════════════════

# Synthesis: technological independence

**Corpus:** {count} findings ({date_from} — {date_to})

## 🧱 State of the opensource stack
Who is at the cutting edge right now: models + numbers (benchmarks, context, price). With prioritization for the user's pipeline.

## 🔓 Decoupling points from the giants
Where the giants have shown weakness (price, limits, policy) and where opensource has caught up — concrete pairs «Giant X did Y → Opensource Z already offers something similar».

## 🏗 Self-hosted readiness
What can realistically be run on your own hardware today (models + GPU requirements + tools: vLLM/Ollama/llama.cpp/etc).

## 🎯 The user's pipeline
4 candidates (Qwen / GLM / DeepSeek / MiMo, etc.) — which to test first, in what combination, for which tasks (coding / agents / vision / reasoning).

## ❓ What's missing in the corpus
What needs to be collected further to make the answer more complete (tech benchmarks, self-host prices, real-world comparisons).

## 🧪 Tester: to verify (2-4 items)
Only concrete models/recipes/combos to run through the Tester cadre. Format strictly like this:
- [ ] Try <name> — <why> (<url>)

═══════════════════════════════════════════════

Write the synthesis now. Only markdown in the format above. No preamble.
"""


TEMPORAL_PROMPT_TEMPLATE = """You are a strategic AI-industry analyst for the user.

QUERY: «{query}» — TEMPORAL mode (how the focus shifted over time).

You have {count} findings, grouped by month ({date_from} — {date_to}).

Your task is to draw a <b>timeline</b>: show how the topic evolved from month to month. Not just «this happened», but the movement: what emerged, what fell away, where the focus is now.

RULES:
- The monthly breakdown is the main axis of the output
- For each month — 2-4 concrete events/findings (names, numbers)
- Between months — evolution arrows («February: first hints of X → March: X went mainstream → April: alternatives Y appeared»)
- If some month has few records — say honestly «thin month, few conclusions»
- Do not invent

═══════════════════════════════════════════════
FINDINGS BY MONTH:
═══════════════════════════════════════════════

{findings_block}

═══════════════════════════════════════════════
USER'S VECTORS:
═══════════════════════════════════════════════

{vectors_block}

═══════════════════════════════════════════════
OUTPUT — markdown with the following structure:
═══════════════════════════════════════════════

# Synthesis (TEMPORAL): {query}

**Corpus:** {count} findings ({date_from} — {date_to})

## 🕰 Evolution by month
For each month: main events + key names + numbers. Between blocks — evolution links.

## 📈 Trend line
2-3 sentences: where the topic is heading overall, accelerating or slowing, where the inflection points are.

## 🎯 What this means now
Concrete actions for the user based on the trajectory.

## 🧪 Tester: to verify (2-4 items)
Only concrete models/tools to run. Format:
- [ ] Try <name> — <why> (<url>)

═══════════════════════════════════════════════

Write now. Only markdown in the format above.
"""


def format_findings_temporal(findings: list[dict]) -> str:
    """Group by year-month for temporal mode."""
    by_month: dict[str, list[dict]] = {}
    for f in findings:
        date = (f.get("published_at") or "")[:7]
        if not date:
            date = "unknown"
        by_month.setdefault(date, []).append(f)

    parts = []
    for month in sorted(by_month.keys()):
        items = by_month[month]
        parts.append(f"\n═══ {month} ({len(items)} findings) ═══")
        parts.append(format_findings_for_synthesis(items))
    return "\n".join(parts)


def build_prompt(query: str, findings: list[dict], mode: str = "default") -> str:
    if not findings:
        return ""

    dates = [f.get("published_at", "")[:10] for f in findings if f.get("published_at")]
    date_from = min(dates) if dates else "?"
    date_to = max(dates) if dates else "?"

    if mode == "temporal":
        template = TEMPORAL_PROMPT_TEMPLATE
        findings_block = format_findings_temporal(findings)
    elif mode == "independence":
        template = INDEPENDENCE_PROMPT_TEMPLATE
        findings_block = format_findings_for_synthesis(findings)
    else:
        template = PROMPT_TEMPLATE
        findings_block = format_findings_for_synthesis(findings)

    return template.format(
        query=query,
        count=len(findings),
        date_from=date_from,
        date_to=date_to,
        findings_block=findings_block,
        vectors_block=load_vectors_short(),
    )


def save_synthesis(content: str, query: str, suffix: str = "") -> Path:
    SYNTHESIS_DIR.mkdir(parents=True, exist_ok=True)
    date = now_msk().strftime("%Y-%m-%d")
    slug = slugify(query)
    if suffix:
        slug = f"{slug}_{suffix}"
    path = SYNTHESIS_DIR / f"{date}_{slug}.md"
    path.write_text(content, encoding="utf-8")
    return path


TESTER_BLOCK_RE = re.compile(
    r"##\s*🧪\s*Tester[^\n]*\n(.+?)(?=\n##\s|\Z)", re.DOTALL
)


def extract_tester_block(content: str) -> str | None:
    m = TESTER_BLOCK_RE.search(content)
    if not m:
        return None
    body = m.group(1).strip()
    if not body or "no testable artifacts" in body.lower():
        return None
    return body


def save_to_tester_queue(content: str, query: str, mode: str) -> Path | None:
    block = extract_tester_block(content)
    if not block:
        return None
    today = now_msk().strftime("%Y-%m-%d")
    header = f"\n## {today} — {query} ({mode})\n\n{block}\n"
    if TESTER_QUEUE.exists():
        existing = TESTER_QUEUE.read_text(encoding="utf-8")
    else:
        existing = (
            "# 🧪 Tester Queue — queue for verification\n\n"
            "Source: oracle_synthesize.py with the --save-tester flag. "
            "Each block is the extracted «🧪 Tester: to verify» section from a synthesis.\n\n"
            "The Tester cadre (cifra-cadr/tester) picks up tasks from this queue and writes results back.\n\n---\n"
        )
    TESTER_QUEUE.write_text(existing + header, encoding="utf-8")
    return TESTER_QUEUE


async def main():
    parser = argparse.ArgumentParser(description="Oracle Synthesize — on-demand cognitive synthesis")
    parser.add_argument("query", help="Topic for synthesis (e.g. 'agentic')")
    parser.add_argument("--category", help="Filter by category")
    parser.add_argument("--source", help="Filter by source_name")
    parser.add_argument("--priority", choices=["low", "medium", "high", "urgent"])
    parser.add_argument(
        "--dim",
        choices=["direction", "tools", "hardware", "independence"],
        help="Oracle dimension: direction (industry/giants), tools (models/tools), hardware, independence (tech independence, special prompt)",
    )
    parser.add_argument("--temporal", action="store_true", help="Temporal mode: trend line by months")
    parser.add_argument("--save-tester", action="store_true", help="Extract the «🧪 Tester» block and append to strategy/tester-queue.md")
    parser.add_argument("--since", help="ISO date")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--no-save", action="store_true", help="Output only, without saving a file")
    args = parser.parse_args()

    env = load_env()
    setup_proxy(env)

    # Mode selection
    if args.dim == "independence":
        mode = "independence"
    elif args.temporal:
        mode = "temporal"
    else:
        mode = "default"

    # Query: independence goes wider (OR-composition of opensource entities), the rest — filter by dim
    if mode == "independence":
        text_query = INDEPENDENCE_TERMS
        dim_filter = None
    else:
        text_query = args.query
        dim_filter = args.dim if args.dim in ("direction", "tools", "hardware") else None

    _log(f"=== oracle synthesize start: query='{args.query}' mode={mode} dim={dim_filter} ===")
    t0 = time.time()

    # Hybrid: vector + FTS5. Vector captures semantics (the query «lightweight models» will find MiMo/Kimi
    # without exact words), FTS5 fills in exact matches. Deduplication by finding_id.
    findings = hybrid_query(
        text=text_query,
        dimension=dim_filter,
        since=args.since,
        fts_limit=max(args.limit, 30),
        vec_limit=min(args.limit, 20),
    )
    # Apply additional filters (category/source/priority) post-hoc
    if args.category:
        findings = [f for f in findings if f.get("category") == args.category]
    if args.source:
        findings = [f for f in findings if f.get("source_name") == args.source]
    if args.priority:
        findings = [f for f in findings if f.get("priority") == args.priority]
    findings = findings[: args.limit]
    _log(f"synthesize: hybrid matched {len(findings)} findings (mode={mode})")

    if not findings:
        print(f"❌ No findings for query «{args.query}» (mode={mode}, dim={dim_filter}). Corpus is empty or filters are too narrow.")
        return

    print(f"📊 Corpus: {len(findings)} findings. Mode: {mode}. Synthesizing...")

    prompt = build_prompt(args.query, findings, mode=mode)
    result = call_claude(
        prompt,
        model="claude-opus-4-7",
        max_turns=2,
        timeout=300,
        log_file=LOG_FILE,
    )

    if not result:
        print("❌ Claude returned nothing. See scripts/oracle.log")
        return

    print()
    print(result)

    if not args.no_save:
        suffix_parts = []
        if mode != "default":
            suffix_parts.append(mode)
        elif args.dim:
            suffix_parts.append(args.dim)
        suffix = "_".join(suffix_parts)
        path = save_synthesis(result, args.query, suffix=suffix)
        print(f"\n💾 Saved: {path}")

    if args.save_tester:
        tq = save_to_tester_queue(result, args.query, mode if mode != "default" else (args.dim or "synthesis"))
        if tq:
            print(f"🧪 Tester queue updated: {tq}")
            _log(f"synthesize: tester block appended to {tq}")
        else:
            print("🧪 The synthesis had no «Tester: to verify» block (or it was empty).")

    elapsed = time.time() - t0
    _log(f"=== oracle synthesize done in {elapsed:.0f}s ===")


if __name__ == "__main__":
    asyncio.run(main())
