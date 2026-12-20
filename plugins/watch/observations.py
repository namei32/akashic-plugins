"""只读的状态片段。同一实现投影当批输入与整日视图；不合并接收、判决或提交。"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime

from .events import Event, clip, line

EXCERPT_REVISION = 2
_MEDIA = re.compile(r"^(.{1,60}?) \[([a-zA-Z_]+)\](?: (.*))?$")


@dataclass(frozen=True, slots=True)
class Observation:
    app: str
    members: tuple[Event, ...]

    def render(self) -> str:
        if len(self.members) == 1:
            return line(self.members[0])
        # 对相同正文建立片段内字典。不因相同而推断用户态度或替事件做决定。
        seen: dict[str, str] = {}
        first = self.members[0]
        lines = [f"[{first.source}] {self.app} · {first.at[:10]}（逐个编号决定，= 表示内容同前）"]
        for event in self.members:
            _, state, name = _parts(event)
            text = event.text if name and event.text.startswith(name) else " — ".join(filter(None, (name, event.text)))
            if event.source != "phone.media":
                text = " — ".join(part for part in (clip(event.title, 120), clip(event.text, 220)) if part)
            body = "=" + seen[text] if text in seen else clip(text, 344)
            seen.setdefault(text, event.id)
            lines.append(f"#{event.id} {event.at[11:19]} {state} {body}")
        return "\n".join(lines)

    def summary(self) -> dict[str, object]:
        first, last = self.members[0], self.members[-1]
        return {"source": first.source, "app": self.app, "start": first.at, "end": last.at,
                "last_state": _parts(last)[1], "members": [e.id for e in self.members]}


def _parts(event: Event) -> tuple[str, str, str]:
    if event.source == "phone.media" and event.state and (match := _MEDIA.fullmatch(event.title)):
        return match[1], match[2], match[3] or ""
    if event.source == "phone.location" and event.state and event.text:
        return "位置上报", "位置", event.title
    if event.source == "local-workspace" and event.title:
        return "工作区变更", "变更", event.title
    # 只有明确以普通通知接入的来源才能同文归段，业务通知不按相似文案或关键词归类。
    if event.source == "phone.notification" and event.title:
        return "同文通知", "通知", event.title
    return "", "", ""


def _consecutive(previous: Event, event: Event) -> bool:
    if event.source != previous.source or event.at[:10] != previous.at[:10]:
        return False
    if event.source == "phone.notification" and (event.title, event.text, event.url) != (
        previous.title, previous.text, previous.url
    ):
        return False
    try:
        delta = datetime.fromisoformat(event.at) - datetime.fromisoformat(previous.at)
    except (ValueError, TypeError):
        return False
    return 0 <= delta.total_seconds() <= (90 if event.source == "phone.notification" else 600)


def project(events: Sequence[Event]) -> Iterator[Observation]:
    """只归段相邻的同源记录。缺字段、时间倒退、夹杂别的通知均断开，不据此断言用户在场。"""
    members: list[Event] = []
    app = ""
    for event in events:
        current = _parts(event)[0]
        if members and (not current or current != app or not _consecutive(members[-1], event)):
            yield Observation(app, tuple(members))
            members.clear()
        app = current
        members.append(event)
    if members:
        yield Observation(app, tuple(members))


def _excerpt(text: str, size: int) -> str:
    tail = size // 3
    return text[:size - tail] + "…[中间省略]…" + text[-tail:]


def _limits(fields: list[tuple[dict[str, str], str, int]], revision: int) -> None:
    # 旧版每条固定 120/220。短字段没用完的字数和整批 2048 字余量优先补全短缺口，
    # 不按到达先后抢占，不因某个来源或关键词改变去向；同文引用不另算一份正文。
    spare = 2048
    needs: list[tuple[int, int]] = []
    for i, (row, key, size) in enumerate(fields):
        text = row[key] = " ".join(row[key].split())
        spare += max(0, size - len(text))
        if len(text) > size:
            cap = 500 if key == "标题" else 1500
            needs.append(((min(cap, len(text)) if revision == 1 else len(text)) - size, i))
    for n, (need, i) in enumerate(sorted(needs)):
        row, key, size = fields[i]
        if revision == 0:  # 只用于核对旧封存
            extra = 0
        elif revision == 1:
            extra = min(need, spare // (len(needs) - n))
        else:
            # 仍要查全文就不额外铺长摘录，避免两轮都重复发送。
            extra = need if need <= spare and len(row[key]) <= 1500 else 0
        spare -= extra
        if len(row[key]) > size + extra:
            row[key] = _excerpt(row[key], size + extra)
            if revision:
                row["省略提示"] = "中间内容未知，判定前用 read_event 核对全文"


def render(events: Sequence[Event], *, legacy: bool = False, revision: int = EXCERPT_REVISION) -> str:
    if legacy:
        return "\n".join(group.render() for group in project(events))
    # 所有外部字段都是单行 JSON 值，不能构造另一个顶层编号或伪造定时嘱托。
    rows: list[tuple[str, dict[str, str]]] = []
    excerpts: list[tuple[dict[str, str], str, int]] = []
    for group in project(events):
        seen: dict[tuple[str, str, str], str] = {}
        for event in group.members:
            identity = event.title, event.text, event.url
            fields: dict[str, str] = {"时间": event.at[5:19]}
            if event.id.startswith("t"):
                fields["到点查看"] = event.title
            elif identity in seen:
                fields["同文同源"] = seen[identity]
            else:
                fields["来源"] = event.source
                if event.title:
                    fields["标题"] = event.title
                    excerpts.append((fields, "标题", 120))
                if event.text:
                    fields["正文"] = event.text
                    excerpts.append((fields, "正文", 220))
                seen[identity] = event.id
            rows.append((event.id, fields))
    _limits(excerpts, revision)
    return "\n".join(f"#{key} " + json.dumps(row, ensure_ascii=False, separators=(",", ":")) for key, row in rows)


def day_view(events: Sequence[Event]) -> dict[str, object]:
    groups = list(project(events))
    return {"count": len(events), "units": len(groups), "media": sum(e.source == "phone.media" for e in events),
            "segments": [group.summary() for group in groups if len(group.members) > 1]}
