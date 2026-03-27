#!/usr/bin/env python3
"""
Oracle ETL: parses notes/digest-picks.md (accumulated picks from news_digest)
and loads it into oracle.db.

Input format:
    ## YYYY-MM-DD

    ### 🔥 Right on target (or 🔥 Right on target without emoji)

    | Finding | Where to apply | Link | Status |
    |---------|---------------|--------|--------|
    | **Title** description | apply | [text](url) | 🆕 |

    ### 🟡 Useful, not urgent
    [same as above]

Mapping:
- 🔥 Right on target → priority=high
- 🟡 Useful, not urgent → priority=medium
- source_type='tg_digest', source_name='news_digest'
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import oracle_db

PERSONAL_DIR = Path.home() / "projects" / "personal"
PICKS_FILE = PERSONAL_DIR / "notes" / "digest-picks.md"


DATE_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)
SECTION_RE = re.compile(r"^###\s+(.+?)$", re.MULTILINE)
LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s\)]+)\)")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")


def categorize(section_title: str) -> str | None:
    """Map section heading to priority. Returns None if section irrelevant."""
    s = section_title.lower()
    if "right on target" in s or "🔥" in section_title:
        return "high"
    if "useful" in s or "🟡" in section_title:
        return "medium"
    return None


def parse_table_row(row: str) -> dict | None:
    """Parse one markdown table row into a finding dict.

    Row format: | Finding | Where to apply | Link | Status |
    """
    cells = [c.strip() for c in row.split("|")]
    cells = [c for c in cells if c]
    if len(cells) < 3:
        return None
    if cells[0].startswith("---") or cells[0].lower() in ("finding", "findings"):
        return None

    finding_cell = cells[0]
    apply_cell = cells[1] if len(cells) > 1 else ""
    link_cell = cells[2] if len(cells) > 2 else ""

    bold_match = BOLD_RE.search(finding_cell)
    if bold_match:
        title = bold_match.group(1).strip()
        description_after = finding_cell[bold_match.end():].strip(" —-:")
    else:
        title = finding_cell.split(" — ")[0].split(":")[0].strip()
        description_after = finding_cell

    link_match = LINK_RE.search(link_cell)
    url = link_match.group(2) if link_match else None

    if not title or not url:
        return None

    summary_parts = []
    if description_after and description_after != title:
        summary_parts.append(description_after)
    if apply_cell:
        summary_parts.append(f"Where to apply: {apply_cell}")
    summary = " | ".join(summary_parts)

    return {
        "title": title[:300],
        "url": url,
        "summary_ru": summary[:1000],
        "what_it_means": apply_cell[:500] if apply_cell else None,
    }


def parse_picks_sections(text: str, date_str: str) -> list[dict]:
    """Parse ### priority sections + table rows. All findings get published=date_str."""
    findings = []
    section_matches = list(SECTION_RE.finditer(text))
    for j, sm in enumerate(section_matches):
        sec_title = sm.group(1)
        priority = categorize(sec_title)
        if not priority:
            continue
        sec_start = sm.end()
        sec_end = section_matches[j + 1].start() if j + 1 < len(section_matches) else len(text)
        sec_body = text[sec_start:sec_end]

        for line in sec_body.splitlines():
            line = line.strip()
            if not line.startswith("|"):
                continue
            row = parse_table_row(line)
            if not row:
                continue
            row["published"] = date_str + "T00:00:00+03:00"
            row["priority"] = priority
            findings.append(row)
    return findings


def parse_picks_text(text: str, default_date: str) -> list[dict]:
    """Parse picks blob with or without `## YYYY-MM-DD` headers."""
    date_matches = list(DATE_RE.finditer(text))
    if not date_matches:
        return parse_picks_sections(text, default_date)

    findings = []
    for i, dm in enumerate(date_matches):
        date_str = dm.group(1)
        chunk_start = dm.end()
        chunk_end = date_matches[i + 1].start() if i + 1 < len(date_matches) else len(text)
        chunk = text[chunk_start:chunk_end]
        findings.extend(parse_picks_sections(chunk, date_str))
    return findings


def parse_picks_file(path: Path) -> list[dict]:
    """Parse digest-picks.md → list of finding dicts."""
    text = path.read_text(encoding="utf-8")
    return parse_picks_text(text, default_date="1970-01-01")


def main():
    parser = argparse.ArgumentParser(description="ETL digest-picks.md → oracle.db")
    parser.add_argument("--dry", action="store_true", help="Do not write to the DB")
    parser.add_argument("--file", default=str(PICKS_FILE))
    args = parser.parse_args()

    f = Path(args.file)
    if not f.exists():
        print(f"No file: {f}")
        return

    findings = parse_picks_file(f)
    print(f"📄 {f.name}: parsed {len(findings)} picks")
    by_priority = {}
    by_date = {}
    for fn in findings:
        by_priority[fn["priority"]] = by_priority.get(fn["priority"], 0) + 1
        d = fn["published"][:10]
        by_date[d] = by_date.get(d, 0) + 1
    print(f"   by priority: {by_priority}")
    print(f"   by date: {len(by_date)} days (from {min(by_date)} to {max(by_date)})")

    if args.dry:
        print("\n=== examples (--dry, not writing) ===")
        for fn in findings[:5]:
            emoji = "🔥" if fn["priority"] == "high" else "🟡"
            print(f"\n{emoji} [{fn['published'][:10]}] {fn['title']}")
            if fn["url"]:
                print(f"   🔗 {fn['url']}")
            if fn.get("what_it_means"):
                print(f"   → {fn['what_it_means']}")
        return

    inserted = 0
    failed = 0
    for fn in findings:
        item = {
            "title": fn["title"],
            "url": fn["url"],
            "video_id": None,
            "published": fn["published"],
        }
        analysis = {
            "valuable": True,
            "priority": fn["priority"],
            "category": "tg_pick",
            "summary_ru": fn["summary_ru"],
            "what_it_means": fn.get("what_it_means"),
            "key_facts": [],
            "quotes": [],
        }
        try:
            oracle_db.insert_finding(
                item, source_name="news_digest", source_type="tg_digest",
                analysis=analysis, captured_via="etl_picks",
            )
            inserted += 1
        except Exception as e:
            failed += 1
            print(f"   ❌ {fn['title'][:60]}: {e}")

    print(f"\n✅ Inserted into DB: {inserted}, errors: {failed}")


if __name__ == "__main__":
    main()
