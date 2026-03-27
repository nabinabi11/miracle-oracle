#!/usr/bin/env python3
"""
Oracle v2 — SQLite + FTS5 backend for findings.

A parallel layer alongside the flat strategy/daily-raw/*.md files (dual-write during the transition period).
Principles:
- UPSERT by url — idempotent, the same finding is never duplicated
- FTS5 over title/summary/what_it_means/key_facts/quotes
- No LLM interpretations in the schema — only what analyze_item returned
- Lightweight sqlite3 stdlib, no external dependencies
"""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# Data root — configurable, defaults to ~/.oracle (was a hardcoded personal path)
ORACLE_HOME = Path(os.environ.get("ORACLE_HOME", str(Path.home() / ".oracle")))
PERSONAL_DIR = ORACLE_HOME  # back-compat alias for internal references
DB_PATH = ORACLE_HOME / "strategy" / "db" / "oracle.db"

DIMENSIONS = ("direction", "tools", "independence", "hardware", "multimodal", "ar", "unknown")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name TEXT NOT NULL,
    source_type TEXT NOT NULL,
    video_id TEXT,
    title TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    published_at TEXT,
    summary_ru TEXT,
    what_it_means TEXT,
    priority TEXT,
    category TEXT,
    dimension TEXT DEFAULT 'unknown',
    key_facts TEXT,
    quotes TEXT,
    transcript_path TEXT,
    raw_analysis TEXT,
    captured_via TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_findings_source ON findings(source_name);
CREATE INDEX IF NOT EXISTS idx_findings_priority ON findings(priority);
CREATE INDEX IF NOT EXISTS idx_findings_category ON findings(category);
CREATE INDEX IF NOT EXISTS idx_findings_published ON findings(published_at);
CREATE INDEX IF NOT EXISTS idx_findings_captured_via ON findings(captured_via);

CREATE VIRTUAL TABLE IF NOT EXISTS findings_fts USING fts5(
    title, summary_ru, what_it_means, key_facts, quotes,
    content='findings', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS findings_ai AFTER INSERT ON findings BEGIN
    INSERT INTO findings_fts(rowid, title, summary_ru, what_it_means, key_facts, quotes)
    VALUES (new.id, new.title, new.summary_ru, new.what_it_means, new.key_facts, new.quotes);
END;

CREATE TRIGGER IF NOT EXISTS findings_ad AFTER DELETE ON findings BEGIN
    INSERT INTO findings_fts(findings_fts, rowid, title, summary_ru, what_it_means, key_facts, quotes)
    VALUES('delete', old.id, old.title, old.summary_ru, old.what_it_means, old.key_facts, old.quotes);
END;

CREATE TRIGGER IF NOT EXISTS findings_au AFTER UPDATE ON findings BEGIN
    INSERT INTO findings_fts(findings_fts, rowid, title, summary_ru, what_it_means, key_facts, quotes)
    VALUES('delete', old.id, old.title, old.summary_ru, old.what_it_means, old.key_facts, old.quotes);
    INSERT INTO findings_fts(rowid, title, summary_ru, what_it_means, key_facts, quotes)
    VALUES (new.id, new.title, new.summary_ru, new.what_it_means, new.key_facts, new.quotes);
END;
"""


def get_conn(path=DB_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate(conn):
    """Idempotent migrations for existing DB."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(findings)").fetchall()}
    if "dimension" not in cols:
        conn.execute("ALTER TABLE findings ADD COLUMN dimension TEXT DEFAULT 'unknown'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_findings_dimension ON findings(dimension)")


def init_db(path=DB_PATH):
    conn = get_conn(path)
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    _migrate(conn)
    conn.commit()
    conn.close()


def insert_finding(
    item: dict,
    source_name: str,
    source_type: str,
    analysis: dict,
    transcript_path=None,
    captured_via: str = "scout",
    dimension: str = "unknown",
    db_path=DB_PATH,
) -> int | None:
    """UPSERT finding by url. Returns finding id or None on failure."""
    init_db(db_path)
    if dimension not in DIMENSIONS:
        dimension = "unknown"
    conn = get_conn(db_path)
    try:
        key_facts = json.dumps(analysis.get("key_facts") or [], ensure_ascii=False)
        quotes = json.dumps(analysis.get("quotes") or [], ensure_ascii=False)
        raw = json.dumps(analysis, ensure_ascii=False)
        now = datetime.now(timezone.utc).isoformat()

        conn.execute(
            """
            INSERT INTO findings (
                source_name, source_type, video_id, title, url, published_at,
                summary_ru, what_it_means, priority, category, dimension,
                key_facts, quotes, transcript_path, raw_analysis,
                captured_via, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                summary_ru = excluded.summary_ru,
                what_it_means = excluded.what_it_means,
                priority = excluded.priority,
                category = excluded.category,
                dimension = CASE
                    WHEN findings.dimension IS NULL OR findings.dimension = 'unknown'
                    THEN excluded.dimension
                    ELSE findings.dimension
                END,
                key_facts = excluded.key_facts,
                quotes = excluded.quotes,
                transcript_path = COALESCE(excluded.transcript_path, findings.transcript_path),
                raw_analysis = excluded.raw_analysis,
                captured_via = excluded.captured_via,
                updated_at = excluded.created_at
            """,
            (
                source_name,
                source_type,
                item.get("video_id"),
                item["title"],
                item["url"],
                item.get("published"),
                analysis.get("summary_ru"),
                analysis.get("what_it_means"),
                analysis.get("priority"),
                analysis.get("category"),
                dimension,
                key_facts,
                quotes,
                str(transcript_path) if transcript_path else None,
                raw,
                captured_via,
                now,
                now,
            ),
        )
        conn.commit()

        cur = conn.execute("SELECT id FROM findings WHERE url = ?", (item["url"],))
        row = cur.fetchone()
        finding_id = row[0] if row else None
    finally:
        conn.close()

    # Best-effort: index into the semantic layer (oracle_vector). Subprocess in .vmemory_venv,
    # with a hard timeout. Failures do not break the main flow.
    if finding_id:
        try:
            _index_in_vector(finding_id)
        except Exception:
            pass
    return finding_id


def _index_in_vector(finding_id: int) -> None:
    """Runs oracle_vector.py index <id> in .vmemory_venv. Best-effort."""
    import subprocess
    vmem = PERSONAL_DIR / "scripts" / ".vmemory_venv" / "bin" / "python"
    script = PERSONAL_DIR / "scripts" / "oracle_vector.py"
    if not vmem.exists() or not script.exists():
        return
    subprocess.run(
        [str(vmem), str(script), "index", str(finding_id)],
        capture_output=True, timeout=30, check=False,
    )


def query(
    text: str | None = None,
    category: str | None = None,
    source: str | None = None,
    priority: str | None = None,
    dimension: str | None = None,
    since: str | None = None,
    limit: int = 20,
    db_path=DB_PATH,
) -> list[dict]:
    """FTS5 search with optional filters. Returns list of dicts."""
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        if text:
            sql = (
                "SELECT f.* FROM findings f "
                "JOIN findings_fts fts ON fts.rowid = f.id "
                "WHERE findings_fts MATCH ?"
            )
            params: list = [text]
        else:
            sql = "SELECT * FROM findings WHERE 1=1"
            params = []

        if category:
            sql += " AND category = ?"
            params.append(category)
        if source:
            sql += " AND source_name = ?"
            params.append(source)
        if priority:
            sql += " AND priority = ?"
            params.append(priority)
        if dimension:
            sql += " AND dimension = ?"
            params.append(dimension)
        if since:
            sql += " AND published_at >= ?"
            params.append(since)

        sql += " ORDER BY published_at DESC LIMIT ?"
        params.append(limit)

        cur = conn.execute(sql, params)
        results = []
        for row in cur.fetchall():
            d = dict(row)
            for jf in ("key_facts", "quotes"):
                if d.get(jf):
                    try:
                        d[jf] = json.loads(d[jf])
                    except Exception:
                        pass
            results.append(d)
        return results
    finally:
        conn.close()


def stats(db_path=DB_PATH) -> dict:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        result = {}
        result["total"] = conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]
        result["by_category"] = dict(
            conn.execute(
                "SELECT category, COUNT(*) FROM findings GROUP BY category ORDER BY COUNT(*) DESC"
            ).fetchall()
        )
        result["by_source"] = dict(
            conn.execute(
                "SELECT source_name, COUNT(*) FROM findings GROUP BY source_name ORDER BY COUNT(*) DESC"
            ).fetchall()
        )
        result["by_priority"] = dict(
            conn.execute(
                "SELECT priority, COUNT(*) FROM findings GROUP BY priority"
            ).fetchall()
        )
        result["by_captured_via"] = dict(
            conn.execute(
                "SELECT captured_via, COUNT(*) FROM findings GROUP BY captured_via"
            ).fetchall()
        )
        result["by_dimension"] = dict(
            conn.execute(
                "SELECT dimension, COUNT(*) FROM findings GROUP BY dimension ORDER BY COUNT(*) DESC"
            ).fetchall()
        )
        return result
    finally:
        conn.close()


if __name__ == "__main__":
    init_db()
    print(f"DB initialized at {DB_PATH}")
    s = stats()
    print(f"Total findings: {s['total']}")
