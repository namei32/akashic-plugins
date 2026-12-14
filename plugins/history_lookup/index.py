"""Read-only conversation search over a fixed, scope-checked message snapshot."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import json
import re
import sqlite3
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field


@dataclass(frozen=True)
class Row:
    session_id: str
    message_id: str
    seq: int
    role: str
    timestamp: str
    text: str

    @property
    def ref(self) -> str:
        return json.dumps([self.session_id, self.message_id], ensure_ascii=False, separators=(",", ":"))


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)
    role: Literal["user", "assistant", ""] = ""
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0)
    after: str = ""
    before: str = ""


class Fetch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: tuple[str, ...] = Field(min_length=1, max_length=30)
    context: int = Field(default=0, ge=0, le=10)
    start: int = Field(default=0, ge=0)
    end: int | None = Field(default=None, ge=1)


def extract_terms(query: str) -> tuple[str, ...]:
    words = re.findall(r"[a-zA-Z0-9_.-]{2,}", query.lower())
    for text in re.findall(r"[\u3400-\u9fff\u3040-\u30ff]+", query):
        words.extend([text] if len(text) <= 4 else [text[i:i + 2] for i in range(len(text) - 1)])
    return tuple(dict.fromkeys(words))[:20]


def row_value(row: Row, *, preview: bool = False) -> dict[str, object]:
    return {
        "source_ref": row.ref, "session_id": row.session_id, "message_id": row.message_id,
        "role": row.role, "timestamp": row.timestamp, "text": row.text[:600] if preview else row.text,
        "truncated": preview and len(row.text) > 600,
    }


def parse_ref(ref: str) -> tuple[str, str] | None:
    if not ref.startswith("["):
        return None
    try:
        v = json.loads(ref)
    except ValueError:
        return None
    return (v[0], v[1]) if (isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) for x in v)
                            and json.dumps(v, ensure_ascii=False, separators=(",", ":")) == ref) else None


def parse_bounds(request: Search, timezone: str = "Asia/Shanghai") -> tuple[datetime | None, datetime | None]:
    def parsed(value: str) -> datetime | None:
        if not value:
            return None
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.replace(tzinfo=ZoneInfo(timezone)) if result.tzinfo is None else result

    after, before = parsed(request.after), parsed(request.before)
    if after is not None and before is not None and after >= before:
        raise ValueError("时间范围起点须早于终点")
    return after, before


def search(rows: Sequence[Row], request: Search, *, max_chars: int,
           timezone: str = "Asia/Shanghai") -> dict[str, object]:
    after, before = parse_bounds(request, timezone)
    words = extract_terms(request.query)
    if not words:
        return {"items": [], "total": 0, "reason": "查询没有可搜索的词"}
    # The FTS index is derived, in-memory, and never opens Ledger's database.
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE documents USING fts5(text, tokenize='trigram')")
        db.executemany(
            "INSERT INTO documents(rowid,text) VALUES (?,?)",
            ((i + 1, row.text) for i, row in enumerate(rows)),
        )
        ranked: dict[int, float] = {}
        long_terms = [word for word in words if len(word) >= 3]
        if long_terms:
            expression = " OR ".join('"' + word.replace('"', '""') + '"' for word in long_terms)
            ranked = {
                int(r[0]) - 1: float(r[1])
                for r in db.execute(
                    "SELECT rowid,bm25(documents) FROM documents WHERE documents MATCH ?",
                    (expression,),
                )
            }
    candidates = []
    for i, row in enumerate(rows):
        if request.role and row.role != request.role:
            continue
        if after is not None and datetime.fromisoformat(row.timestamp) < after:
            continue
        if before is not None and datetime.fromisoformat(row.timestamp) >= before:
            continue
        matches = sum(word in row.text.lower() for word in words)
        if matches:
            candidates.append((row, matches, ranked.get(i, 0.0)))
    return format_search(candidates, request, max_chars=max_chars)


def format_search(candidates: list[tuple[Row, int, float]], request: Search, *, max_chars: int) -> dict[str, object]:
    candidates.sort(key=lambda value: (-value[1], value[2], -value[0].seq, value[0].ref))
    output: list[dict[str, object]] = []
    used = 0
    for row, _, _ in candidates[request.offset:request.offset + request.limit]:
        value = row_value(row, preview=True)
        size = len(json.dumps(value, ensure_ascii=False))
        if used + size > max_chars:
            break
        output.append(value)
        used += size
    return {
        "items": output, "total": len(candidates), "offset": request.offset,
        "next_offset": request.offset + len(output) if request.offset + len(output) < len(candidates) else None,
    }


def fetch(rows: Sequence[Row], request: Fetch, *, max_chars: int) -> dict[str, object]:
    if (request.start or request.end is not None) and (len(request.ids) != 1 or request.context):
        raise ValueError("字符范围只支持单条消息且 context=0")
    if request.end is not None and request.end <= request.start:
        raise ValueError("字符范围终点须大于起点")
    exact = {row.ref: idx for idx, row in enumerate(rows)}
    by_id: dict[str, list[int]] = {}
    for i, row in enumerate(rows):
        by_id.setdefault(row.message_id, []).append(i)
    selected: set[int] = set()
    missing: list[str] = []
    for ref in request.ids:
        indices = [exact[ref]] if ref in exact else by_id.get(ref, [])
        if len(indices) > 1:
            raise ValueError("消息 ID 在多个会话中重复，请使用 search_messages 返回的完整 source_ref")
        if not indices:
            missing.append(ref)
            continue
        i = indices[0]
        same_session = [j for j, row in enumerate(rows) if row.session_id == rows[i].session_id]
        position = same_session.index(i)
        selected.update(same_session[max(0, position - request.context):position + request.context + 1])
    output = []
    used = 0
    omitted = 0
    for i in sorted(selected):
        value = row_value(rows[i])
        full = rows[i].text
        if len(selected) == 1 and not request.context:
            end = min(
                len(full),
                request.end if request.end is not None else len(full),
                request.start + max(1, max_chars - 1000),
            )
            value.update(
                text=full[request.start:end], start=request.start, end=end,
                total_characters=len(full), truncated=request.start > 0 or end < len(full),
                next_start=end if end < len(full) else None,
            )
        size = len(json.dumps(value, ensure_ascii=False))
        if used + size > max_chars:
            omitted += 1
            continue
        output.append(value)
        used += size
    return {"items": output, "missing": missing, "omitted_for_budget": omitted}
