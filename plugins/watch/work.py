"""Watch 自己的交接单。只保存唤醒依据，不保存主对话、模型提示或投递状态。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from .events import Event, EventLog
from .trace import identity
from .watcher import Verdict

Kind = Literal["wake", "inbox", "review", "dream", "deliberation"]


@dataclass(slots=True)
class Job:
    session: str
    kind: Kind
    queued: str
    target: str
    label: str
    origins: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    timers: dict[str, str] = field(default_factory=dict)
    overflow: int = 0
    urgent: bool = False
    inline: bool = False  # 串行模式复盘也先持久交接，不能顺带消费停用队列的其他任务。
    # submitting 以后只读原输入的结果。进程被杀时无法凭本地超时排除对外效果。
    submitting: str | None = None
    issue: str = ""
    concern: str = ""
    version: int = -1

    @property
    def isolated(self) -> bool:
        return self.urgent or self.kind == "deliberation"

    @classmethod
    def create(cls, now: datetime, target: str, kind: Kind, label: str) -> Job:
        session = f"programmatic:watch-{now:%Y%m%d-%H%M%S}-{identity()}-{kind}"
        return cls(session, kind, now.isoformat(), target, label)

    def include(self, verdict: Verdict, batch: str) -> None:
        event = verdict.event
        self.origins[event.id] = batch
        self.reasons[event.id] = verdict.why
        if event.id.startswith("t"):
            self.timers[event.id] = event.title

    def events(self, root: Path, log: EventLog, now: datetime) -> list[tuple[Event, str]]:
        # 待看里已被处理掉的事件不重新唤醒。读取原事件；不把摘要当成原始证据。
        inbox = root / "inbox.md"
        lines = inbox.read_text(encoding="utf-8").splitlines() if inbox.exists() else []
        pending = {line.split("] #", 1)[1].split(" ", 1)[0] for line in lines if line.startswith("- [20") and "] #" in line}
        selected = set(self.origins) & pending
        found = log.get_many(selected - self.timers.keys(), now)
        for eid in selected & self.timers.keys():
            found[eid] = Event(eid, "到点查看", self.queued, self.timers[eid], "", "")
        if selected - found.keys():
            raise ValueError("未找到原始事件")
        return [(found[eid], self.reasons[eid]) for eid in self.origins if eid in found]

    def stop_reason(self, now: datetime, target: str) -> str:
        if target != self.target:
            return "主对话已变更，不向新目标转交"
        since = datetime.fromisoformat(self.queued)
        if now < since or now - since >= timedelta(hours=24):
            return "超出交接时限，原记录留待核对"
        if self.kind in ("review", "dream") and now.date() != since.date():
            return "当天已过，不补跑"
        return ""

    def summary(self) -> dict[str, object]:
        return {"session": self.session, "kind": self.kind, "queued": self.queued, "urgent": self.urgent,
                "submitting": self.submitting, "issue": self.issue, "origins": self.origins,
                "concern": self.concern, "overflow": self.overflow}
