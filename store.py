"""Immutable query receipts; originals remain with Ledger."""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from . import index


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self, *, write: bool = False, sync: str = "FULL") -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=30.0)
        try:
            if write:
                db.execute(f"PRAGMA synchronous={sync}")
            yield db
        finally:
            db.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=30.0) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript(
                "CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,session_id TEXT NOT NULL,graph TEXT NOT NULL,value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS index_sessions (session_id TEXT PRIMARY KEY,synced_seq INTEGER NOT NULL);"
                "CREATE TABLE IF NOT EXISTS index_docs (rowid INTEGER PRIMARY KEY,session_id TEXT NOT NULL,message_id TEXT NOT NULL,seq INTEGER NOT NULL,role TEXT NOT NULL,timestamp TEXT NOT NULL,text TEXT NOT NULL,UNIQUE(session_id,seq));"
                "CREATE INDEX IF NOT EXISTS idx_docs_message_id ON index_docs(message_id);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS index_fts USING fts5(text,content='index_docs',content_rowid='rowid',tokenize='trigram');"
            )

    def index_state(self) -> tuple[str | None, str | None, dict[str, int]]:
        with self.connection() as db:
            meta = dict(db.execute("SELECT key,value FROM index_meta").fetchall())
            synced = {str(s): int(seq) for s, seq in db.execute("SELECT session_id,synced_seq FROM index_sessions")}
        return meta.get("prefix_revision"), meta.get("sources"), synced

    def reset_index(self, prefix_revision: str, sources_key: str) -> None:
        with self.connection(write=True, sync="NORMAL") as db:
            db.execute("BEGIN IMMEDIATE")
            for stmt in ("INSERT INTO index_fts(index_fts) VALUES('delete-all')", "DELETE FROM index_docs", "DELETE FROM index_sessions"):
                db.execute(stmt)
            db.executemany("INSERT OR REPLACE INTO index_meta VALUES (?,?)", (("prefix_revision", prefix_revision), ("sources", sources_key)))
            db.commit()

    def upsert_index(self, updates: Sequence[tuple[str, int, Sequence[index.Row]]]) -> None:
        with self.connection(write=True, sync="NORMAL") as db:
            db.execute("BEGIN IMMEDIATE")
            for session_id, synced_seq, rows in updates:
                for r in rows:
                    cur = db.execute("INSERT OR IGNORE INTO index_docs(session_id,message_id,seq,role,timestamp,text) VALUES (?,?,?,?,?,?)",
                                     (r.session_id, r.message_id, r.seq, r.role, r.timestamp, r.text))
                    if cur.rowcount == 1:
                        db.execute("INSERT INTO index_fts(rowid,text) VALUES (?,?)", (cur.lastrowid, r.text))
                db.execute("INSERT INTO index_sessions VALUES (?,?) ON CONFLICT(session_id) DO UPDATE SET synced_seq=MAX(synced_seq,excluded.synced_seq)",
                           (session_id, synced_seq))
            db.commit()

    def lookup_message_ids(self, message_ids: Sequence[str], allowed: Mapping[str, int]) -> list[tuple[str, str]]:
        marks = ",".join("?" for _ in message_ids)
        with self.connection() as db:
            rows = db.execute(f"SELECT session_id,message_id,seq FROM index_docs WHERE message_id IN ({marks})", tuple(message_ids)).fetchall()
        return [(str(s), str(m)) for s, m, seq in rows if (cap := allowed.get(str(s))) is not None and int(seq) <= cap]

    def search_index(self, allowed: Mapping[str, int], request: index.Search, *,
                     max_chars: int, timezone: str = "Asia/Shanghai") -> dict[str, object]:
        after, before = index.parse_bounds(request, timezone)
        words = index.extract_terms(request.query)
        if not words:
            return {"items": [], "total": 0, "reason": "查询没有可搜索的词"}
        long_terms, short_terms = [w for w in words if len(w) >= 3], [w for w in words if len(w) < 3]
        cols = "d.rowid,d.session_id,d.message_id,d.seq,d.role,d.timestamp,d.text"
        role_sql, role_args = (" AND d.role=?", (request.role,)) if request.role else ("", ())
        queries: list[tuple[str, tuple[object, ...]]] = []
        if long_terms:
            expr = " OR ".join('"' + w.replace('"', '""') + '"' for w in long_terms)
            queries.append((f"SELECT {cols},bm25(index_fts) FROM index_fts JOIN index_docs d ON d.rowid=index_fts.rowid WHERE index_fts MATCH ?{role_sql}", (expr, *role_args)))
        if short_terms:
            cond = " OR ".join(("instr(lower(d.text),?)>0" if w.isascii() else "instr(d.text,?)>0") for w in short_terms)
            queries.append((f"SELECT {cols},0.0 FROM index_docs d WHERE ({cond}){role_sql}", (*short_terms, *role_args)))
        candidates: list[tuple[index.Row, int, float]] = []
        seen: set[int] = set()
        with self.connection() as db:
            for sql, params in queries:
                for rid, sid, mid, seq, role, ts, text, score in db.execute(sql, params):
                    if rid in seen or (cap := allowed.get(sid)) is None or seq > cap:
                        continue
                    if (after is not None and datetime.fromisoformat(ts) < after) or (before is not None and datetime.fromisoformat(ts) >= before):
                        continue
                    if (matches := sum(w in text.lower() for w in words)):
                        seen.add(rid)
                        candidates.append((index.Row(sid, mid, seq, role, ts, text), matches, float(score)))
        return index.format_search(candidates, request, max_chars=max_chars)

    def get(self, key: str) -> dict[str, object] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT fingerprint,session_id,graph,value FROM receipts WHERE key=?", (key,)
            ).fetchone()
        return None if row is None else {
            "fingerprint": row[0], "session_id": row[1], "graph": row[2], "value": json.loads(row[3])
        }

    def save(self, key: str, signature: str, session_id: str, graph: str,
             value: Mapping[str, object]) -> dict[str, object]:
        with self.connection(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
            if row is not None:
                if row[0] != signature:
                    raise ValueError("History query identity reused with different arguments")
                return json.loads(row[1])
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?)",
                (key, signature, session_id, graph, json.dumps(value, ensure_ascii=False)),
            )
            db.commit()
        return dict(value)
