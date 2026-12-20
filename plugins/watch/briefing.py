"""这一班的只读材料。按需展开的仍是当班快照，对话正文不复制到持久层。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from . import observations, recent
from .events import Event, line


@dataclass(frozen=True, slots=True)
class Briefing:
    now: datetime
    memory: str
    portrait: str
    orders: str
    cases: str
    turns: list[recent.Turn]
    states: str

    def project(self, events: Sequence[Event], *, compact: bool, legacy: bool = False,
                original_body: bool = False, revision: int = observations.EXCERPT_REVISION) -> Materials:
        cases, portrait = self.cases, self.portrait
        details: dict[str, str] = {}
        if compact:
            # 关联只是取材料，不影响唤醒资格。所有嘱托、长期要求、当前状态和最近对话不裁剪。
            sources = {e.source for e in events}
            def related(text: str) -> str:
                # 小材料直接给全：避免查询工具与多轮重入的开销超过省下的文本。
                if not legacy and len(text) <= 480:
                    return text
                lines = text.splitlines()
                return "\n".join(row for n, row in enumerate(lines) if n >= len(lines) - 2 or any(s in row for s in sources))
            for key, text in (("portrait", portrait), ("cases", cases)):
                if text and related(text) != text:
                    details[key] = text
            cases, portrait = related(cases), related(portrait)
            if self.turns:
                extended = recent.render(self.turns, self.now, 10000)
                if extended != recent.render(self.turns, self.now):
                    details["dialogue"] = extended
        standing = "\n\n".join(part for part in (
            "用户的长期记忆：\n" + self.memory if self.memory else "",
            "你对他近期处境、真实作息节律与在等之事的认识：\n" + portrait if portrait else "",
            "嘱托（主 Agent 写给你的）。\n" + self.orders,
            "主 Agent 对你过去判断的纠正：\n" + cases if cases else "",
            "近况和纠正可能只摘录最近及同来源行。需补充时用 read_context 取本班材料：" + "、".join(details) + "。不得从摘录缺失推断事实不存在。" if details else "",
        ) if part)
        live = "\n\n".join((
            "主 Agent 和用户最近的对话（从旧到新）：\n" + recent.render(self.turns, self.now),
            recent.stats(self.turns, self.now),
            "用户当前状态：\n" + self.states,
            f"现在：{self.now:%Y-%m-%d %H:%M}（周{'一二三四五六日'[self.now.weekday()]}）",
        ))
        body = observations.render(events, legacy=original_body, revision=revision) if compact else "\n".join(line(event) for event in events)
        return Materials(standing, live, body, details, compact, revision if compact else 0)


@dataclass(frozen=True, slots=True)
class Materials:
    standing: str
    live: str
    body: str
    details: dict[str, str]
    compact: bool
    revision: int

    def size(self) -> int:
        return len(self.standing) + len(self.live) + len(self.body)
