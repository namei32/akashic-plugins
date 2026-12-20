"""按事件落盘日查看分拣延时。只读投影；不按日志分钟、相似标题或来源猜因果。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path
from typing import cast

from .events import Event, clip, read_day
from .observations import day_view
from .trace import Trace

type Row = dict[str, object]


def _elapsed(start: object, end: object) -> float | None:
    if not start or not end:
        return None
    delta = datetime.fromisoformat(str(end)).timestamp() - datetime.fromisoformat(str(start)).timestamp()
    return round(delta, 3) if delta >= 0 else None


def _events(row: Row) -> list[str]:
    ids = row.get("events")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise ValueError("事件编号缺失")
    return cast(list[str], ids)


@dataclass
class Index:
    gaps: int = 0
    received: dict[str, str] = field(default_factory=dict)
    batches: dict[str, list[str]] = field(default_factory=dict)
    attempts: dict[tuple[str, str], Row] = field(default_factory=dict)
    history: dict[str, list[Row]] = field(default_factory=dict)
    runs: dict[str, Row] = field(default_factory=dict)
    models: list[Row] = field(default_factory=list)
    decisions: dict[str, Row] = field(default_factory=dict)
    inputs: list[Row] = field(default_factory=list)

    @classmethod
    def read(cls, trace: Trace, now: datetime) -> Index:
        index = cls()
        for offset in range(14, -1, -1):
            rows, gaps = trace.read(now.date() - timedelta(days=offset))
            index.gaps += gaps
            for row in rows:
                try:
                    index.add(row)
                except (KeyError, ValueError, TypeError):
                    index.gaps += 1
        return index

    def add(self, row: Row) -> None:
        stage, at = row["stage"], str(row["at"])
        if stage == "received":
            for eid in _events(row):
                self.received.setdefault(eid, at)
        elif stage == "judging":
            batch = str(row["batch"])
            self.batches[batch] = _events(row)
            # 每批只取一次。只用这轮实际可用的链，不用当前配置倒填历史。
            if batch in self.decisions:
                self.decisions[batch]["ambiguous"] = True
            else:
                chain = row.get("chain")
                self.decisions[batch] = {"batch": batch, "began": at, "events": self.batches[batch],
                                         "chain": chain if isinstance(chain, list) and all(
                                             key is None or isinstance(key, str) for key in chain) else None}
            if type(row.get("full_chars")) is int and type(row.get("input_chars")) is int:
                self.inputs.append(row)
            for eid in self.batches[batch]:
                attempt: Row = {"batch": batch, "began": at, "scope": row.get("scope"),
                                "tick": row.get("tick"), "refs": row.get("refs"), "capture": row.get("capture")}
                self.attempts[batch, eid] = attempt
                self.history.setdefault(eid, []).append(attempt)
        elif stage in ("judged", "failed", "committed"):
            batch = str(row["batch"])
            routes = row.get("routes", {})
            reasons = row.get("reasons", {})
            if not isinstance(routes, dict) or not isinstance(reasons, dict):
                raise ValueError("去向无效")
            decision = self.decisions[batch]
            if stage == "committed":
                decision["committed"] = at
            elif "ended" in decision:
                decision["ambiguous"] = True
            else:
                decision.update(ended=at, stage=stage, model=row.get("model"), failures=row.get("failures"))
            for eid in self.batches[batch]:
                attempt = self.attempts[batch, eid]
                if stage == "committed":
                    attempt["committed"] = at
                else:
                    attempt.update(ended=at, route=routes.get(eid), failed=stage == "failed", lookups=row.get("lookups"),
                                   failures=row.get("failures"), model=row.get("model"), reason=reasons.get(eid))
        elif stage in ("queued", "dispatch", "deferred"):
            origins = row["origins"]
            if not isinstance(origins, dict):
                raise ValueError("缺少来源")
            if stage != "deferred":
                session = str(row["session"])
                run = self.runs.setdefault(session, {"session": session, "kind": row["kind"]})
                run[str(stage)] = row.get("queued", at) if stage == "queued" else at
                if row.get("urgent"):
                    run["urgent"] = True
            for eid, batch in origins.items():
                attempt = self.attempts[str(batch), str(eid)]
                if stage == "deferred":
                    attempt["deferred"] = row["reason"]
                else:
                    attempt["run"] = self.runs[str(row["session"])]
        elif stage in ("started", "accepted"):
            self.runs[str(row["session"])][str(stage)] = at
        elif stage in ("skipped", "uncertain"):
            session = str(row["session"])
            if session not in self.runs and row.get("kind") and row.get("queued"):
                # 游标与交接单已提交，但当时可能还没来得及写 queued 就掉电。
                self.runs[session] = {"session": session, "kind": row["kind"], "queued": row["queued"]}
                self.gaps += 1
            run = self.runs[session]
            run.update(issue=row["reason"], status=stage, checked=at)
        elif stage == "observed":
            self.runs[str(row["session"])].update(observed=at, status=row["status"], issue=None)
        elif stage in ("cooldown", "recovered"):
            self.models.append(row)

    def item(self, event: Event, cursor: int) -> Row:
        received = self.received.get(event.id)
        attempts = self.history.get(event.id, [])
        first = next((a for a in attempts if a.get("committed") and a.get("route")), {})
        return {"id": event.id, "source": event.source, "title": clip(event.title or event.text, 80),
                "source_at": event.at, "received": received, "attempts": attempts,
                "pending": event.number > cursor, "seconds": _elapsed(received, first.get("ended"))}


def _metric(items: Sequence[Row]) -> Row:
    samples = sorted(float(x) for item in items if isinstance(x := item["seconds"], (int, float)))
    return {"total": len(items), "samples": len(samples), "p95": samples[ceil(0.95 * len(samples)) - 1] if samples else None}


def snapshot(root: Path, trace: Trace, day: date, now: datetime, cursor: int, fast: Sequence[str],
             active: Mapping[str, str]) -> Row:
    index = Index.read(trace, now)
    pending: list[Event] = []
    selected: list[Event] = []
    for offset in range(14, -1, -1):
        current = now.date() - timedelta(days=offset)
        events = read_day(root, current)
        if current == day:
            selected = events
        pending.extend(e for e in events if e.number > cursor)
    items = [index.item(event, cursor) for event in selected]
    first = min(pending, key=lambda e: e.number, default=None)
    since = index.received.get(first.id) if first else None
    for session in active:
        if (run := index.runs.get(session)) and not run.get("status"):
            run["status"] = "running"
    runs = [r for r in index.runs.values() if str(r.get("dispatch", r.get("checked", r.get("queued"))))[:10] == day.isoformat()]
    measured = [r for r in index.inputs if str(r["at"])[:10] == day.isoformat() and r.get("compact")]
    comparison = {"batches": len(measured), "full": sum(int(str(r["full_chars"])) for r in measured),
                  "actual": sum(int(str(r["input_chars"])) for r in measured)}
    return {"observation": day_view(selected), "comparison": comparison,
            "enabled": trace.enabled, "gaps": index.gaps, "write_errors": trace.write_errors,
            "backlog": len(pending), "oldest": first.id if first else None, "waiting": _elapsed(since, now.isoformat()),
            "active": dict(active), "runs": runs, "all": _metric(items),
            "model_events": [r for r in index.models if str(r["at"])[:10] == day.isoformat()],
            "model_batches": [r for r in index.decisions.values() if str(r.get("ended", r["began"]))[:10] == day.isoformat()],
            "fast": _metric([item for item in items if item["source"] in fast]), "items": items}
