#!/usr/bin/env python3
"""
Oracle ETL: parses strategy/daily-raw/*.md and loads it into oracle.db.

Supports --dry: shows what would be inserted without a commit.

Record format in .md (as written by append_to_daily_raw):

    ## {emoji} {title}
    **Source:** {source_name}
    **URL:** {url}
    **Date:** {published}
    **Category:** {category}
    **Priority:** {priority}

    **Summary:** {summary_ru}

    **Facts:**
    - fact1
    - fact2

    **Quotes:**
    > quote1

    **What it means:** {what_it_means}

    ---
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import oracle_db

PERSONAL_DIR = Path.home() / "projects" / "personal"
DAILY_RAW_DIR = PERSONAL_DIR / "strategy" / "daily-raw"

PRIORITY_EMOJIS = {"🚨", "🔥", "⭐", "•"}


def split_sections(text: str) -> list[str]:
    """Split markdown into per-finding sections by `\\n---\\n` separator.

    Skips header (everything before first `## `).
    """
    parts = re.split(r"\n---\s*\n", text)
    sections = []
    for p in parts:
        if "## " in p:
            sections.append(p.strip())
    return sections


def strip_emoji_prefix(title: str) -> str:
    """Remove leading priority emoji + space from title."""
    title = title.strip()
    for em in PRIORITY_EMOJIS:
        if title.startswith(em):
            return title[len(em):].strip()
    return title


def parse_section(section: str) -> dict | None:
    """Parse one section into a finding dict, or None on failure."""
    title_match = re.search(r"^##\s+(.+?)$", section, re.MULTILINE)
    if not title_match:
        return None
    title = strip_emoji_prefix(title_match.group(1))

    def field(name: str) -> str | None:
        m = re.search(rf"\*\*{re.escape(name)}:\*\*\s*(.+?)(?:\n|$)", section)
        return m.group(1).strip() if m else None

    source_name = field("Source")
    url = field("URL")
    published = field("Date")
    category = field("Category")
    priority = field("Priority")
    summary_ru = field("Summary")
    what_it_means = field("What it means")

    if not (source_name and url and title):
        return None

    facts = []
    facts_match = re.search(
        r"\*\*Facts:\*\*\s*\n((?:- .+\n?)+)", section
    )
    if facts_match:
        facts = [
            line[2:].strip()
            for line in facts_match.group(1).splitlines()
            if line.startswith("- ")
        ]

    quotes = []
    quotes_match = re.search(
        r"\*\*Quotes:\*\*\s*\n((?:> .+\n?)+)", section
    )
    if quotes_match:
        quotes = [
            line[2:].strip()
            for line in quotes_match.group(1).splitlines()
            if line.startswith("> ")
        ]

    video_id = None
    yt_match = re.search(r"youtube\.com/watch\?v=([\w-]+)", url)
    if yt_match:
        video_id = yt_match.group(1)

    return {
        "title": title,
        "url": url,
        "video_id": video_id,
        "published": published,
        "source_name": source_name,
        "source_type": "youtube" if video_id else "blog",
        "analysis": {
            "valuable": True,
            "priority": priority.lower() if priority else None,
            "category": category,
            "summary_ru": summary_ru,
            "what_it_means": what_it_means,
            "key_facts": facts,
            "quotes": quotes,
        },
    }


def parse_file(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    findings = []
    for section in split_sections(text):
        parsed = parse_section(section)
        if parsed:
            findings.append(parsed)
    return findings


def main():
    parser = argparse.ArgumentParser(description="ETL: daily-raw .md → oracle.db")
    parser.add_argument(
        "--dry", action="store_true",
        help="Show what would be inserted, without writing to the DB",
    )
    parser.add_argument(
        "--dir", default=str(DAILY_RAW_DIR),
        help=f"Directory with .md files (default {DAILY_RAW_DIR})",
    )
    parser.add_argument(
        "--file", help="Parse a SINGLE file (for testing)",
    )
    args = parser.parse_args()

    if args.file:
        files = [Path(args.file)]
    else:
        files = sorted(Path(args.dir).glob("*.md"))

    if not files:
        print(f"No files in {args.dir}")
        return

    total_findings = 0
    inserted = 0

    for f in files:
        findings = parse_file(f)
        if not findings:
            continue
        print(f"\n📄 {f.name}: {len(findings)} findings")
        for fnd in findings:
            total_findings += 1
            emoji = {
                "urgent": "🚨", "high": "🔥",
                "medium": "⭐", "low": "•"
            }.get(fnd["analysis"].get("priority") or "low", "•")
            print(f"  {emoji} {fnd['title']}")
            print(f"     📡 {fnd['source_name']} | {fnd['published'] or '?'} | {fnd['analysis'].get('category') or '?'}")

            if args.dry:
                continue

            item = {
                "title": fnd["title"],
                "url": fnd["url"],
                "video_id": fnd["video_id"],
                "published": fnd["published"],
            }
            try:
                fid = oracle_db.insert_finding(
                    item,
                    source_name=fnd["source_name"],
                    source_type=fnd["source_type"],
                    analysis=fnd["analysis"],
                    captured_via="etl",
                )
                inserted += 1
            except Exception as e:
                print(f"     ❌ insert failed: {e}")

    print(f"\n— total findings parsed: {total_findings}")
    if args.dry:
        print(f"— --dry mode: nothing inserted")
    else:
        print(f"— inserted into DB: {inserted}")


if __name__ == "__main__":
    main()
