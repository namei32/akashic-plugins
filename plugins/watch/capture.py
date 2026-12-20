"""可选的分拣输入封存。Watch 独占；默认关，仅外部事件批次，永不保存对话正文。

每批独立追加一次，不覆盖。目标变化不转交，停用不增加；运行时按封存日保留七个自然日，
到期仅清该目录内本格式文件。原始事件、消息、判决和反馈各归原 owner，缺失时不能精确回放。
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

from .briefing import Briefing
from .events import Event
from .trace import digest

logger = logging.getLogger(__name__)
_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})-[0-9a-f]{32}\.json")


class Captures:
    def __init__(self, data: Path) -> None:
        self.root = data / "replay-inputs"
        self.cleaned: date | None = None
        self.errors = 0

    def prune(self, today: date) -> None:
        if self.cleaned == today:
            return
        try:
            if self.root.is_symlink():
                raise ValueError("封存目录不可为链接")
            floor = (today - timedelta(days=6)).isoformat()
            if self.root.exists():
                for path in self.root.iterdir():
                    match = _FILE.fullmatch(path.name)
                    if match and match[1] < floor and not path.is_symlink() and path.is_file():
                        path.unlink()
            self.cleaned = today
        except (OSError, ValueError) as exc:
            self._error(exc)

    def _error(self, exc: Exception) -> None:
        self.errors += 1
        if self.errors == 1:
            logger.warning("值班材料封存或清理失败，不影响分拣：%s", type(exc).__name__)

    def save(self, batch: str, scene: Briefing, events: Sequence[Event]) -> str:
        if not all(e.id.startswith("e") for e in events):
            return "timed"
        try:
            name = f"{scene.now:%Y-%m-%d}-{batch}.json"
            if not _FILE.fullmatch(name) or self.root.is_symlink():
                raise ValueError("封存路径无效")
            self.root.mkdir(mode=0o700, exist_ok=True)
            if self.root.stat().st_mode & 0o077:
                raise ValueError("目录不是私有的")
            row: dict[str, object] = {"schema": 1, "batch": batch, "tick": scene.now.isoformat(), "ids": [e.id for e in events],
                   "memory": scene.memory, "portrait": scene.portrait, "orders": scene.orders, "cases": scene.cases,
                   "states": scene.states, "messages": [t.message_id for t in scene.turns]}
            if any(not t.message_id for t in scene.turns):
                raise ValueError("对话缺少出处")
            data = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
            if len(data) > 1_000_000:
                return "oversize"
            fd = os.open(self.root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                _ = out.write(data)
                out.flush()
                os.fsync(out.fileno())
            return digest(row)
        except (OSError, TypeError, ValueError) as exc:
            self._error(exc)
            return "failed"
