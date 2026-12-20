"""只读分拣回放。没有 Runtime、消息 writer、执行队列或用户工作区工具。

完整输入与精简输入复用当前判决器；这是输入策略对照，不是两个版本的全系统对照。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import cast

from .briefing import Briefing, Materials
from .events import Event
from .observations import EXCERPT_REVISION, project
from .trace import digest
from .watcher import COMPACT_SYSTEM, SYSTEM, TOOLS, Complete, Files, ModelFailure, Outcome, Reply, judge, tools_for


def fingerprints(batch: Sequence[Event], materials: Materials) -> dict[str, str]:
    projection = {"projection": digest(f"shared-excerpts-v{materials.revision}")} if materials.revision else {}
    return {**projection,
            "policy": digest([SYSTEM, TOOLS]), "system": digest(COMPACT_SYSTEM if materials.compact else SYSTEM),
            "events": digest([asdict(e) for e in batch]),
            "standing": digest(materials.standing), "live": digest(materials.live),
            "tools": digest(tools_for(materials.details)), "body": digest(materials.body), "details": digest(list(materials.details.items()))}


def original_refs(batch: Sequence[Event], briefing: Briefing, compact: bool, refs: Mapping[str, str]) -> dict[str, str]:
    # 早期封存使用原始 SYSTEM 和无短文阈值的摘录。只用旧规则核对当时所见，不把新投影当原稿。
    legacy = "system" not in refs
    prior = compact and refs.get("system") == "16fc47e99677b888a953ca19896459c4b66cc34df31e842135072ec646aacd40"
    revision = 0
    if "projection" in refs:
        revision = next((v for v in range(1, EXCERPT_REVISION + 1)
                         if refs["projection"] == digest(f"shared-excerpts-v{v}")), 0)
        if not revision or not compact or legacy or prior:
            raise ValueError("原始摘录策略未知或冲突")
    materials = briefing.project(batch, compact=compact, legacy=legacy, original_body=legacy or prior, revision=revision)
    actual = fingerprints(batch, materials)
    if prior or (compact and refs.get("system") == "a587abf136dd5b4716cbb19d167f94def701aab63dd10434acffec59348ea566"):
        # 旧说明指纹固定；第二版已使用逐条 JSON，仅说明变化。
        actual["system"] = refs["system"]
    if legacy:
        del actual["system"]
    return actual


@dataclass(frozen=True)
class Case:
    briefing: Briefing
    events: tuple[Event, ...]
    historical: Mapping[str, str]
    critical: frozenset[str] = frozenset()
    batch: str = ""
    refs: Mapping[str, str] = field(default_factory=dict)
    compact: bool = False


class Unavailable(Files):
    """历史没有留存文件工具的响应。不读现有文件去填过去的空白。"""
    def __init__(self) -> None:
        self.missing = 0

    def read(self, value: object) -> str:
        self.missing += 1
        return "回放缺少当时的文件快照。"

    def list(self, value: object) -> str:
        return self.read(value)

    def grep(self, pattern: object, value: object) -> str:
        return self.read(value)


type Baseline = Callable[[Complete, str, Materials, Sequence[Event], Files, Callable[[str], Event | None]], Awaitable[Outcome]]
type Encode = Callable[[Sequence[Mapping[str, object]], Sequence[Mapping[str, object]]], int]


@dataclass
class Meter:
    model: str
    provider: Complete | None
    encode: Encode | None
    first: int | None = None
    steps: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    models: set[str] = field(default_factory=set[str])

    async def __call__(self, model_id: str | None, messages: Sequence[Mapping[str, object]],
                       tools: Sequence[Mapping[str, object]]) -> Reply:
        if self.encode and self.first is None:
            self.first = self.encode(messages, tools)
        if not self.provider:
            raise ModelFailure("仅测请求编码，未运行模型")
        # 先记发起，失败也占一个位置；保留请求指纹而非正文或工具返回值。
        step: dict[str, object] = {"request": digest(messages), "tools": digest(tools), "status": "failed",
                                   "input": None, "output": None, "cached": None}
        self.steps.append(step)
        reply = await self.provider(model_id, messages, tools)
        self.models.add(reply.model)
        step.update(status="returned", model=reply.model)
        if usage := reply.usage:
            step.update(input=usage.input_tokens, output=usage.output_tokens, cached=usage.cached_input_tokens)
        return reply

    async def measure(self, case: Case, compact: bool, baseline: Baseline | None = None) -> dict[str, object]:
        materials = case.briefing.project(case.events, compact=compact)
        lookup = {e.id: e for e in case.events}
        files = Unavailable()
        def event(key: str) -> Event | None:
            if key not in lookup:
                files.missing += 1
            return lookup.get(key)
        if baseline and not compact:
            outcome = await baseline(self, self.model, materials, case.events, files, event)
        else:
            outcome = await judge(self, [self.model], materials.standing, materials.live, case.events, files, event,
                                  body=materials.body, details=materials.details, compact=materials.compact)
        def total(field: str) -> int | None:
            values = [step[field] for step in self.steps]
            counts = [v for v in values if type(v) is int and v >= 0]
            return sum(counts) if counts and len(counts) == len(values) else None
        inputs, outputs, cached = total("input"), total("output"), total("cached")
        return {"status": "not_run" if not self.provider else "judged" if outcome.model else "failed",
                "first_encoded": self.first, "calls": len(self.steps), "steps": self.steps,
                "input": inputs, "output": outputs, "cached": cached, "models": sorted(self.models),
                "total": inputs + outputs if inputs is not None and outputs is not None else None,
                "uncached": inputs - cached if inputs is not None and cached is not None else None,
                "lookups": dict(outcome.lookups), "unavailable": files.missing, "routes": {v.event.id: v.to for v in outcome.verdicts},
                "refs": fingerprints(case.events, materials)}


def validate(case: Case) -> bool:
    ids = [e.id for e in case.events]
    groups = list(project(case.events))
    if (not ids or len(ids) != len(set(ids)) or len(ids) > 40 or not case.critical.issubset(ids)
            or [e.id for g in groups for e in g.members] != ids):
        raise ValueError("事件编号、批次大小或关键事件归属无效")
    match = bool(case.refs and case.refs == original_refs(case.events, case.briefing, case.compact, case.refs))
    if case.batch and not match:
        raise ValueError("原始输入指纹不符，不能回放")
    return match


async def compare(case: Case, model: str, provider: Complete | None = None, encode: Encode | None = None,
                  *, reverse: bool = False, baseline: Baseline | None = None) -> dict[str, object]:
    match = validate(case)
    ids = [e.id for e in case.events]
    groups = list(project(case.events))
    arms = {k: await Meter(model, provider, encode).measure(case, k, baseline) for k in (reverse, not reverse)}
    full, compact = arms[False], arms[True]
    def routes(arm: dict[str, object]) -> dict[str, str]:
        return cast(dict[str, str], arm["routes"])
    before, after = routes(full), routes(compact)
    comparable = bool((not case.batch or match) and before and after and not full["unavailable"] and not compact["unavailable"]
                      and model and full["models"] == compact["models"] and full["models"] == [model])
    # comparable 只回答判决能否对照，不能把缺少一个工具步骤用量的两条链当完整账单。
    covered = comparable and all(arm["total"] is not None and arm["uncached"] is not None for arm in (full, compact))
    # 原始说明/材料属于实验变量；工具集不同时单列，不算作仅压缩材料的收益。
    tools = {step["tools"] for arm in (full, compact) for step in cast(list[dict[str, object]], arm["steps"])}
    return {"schema": 1, "usage_comparable": covered, "tools_match": len(tools) == 1 if full["calls"] and compact["calls"] else None,
            "requested_model": model, "date": case.briefing.now.date().isoformat(), "batch": case.batch,
            "input_match": match, "original_refs": dict(case.refs) if match else None, "comparable": comparable,
            "ids": ids, "units": len(groups), "historical": dict(case.historical), "critical": sorted(case.critical),
            "full": full, "compact": compact, "first_arm": "compact" if reverse else "full",
            "critical_misses": {"full": sorted(key for key in case.critical if before[key] != "wake"),
                                "compact": sorted(key for key in case.critical if after[key] != "wake")}
                               if comparable and case.critical else None,
            "changes": [key for key in ids if before[key] != after[key]] if comparable else None,
            "added_wakes": [key for key in ids if before[key] != "wake" and after[key] == "wake"] if comparable else None,
            "lost_wakes": [key for key in ids if before[key] == "wake" and after[key] != "wake"] if comparable else None,
            "new_misses": [key for key in ids if key in case.critical and before[key] == "wake" and after[key] != "wake"]
                          if comparable and case.critical else None}
