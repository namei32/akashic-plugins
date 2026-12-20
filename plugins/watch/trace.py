"""值班的旁路时间戳。不复制事件正文、对话、嘱托、模型错误正文或投递状态。"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from core.common.file_io import run_file_io

from .events import Event
from .watcher import Outcome

logger = logging.getLogger(__name__)


def digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def identity() -> str:
    return uuid4().hex


class Trace:
    """按产生事实的本地日期分片；每批分拣只有一个编号，重试另起一批。"""

    def __init__(self, data: Path, zone: ZoneInfo, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.active: dict[str, str] = {}
        self.root = data / 'trace'
        self.zone = zone
        self._lock = Lock()
        self.write_errors = 0
        self._cleaned: date | None = None

    def _write(self, at: datetime, stage: str, fields: Mapping[str, object]) -> None:
        try:
            line = json.dumps({'schema': 1, 'at': at.isoformat(), 'stage': stage, **fields}, ensure_ascii=False)
            with self._lock:
                self.root.mkdir(parents=True, exist_ok=True)
                # 崩溃可能留下半行；保留原字节，让下一条独立可读。
                with (self.root / f"{at:%Y-%m-%d}.jsonl").open("a+b") as out:
                    if out.tell():
                        _ = out.seek(-1, 2)
                        if out.read(1) != b"\n":
                            _ = out.write(b"\n")
                    _ = out.write((line + "\n").encode("utf-8"))
                if self._cleaned != at.date():
                    floor = (at.date() - timedelta(days=14)).isoformat()
                    for path in self.root.glob('????-??-??.jsonl'):
                        if path.stem < floor:
                            path.unlink(missing_ok=True)
                    self._cleaned = at.date()
        except (OSError, TypeError, ValueError) as error:
            self.write_errors += 1
            if self.write_errors == 1:
                logger.warning("值班追踪未写全，不影响业务：%s", type(error).__name__)

    def received(self, events: Sequence[Event]) -> None:
        # 计时起点是事件日志追加完成；不能用外部可回填的 at 或循环启动时间代替。
        if self.enabled:
            self._write(datetime.now(self.zone), "received", {"events": [e.id for e in events]})

    async def mark(self, stage: str, **fields: object) -> None:
        if not self.enabled:
            return
        at = datetime.now(self.zone)
        await run_file_io(lambda: self._write(at, stage, fields))

    async def decision(self, batch: str, outcome: Outcome) -> None:
        await self.mark('judged' if outcome.model is not None else 'failed', batch=batch,
                        model=outcome.model, failures=len(outcome.failures), lookups=dict(outcome.lookups),
                        routes={v.event.id: v.to for v in outcome.verdicts},
                        reasons={v.event.id: digest(v.why) for v in outcome.verdicts},
                        usage=[s.to_dict() for s in outcome.usage.values()])

    def read(self, day: date) -> tuple[list[dict[str, object]], int]:
        rows: list[dict[str, object]] = []
        gaps = 0
        try:
            with self._lock:
                raw = (self.root / f'{day.isoformat()}.jsonl').read_bytes()
        except FileNotFoundError:
            return [], 0
        except OSError:
            return [], 1
        for line in raw.splitlines():
            try:
                row = json.loads(line)
                if (not isinstance(row, dict) or row.get('schema') != 1 or not isinstance(row.get('stage'), str)
                        or datetime.fromisoformat(row['at']).tzinfo is None):
                    raise ValueError('追踪记录无效')
                rows.append(row)
            except (KeyError, TypeError, ValueError, RecursionError):
                gaps += 1
        return rows, gaps
