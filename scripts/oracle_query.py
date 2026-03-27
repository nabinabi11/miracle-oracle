#!/usr/bin/env python3
"""
Oracle query CLI — search findings DB.

Examples:
    oracle_query.py "task horizon Dario"
    oracle_query.py "GPT-5" --category=models
    oracle_query.py --priority=urgent --since=2026-04-01
    oracle_query.py --stats
    oracle_query.py --json "agentic patterns" > out.json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import oracle_db


PRIORITY_EMOJI = {
    "urgent": "🚨",
    "high": "🔥",
    "medium": "⭐",
    "low": "•",
}


def fmt_human(results: list[dict]) -> str:
    if not results:
        return "(no findings)"

    lines = []
    for r in results:
        emoji = PRIORITY_EMOJI.get(r.get("priority") or "low", "•")
        lines.append(f"\n{emoji} {r['title']}")
        meta = [r.get("source_name") or "?"]
        if r.get("published_at"):
            meta.append(r["published_at"][:16].replace("T", " "))
        if r.get("category"):
            meta.append(r["category"])
        if r.get("captured_via"):
            meta.append(f"via {r['captured_via']}")
        lines.append(f"  📡 {' | '.join(meta)}")
        if r.get("url"):
            lines.append(f"  🔗 {r['url']}")
        if r.get("summary_ru"):
            lines.append(f"  Summary: {r['summary_ru']}")
        if r.get("what_it_means"):
            lines.append(f"  💡 {r['what_it_means']}")
        if r.get("quotes"):
            quotes = r["quotes"]
            if isinstance(quotes, list) and quotes:
                lines.append(f"  «{quotes[0]}»")
        if r.get("transcript_path"):
            lines.append(f"  📝 transcript: {r['transcript_path']}")
    return "\n".join(lines)


def fmt_stats(s: dict) -> str:
    out = [f"Total findings: {s['total']}"]
    if s["by_category"]:
        out.append("\nBy category:")
        for k, v in s["by_category"].items():
            out.append(f"  {k or '(none)':20s} {v}")
    if s["by_source"]:
        out.append("\nBy source:")
        for k, v in s["by_source"].items():
            out.append(f"  {k:25s} {v}")
    if s["by_priority"]:
        out.append("\nBy priority:")
        for k, v in s["by_priority"].items():
            emoji = PRIORITY_EMOJI.get(k or "low", "•")
            out.append(f"  {emoji} {k or '(none)':10s} {v}")
    if s["by_captured_via"]:
        out.append("\nBy capture method:")
        for k, v in s["by_captured_via"].items():
            out.append(f"  {k or '(none)':15s} {v}")
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(
        description="Oracle findings query — search over the accumulated database"
    )
    parser.add_argument("text", nargs="?", default=None, help="FTS5 query (optional)")
    parser.add_argument("--category", help="Filter by category")
    parser.add_argument("--source", help="Filter by source_name (e.g. Anthropic)")
    parser.add_argument(
        "--priority", choices=["low", "medium", "high", "urgent"],
        help="Filter by priority",
    )
    parser.add_argument("--since", help="ISO date (2026-04-01)")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--stats", action="store_true", help="Database stats")
    args = parser.parse_args()

    if args.stats:
        s = oracle_db.stats()
        if args.json:
            print(json.dumps(s, indent=2, ensure_ascii=False))
        else:
            print(fmt_stats(s))
        return

    results = oracle_db.query(
        text=args.text,
        category=args.category,
        source=args.source,
        priority=args.priority,
        since=args.since,
        limit=args.limit,
    )

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(fmt_human(results))
        print(f"\n— {len(results)} findings —")


if __name__ == "__main__":
    main()
