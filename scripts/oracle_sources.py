#!/usr/bin/env python3
"""
Oracle Sources — the single list of Oracle sources and its editing.

Sources live in strategy/sources.json. It is read by:
  - oracle_scout.py  → youtube / blogs / sitemaps (RSS + sitemap collection)
  - news_digest.py   → telegram (t.me/s/ parsing)

The module provides:
  - load()                     the whole config (dict), with defaults if the file is missing
  - youtube()/blogs()/sitemaps()/telegram()  ready-made lists in the format the scripts expect
  - add_* / remove             editing with validation and dedup

CLI (always prints a JSON result):
  python3 oracle_sources.py --list
  python3 oracle_sources.py --list youtube
  python3 oracle_sources.py --add-youtube UCxxxx --name "Qwen" --priority medium --dimension multimodal
  python3 oracle_sources.py --add-blog https://site/rss.xml --name "..." --dimension multimodal
  python3 oracle_sources.py --add-sitemap https://site/sitemap.xml --name "..." --paths /blog/,/news/
  python3 oracle_sources.py --add-telegram qwen_ai --name "Qwen TG"
  python3 oracle_sources.py --remove youtube UCxxxx
  python3 oracle_sources.py --remove telegram qwen_ai

Design: sources.json is the single source of truth. If the file is missing or corrupt,
the collection scripts fall back to their built-in DEFAULTS (safe for prod).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ORACLE_HOME = Path(os.environ.get("ORACLE_HOME", str(Path.home() / ".oracle")))
SOURCES_JSON = ORACLE_HOME / "strategy" / "sources.json"

KINDS = {"youtube", "blogs", "sitemaps", "telegram"}
PRIORITIES = {"urgent", "high", "medium", "low"}
# canonical dimensions; freeform is allowed, but for validation we suggest this set
DIMENSIONS = {"direction", "tools", "hardware", "independence", "multimodal", "ar"}

# identifier key within each kind (for dedup/removal)
ID_KEY = {
    "youtube": "channel_id",
    "blogs": "url",
    "sitemaps": "sitemap_url",
    "telegram": "channel",
}


def _empty() -> dict:
    return {"youtube": [], "blogs": [], "sitemaps": [], "telegram": []}


def load() -> dict:
    if not SOURCES_JSON.exists():
        return _empty()
    try:
        data = json.loads(SOURCES_JSON.read_text(encoding="utf-8"))
    except Exception:
        return _empty()
    out = _empty()
    for k in KINDS:
        v = data.get(k)
        if isinstance(v, list):
            out[k] = v
    return out


def save(data: dict) -> None:
    payload = {"_comment": "Single list of Oracle sources. Edit via "
                           "scripts/oracle_sources.py. dimension: direction | tools | "
                           "hardware | independence | multimodal | ar."}
    for k in ("youtube", "blogs", "sitemaps", "telegram"):
        payload[k] = data.get(k, [])
    SOURCES_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


# --- ready-made lists in the format the collection scripts expect -----------

def youtube() -> list[tuple]:
    return [(s["name"], s["channel_id"], s.get("priority", "medium"),
             s.get("dimension", "direction")) for s in load()["youtube"]
            if s.get("channel_id")]


def blogs() -> list[tuple]:
    return [(s["name"], s["url"], s.get("priority", "medium"),
             s.get("dimension", "direction")) for s in load()["blogs"]
            if s.get("url")]


def sitemaps() -> list[tuple]:
    return [(s["name"], s["sitemap_url"], list(s.get("path_patterns", [])),
             s.get("priority", "medium"), s.get("dimension", "direction"))
            for s in load()["sitemaps"] if s.get("sitemap_url")]


def telegram() -> list[tuple]:
    return [(s["channel"], s.get("name", s["channel"]))
            for s in load()["telegram"] if s.get("channel")]


# --- editing ----------------------------------------------------------------

def _norm_priority(p: str | None) -> str:
    p = (p or "medium").lower()
    return p if p in PRIORITIES else "medium"


def _add(kind: str, entry: dict) -> dict:
    data = load()
    idk = ID_KEY[kind]
    ident = entry.get(idk)
    if not ident:
        return {"ok": False, "error": f"no {idk} for {kind}"}
    for s in data[kind]:
        if s.get(idk) == ident:
            return {"ok": False, "error": f"{kind} already contains {idk}={ident}",
                    "existing": s}
    data[kind].append(entry)
    save(data)
    return {"ok": True, "action": "add", "kind": kind, "entry": entry,
            "total": len(data[kind])}


def add_youtube(channel_id, name, priority=None, dimension="direction") -> dict:
    return _add("youtube", {"name": name or channel_id, "channel_id": channel_id,
                            "priority": _norm_priority(priority),
                            "dimension": dimension or "direction"})


def add_blog(url, name, priority=None, dimension="direction") -> dict:
    return _add("blogs", {"name": name or url, "url": url,
                          "priority": _norm_priority(priority),
                          "dimension": dimension or "direction"})


def add_sitemap(sitemap_url, name, paths, priority=None, dimension="direction") -> dict:
    patterns = [p.strip() for p in (paths or []) if p.strip()]
    return _add("sitemaps", {"name": name or sitemap_url, "sitemap_url": sitemap_url,
                             "path_patterns": patterns or ["/"],
                             "priority": _norm_priority(priority),
                             "dimension": dimension or "direction"})


def add_telegram(channel, name) -> dict:
    channel = channel.lstrip("@").strip()
    return _add("telegram", {"channel": channel, "name": name or channel})


def remove(kind: str, ident: str) -> dict:
    if kind not in KINDS:
        return {"ok": False, "error": f"kind {kind} is unknown; allowed: {sorted(KINDS)}"}
    data = load()
    idk = ID_KEY[kind]
    ident = ident.lstrip("@").strip() if kind == "telegram" else ident
    before = len(data[kind])
    removed = [s for s in data[kind] if s.get(idk) == ident]
    data[kind] = [s for s in data[kind] if s.get(idk) != ident]
    if len(data[kind]) == before:
        return {"ok": False, "error": f"{kind} has no {idk}={ident}"}
    save(data)
    return {"ok": True, "action": "remove", "kind": kind, "removed": removed,
            "total": len(data[kind])}


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description="Oracle sources editor")
    ap.add_argument("--list", nargs="?", const="all", metavar="KIND")
    ap.add_argument("--add-youtube", metavar="CHANNEL_ID")
    ap.add_argument("--add-blog", metavar="RSS_URL")
    ap.add_argument("--add-sitemap", metavar="SITEMAP_URL")
    ap.add_argument("--add-telegram", metavar="CHANNEL")
    ap.add_argument("--remove", nargs=2, metavar=("KIND", "IDENT"))
    ap.add_argument("--name")
    ap.add_argument("--priority")
    ap.add_argument("--dimension", default="direction")
    ap.add_argument("--paths", help="comma-separated, for sitemap")
    args = ap.parse_args()

    if args.list:
        data = load()
        _print(data if args.list == "all" else {args.list: data.get(args.list, [])})
        return
    if args.add_youtube:
        _print(add_youtube(args.add_youtube, args.name, args.priority, args.dimension)); return
    if args.add_blog:
        _print(add_blog(args.add_blog, args.name, args.priority, args.dimension)); return
    if args.add_sitemap:
        paths = (args.paths or "").split(",")
        _print(add_sitemap(args.add_sitemap, args.name, paths, args.priority, args.dimension)); return
    if args.add_telegram:
        _print(add_telegram(args.add_telegram, args.name)); return
    if args.remove:
        _print(remove(args.remove[0], args.remove[1])); return
    ap.print_help()


if __name__ == "__main__":
    main()
