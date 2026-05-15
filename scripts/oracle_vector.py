#!/usr/bin/env python3
"""Oracle Vector — semantic layer on top of oracle.db.

Stores bge-m3 embeddings (Cloud.ru API) for each oracle.db record
in the same LanceDB as vmemory, but in a separate "oracle" table.

API:
    index_finding(finding_id)     — indexes a single record by rowid
    reindex_all()                 — backfill all records
    search(query_text, limit=10)  — semantic search → list[(rowid, similarity)]
    delete_by_id(rowid)
    stats()

Run via .vmemory_venv (it has lancedb + openai). CLI:
    .vmemory_venv/bin/python -m oracle_vector reindex
    .vmemory_venv/bin/python -m oracle_vector search "technological independence"
    .vmemory_venv/bin/python -m oracle_vector stats
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path

import lancedb
import pyarrow as pa

PERSONAL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PERSONAL_ROOT / "scripts"))

from vmemory import config as vm_config
from vmemory.embedder import Embedder

DB_PATH = PERSONAL_ROOT / "strategy" / "db" / "oracle.db"
TABLE_NAME = "oracle"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("oracle_vector")


SCHEMA = pa.schema([
    pa.field("id", pa.string()),
    pa.field("vector", pa.list_(pa.float32(), vm_config.EMBEDDING_DIM)),
    pa.field("finding_id", pa.int64()),
    pa.field("title", pa.string()),
    pa.field("text", pa.string()),
    pa.field("source_name", pa.string()),
    pa.field("dimension", pa.string()),
    pa.field("priority", pa.string()),
    pa.field("published_at", pa.string()),
    pa.field("url", pa.string()),
    pa.field("indexed_at", pa.string()),
])


def _conn():
    c = sqlite3.connect(str(DB_PATH))
    c.row_factory = sqlite3.Row
    return c


def _embed_text(rec: dict) -> str:
    """Text for embedding — concatenation of all meaningful record fields."""
    parts = [rec["title"]]
    if rec.get("summary_ru"):
        parts.append(rec["summary_ru"])
    if rec.get("what_it_means"):
        parts.append(rec["what_it_means"])
    if rec.get("key_facts"):
        try:
            facts = json.loads(rec["key_facts"]) if isinstance(rec["key_facts"], str) else rec["key_facts"]
            if isinstance(facts, list):
                parts.extend(str(f) for f in facts)
        except Exception:
            pass
    if rec.get("quotes"):
        try:
            quotes = json.loads(rec["quotes"]) if isinstance(rec["quotes"], str) else rec["quotes"]
            if isinstance(quotes, list):
                parts.extend(str(q) for q in quotes)
        except Exception:
            pass
    return "\n".join(p for p in parts if p)


class OracleVectorStore:
    def __init__(self) -> None:
        vm_config.LANCE_DB_DIR.mkdir(parents=True, exist_ok=True)
        self.db = lancedb.connect(str(vm_config.LANCE_DB_DIR))
        self.table = self._open_or_create()
        self.embedder = Embedder()

    def _open_or_create(self):
        if TABLE_NAME in self.db.table_names():
            return self.db.open_table(TABLE_NAME)
        return self.db.create_table(TABLE_NAME, schema=SCHEMA)

    def delete_by_finding_id(self, finding_id: int) -> None:
        try:
            self.table.delete(f"finding_id = {int(finding_id)}")
        except Exception as e:
            log.warning("delete_by_finding_id %s: %s", finding_id, e)

    def index_finding(self, finding_id: int) -> bool:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT id, source_name, title, summary_ru, what_it_means, "
                "key_facts, quotes, dimension, priority, published_at, url "
                "FROM findings WHERE id = ?",
                (finding_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return False

        rec = dict(row)
        text = _embed_text(rec)
        if not text or len(text) < 20:
            log.warning("skip finding %s — empty text", finding_id)
            return False

        vec = self.embedder.embed([text])[0]
        self.delete_by_finding_id(finding_id)
        self.table.add([{
            "id": str(uuid.uuid4()),
            "vector": vec,
            "finding_id": int(finding_id),
            "title": rec["title"] or "",
            "text": text[:4000],
            "source_name": rec.get("source_name") or "",
            "dimension": rec.get("dimension") or "unknown",
            "priority": rec.get("priority") or "low",
            "published_at": rec.get("published_at") or "",
            "url": rec.get("url") or "",
            "indexed_at": datetime.now().isoformat(timespec="seconds"),
        }])
        return True

    def reindex_all(self, batch_size: int = 32) -> int:
        conn = _conn()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM findings").fetchall()]
        finally:
            conn.close()

        # Drop table and recreate to start clean
        if TABLE_NAME in self.db.table_names():
            self.db.drop_table(TABLE_NAME)
            self.table = self.db.create_table(TABLE_NAME, schema=SCHEMA)

        # Batch embed for speed
        log.info("reindex_all: %d findings", len(ids))
        conn = _conn()
        try:
            recs = []
            for fid in ids:
                row = conn.execute(
                    "SELECT id, source_name, title, summary_ru, what_it_means, "
                    "key_facts, quotes, dimension, priority, published_at, url "
                    "FROM findings WHERE id = ?",
                    (fid,),
                ).fetchone()
                if row:
                    recs.append(dict(row))
        finally:
            conn.close()

        texts = [_embed_text(r) for r in recs]
        non_empty = [(r, t) for r, t in zip(recs, texts) if t and len(t) >= 20]
        log.info("reindex_all: %d non-empty texts to embed", len(non_empty))

        total = 0
        for i in range(0, len(non_empty), batch_size):
            batch = non_empty[i:i + batch_size]
            batch_texts = [t for _, t in batch]
            vectors = self.embedder.embed(batch_texts)
            now = datetime.now().isoformat(timespec="seconds")
            rows = []
            for (rec, text), vec in zip(batch, vectors):
                rows.append({
                    "id": str(uuid.uuid4()),
                    "vector": vec,
                    "finding_id": int(rec["id"]),
                    "title": rec["title"] or "",
                    "text": text[:4000],
                    "source_name": rec.get("source_name") or "",
                    "dimension": rec.get("dimension") or "unknown",
                    "priority": rec.get("priority") or "low",
                    "published_at": rec.get("published_at") or "",
                    "url": rec.get("url") or "",
                    "indexed_at": now,
                })
            self.table.add(rows)
            total += len(rows)
            log.info("reindex_all: batch %d-%d ok (%d vectors)",
                     i + 1, min(i + batch_size, len(non_empty)), total)
        return total

    def search(self, query_text: str, limit: int = 10,
               dimension: str | None = None,
               since: str | None = None) -> list[dict]:
        if not query_text:
            return []
        vec = self.embedder.embed([query_text])[0]
        q = self.table.search(vec).limit(limit)
        filters: list[str] = []
        if dimension:
            filters.append(f"dimension = '{dimension}'")
        if since:
            filters.append(f"published_at >= '{since}'")
        if filters:
            q = q.where(" AND ".join(filters), prefilter=True)
        df = q.to_pandas()
        out = []
        for _, row in df.iterrows():
            out.append({
                "finding_id": int(row["finding_id"]),
                "title": row["title"],
                "source_name": row["source_name"],
                "dimension": row["dimension"],
                "priority": row["priority"],
                "published_at": row["published_at"],
                "url": row["url"],
                "similarity": float(1.0 - row["_distance"]) if "_distance" in row else 0.0,
            })
        return out

    def stats(self) -> dict:
        df = self.table.to_pandas()
        if df.empty:
            return {"total": 0, "by_dimension": {}, "model": vm_config.EMBEDDING_MODEL}
        return {
            "total": len(df),
            "by_dimension": {k: int(v) for k, v in df["dimension"].value_counts().to_dict().items()},
            "model": vm_config.EMBEDDING_MODEL,
            "last_indexed": df["indexed_at"].max(),
        }


def main():
    parser = argparse.ArgumentParser(description="Oracle vector index — semantic search over oracle.db")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("reindex", help="Drop and rebuild index for ALL findings in oracle.db")

    p_search = sub.add_parser("search", help="Semantic search")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--dim", choices=["direction", "tools", "independence", "hardware"])
    p_search.add_argument("--since")
    p_search.add_argument("--json", action="store_true", help="JSON output (for programmatic use)")

    p_idx = sub.add_parser("index", help="Index single finding by id")
    p_idx.add_argument("finding_id", type=int)

    sub.add_parser("stats", help="Show index stats")

    args = parser.parse_args()
    store = OracleVectorStore()

    if args.cmd == "reindex":
        n = store.reindex_all()
        print(f"✅ reindexed {n} findings")
    elif args.cmd == "search":
        results = store.search(args.query, limit=args.limit, dimension=args.dim, since=args.since)
        if args.json:
            print(json.dumps(results, ensure_ascii=False))
        else:
            print(f"📊 {len(results)} hits for {args.query!r} (dim={args.dim or '*'})")
            for r in results:
                print(f"  [{r['similarity']:.3f}] [{r['published_at'][:10]}] [{r['dimension']}] {r['title'][:70]}")
                print(f"     id={r['finding_id']}  {r['source_name']}  {r['url']}")
    elif args.cmd == "index":
        ok = store.index_finding(args.finding_id)
        print("✅ indexed" if ok else "❌ not found / empty")
    elif args.cmd == "stats":
        s = store.stats()
        print(json.dumps(s, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
