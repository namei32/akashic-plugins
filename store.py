"""Immutable query receipts; originals remain with Ledger."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
        try:
            if write:
                db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts ("
                "key TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,session_id TEXT NOT NULL,"
                "graph TEXT NOT NULL,value TEXT NOT NULL)"
            )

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
