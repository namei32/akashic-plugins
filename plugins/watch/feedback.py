"""Watch 独占的显式评价引用。只追加，不覆盖、不自动撤销或清理；更正用新消息。

一个用户输入对同一事件只记一次。原话属于 Ledger，去向、理由、执行仍从各自记录读。
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from agent.plugin_composition import Context
from core.common.file_io import run_file_io
from plugins.ledger.contract import ContentPart, Input, MessageReader, OwnerStore, OwnerTransaction, is_user_input
from plugins.tools.contract import TOOLS, CallSource, Result

from .health import Index
from .trace import Trace, digest


class Rating(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    event: str = Field(pattern="^e[1-9][0-9]{0,19}$")
    label: Literal["及时", "没必要", "太晚", "喜欢", "理解错了", "其他", "撤回评价"]
    quote: str = Field(min_length=2, max_length=240)


def _result(row: Mapping[str, object]) -> Result:
    return Result("success", (ContentPart("text", f"已记录 #{row['event']} 的反馈引用：{row['label']}"),))


def original(row: Mapping[str, object], reader: MessageReader) -> str | None:
    seq = int(str(row["seq"]))
    messages = reader.read(after_seq=seq - 1, through_seq=seq)
    if reader.session_id != row["target"] or not messages or messages[0].message_id != row["message"] or not is_user_input(messages[0]):
        return None
    body = messages[0].body
    part = int(str(row["part"]))
    if not isinstance(body, Input) or part >= len(body.parts):
        return None
    start, size = int(str(row["start"])), int(str(row["size"]))
    text = str(body.parts[part].value)[start:start + size]
    return text if digest(text) == row["quote_hash"] else None


class Feedback:
    idempotent = True

    def __init__(self, store: OwnerStore, trace: Trace, target: str, zone: ZoneInfo) -> None:
        self.store, self.trace, self.target, self.zone = store, trace, target, zone

    async def prepare(self, arguments: Mapping[str, object], source: CallSource | None = None) -> Mapping[str, object] | str:
        if not self.trace.enabled or not source or not source.messages or source.messages[-1].session_id != self.target:
            return "只接受配置的主对话本轮反馈"
        try:
            rating = Rating.model_validate(dict(arguments))
        except ValueError as exc:
            return str(exc)
        message = next((m for m in reversed(source.messages) if m.session_id == self.target and is_user_input(m)), None)
        if not message or not isinstance(message.body, Input) or message.source != source.messages[-1].source:
            return "需要同一来源的本轮用户原话"
        for position, part in enumerate(message.body.parts):
            if part.kind == "text" and isinstance(part.value, str) and rating.quote in part.value:
                index = position
                start = part.value.index(rating.quote)
                break
        else:
            return "引文不是本轮用户原话"
        now = datetime.now(self.zone)
        records = await run_file_io(lambda: Index.read(self.trace, now))
        candidates = [a for a in records.history.get(rating.event, []) if a.get("committed") and a.get("route")
                      and a.get("scope") == digest(self.target) and datetime.fromisoformat(str(a["committed"])) <= message.recorded_at]
        if len(candidates) != 1:
            return "找不到本主对话下唯一、早于反馈且已提交的事件判决，不能猜测归属"
        return {"event": rating.event, "batch": candidates[0]["batch"], "label": rating.label,
                "target": self.target, "message": message.message_id, "seq": message.seq, "part": index,
                "start": start, "size": len(rating.quote), "quote_hash": digest(rating.quote),
                "at": message.recorded_at.astimezone(self.zone).isoformat(), "call": source.effect_key}

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        if arguments["target"] != self.target:
            return Result("error", (ContentPart("text", "主对话已切换"),))
        def commit(tx: OwnerTransaction) -> Result:
            ref = "entry:" + str(arguments["at"])[:10] + ":" + digest([self.target, arguments["message"], arguments["event"]])
            prior = tx.read(ref)
            if not prior:
                prior = tx.save(ref, arguments, expected_version=None)
            if not tx.read("op:" + key):
                _ = tx.save("op:" + key, {"ref": ref}, expected_version=None)
            return _result(prior.value)
        return await self.store.transact_async(commit)

    async def query(self, key: str) -> Result | None:
        def read() -> Result | None:
            op = self.store.read("op:" + key)
            item = self.store.read(str(op.value["ref"])) if op else None
            return _result(item.value) if item and item.value["target"] == self.target else None
        return await run_file_io(read)

    def day(self, day: date, reader: MessageReader) -> list[dict[str, object]]:
        start = f"entry:{day.isoformat()}"
        stop = start + ";"
        rows: list[dict[str, object]] = []
        while page := self.store.scan(start=start + ":", stop=stop):
            for _, item in page:
                if item.value["target"] == self.target:
                    rows.append({**item.value, "quote": original(item.value, reader)})
            stop = page[-1][0]
        return sorted(rows, key=lambda r: int(str(r["seq"])), reverse=True)

    async def register(self, ctx: Context) -> None:
        @asynccontextmanager
        async def open_tool(state: Mapping[str, object]) -> AsyncIterator[Feedback]:
            if state:
                raise ValueError("反馈不接受绑定配置")
            yield self

        _ = await ctx.require(TOOLS).register(ctx, name="watch_feedback", parameters=Rating.model_json_schema(),
            description="仅用户明确评价某次值班时，核对事件编号后引用本轮原话登记。label 是对原话的解读。沉默、推测和背景资料不算评价。",
            open=open_tool, idempotent=True)
