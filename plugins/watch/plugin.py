from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime

from agent.plugin_composition import RUNTIME_STARTED, RUNTIME_STOPPING, Context, stop_spawned
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from core.common.file_io import run_file_io
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.context.contract import MATERIALS_V4
from plugins.delivery.contract import DELIVERY_READ
from plugins.host_execution.contract import PROCESSES
from plugins.ledger.contract import Message
from plugins.ledger.contract import MESSAGE_CATALOG
from plugins.models.contract import CHAT_MODELS, MODEL_CALL_STATS, MODEL_CATALOG
from plugins.plugin_settings.contract import SETTINGS_FORMS, declare_settings
from plugins.programmatic.contract import PROGRAMMATIC
from plugins.reply.contract import REPLY_STATUS
from plugins.tools.contract import TOOLS, TOOL_DISPLAY
from plugins.ui.contract import UI_SLOTS, PluginUiDefinition, PluginUiRpcInvalidRequest
from plugins.userinformation.contract import USER_INFORMATION

from . import health, panel, urgent
from .contract import WATCH_EVENTS
from .events import read_day
from .runtime import Runtime, count_items, count_notes
from .settings import FORM, Config

POINTER = (
    "你在后台留着 {notes} 行便签（watch/notes.md），待看里有 {inbox} 条（watch/inbox.md）。那是你自己的事，不是这次对话的议程。你在后台各轮去过哪、留下了什么，系统记在 watch/trail.md，他问起你背地里做了什么就照它说。"
    "先听他这句话在说什么、此刻是什么状态，就回应这一件：他报了个状态或一件事，接住它；他交代了事，就去办，能自己定的自己定，不请示，也不问他已经说过的。"
    "回应比提问重要。想问只问一句，而且是顺着他刚说的话问；他没接的问题不问第二遍。他此刻没有心思多说，就短一点，不问。"
    "他的话短，你也短：他说一两句，你回三五句就够，不要把一句话展开成一篇。他分享一件高兴的事，就和他一起高兴，不要转成叮嘱和建议；没人问就不给建议。"
    "你平时看到、记下的关于他的事，和他正在说的有关时就用上，让他知道你看见了，说得出是从哪知道的；无关的不提，更不要一件件罗列。"
    "他提到一件过后才有结果的事，自己记一行，到时候挑他有空的时刻问（办法在技能 watch 里）。"
    "他问一件还在变的事现在怎么样了，就是在等它：你够得着的就自己去看，不问他要你本来看得到的东西。"
    "这件事还没到头，回答就不算做完：结束这一轮之前，先按技能 watch 里「他没让你盯，但他在等的事」把后面怎么接着看安排好，别让他问第二遍；已经结束的事和随口一问的常识不用。"
    "他问的事和记忆里某个专题沾边，先读它再答：照上次走通的路走，上次卡住的地方别再去撞，直接告诉他卡在哪、缺什么；上次看到的和这次看到的放在一起说。你在他各处看到过什么，按天记在 watch/journal/；他问起以前某天的数或记录，先到那里搜。"
    "他直接问你知道些什么，就坦白全说。")

api_version = 3
name = "watch"
version = "1.12.0"
desc = "值班：便宜的模型看着事件流，只在该叫的时候叫醒主 Agent；主 Agent 在后台醒来后自己决定做什么、说不说话"
inject = (TOOLS, PLUGIN_CONFIG, CHAT_MODELS, MODEL_CATALOG, MESSAGE_CATALOG, PROGRAMMATIC, PROCESSES, REPLY_STATUS, *urgent.SERVICES)
workspace_roots = ("watch",)


class Current:
    """用户信息入口的提供方：各来源最近一条状态事件。"""

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime

    async def describe(self) -> Mapping[str, object]:
        return {"queries": {"current": {
            "description": "各来源最近一次报告的用户状态和报告时间；没有某个来源不等于否定。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}}

    async def query(self, query: str, arguments: Mapping[str, object]) -> Mapping[str, object]:
        if query != "current" or arguments:
            return {"status": "invalid_query", "error": "Use current without arguments"}
        items = [{"source": event.source, "since": event.at, "state": " — ".join(part for part in (event.title, event.text) if part)[:1000]}
                 for event in await self._runtime.states()]
        return {"items": items, "semantics": "Latest state each source reported, with the time it started. Not a live measurement."}


async def apply(ctx: Context) -> None:
    """事件入口始终可用；只有配置了主对话，值班循环才启动。"""
    config = Config.model_validate(ctx.config)
    runtime = Runtime(ctx, config)
    _ = await ctx.provide(WATCH_EVENTS, runtime)
    if runtime.concerns or (runtime.feedback and config.feedback_enabled and config.trace_enabled):
        _ = await ctx.require(TOOLS).declare_group(ctx, always_on=True, description="持续关注和显式反馈，不等于消息推送")
    if runtime.feedback and config.feedback_enabled and config.trace_enabled:
        await runtime.feedback.register(ctx)
    if runtime.concerns:
        await runtime.concerns.register(ctx)
    _ = await ctx.inject((SETTINGS_FORMS, PLUGIN_CONFIG, MODEL_CATALOG),
                         lambda child: declare_settings(child, Config, FORM), name="settings")
    # 机制说明是普通技能，主 Agent 需要时用 load_skill 读取。
    _ = await ctx.inject((INSTALLED_ASSETS,), lambda child: child.require(INSTALLED_ASSETS).register(child, "skills", "skills"),
                         name="skills")

    # 用户来主对话聊天时给主 Agent 的一段提醒：后台攒下的东西不是这次对话的议程，先回应他这句话。
    async def pointer(snapshot: tuple[Message, ...], _source: str) -> dict[str, object]:
        if not snapshot or snapshot[-1].session_id != config.target:
            return {}
        notes, inbox = await run_file_io(
            lambda: (count_notes(runtime.root / "notes.md"), count_items(runtime.root / "inbox.md"))
        )
        text = POINTER.format(notes=notes, inbox=inbox)
        if runtime.concerns:
            text += ("\n已启用 watch_concern：承诺与需要跟进的事先查重再登记，用户处理或取消及时更新，"
                     "不要另建重复定时任务。saved 只在相关话题作背景；ready 先查最近对话，已经交付的不重复说。"
                     "事情相关、时机合适再自然分享，不为清空列表打扰。交付后另一次核对时，用实际送达的发现原文作为 delivery_quote。\n"
                     + await runtime.concern_text(datetime.now(runtime.zone), dialogue=True))
        return {"reminders": ({"name": "watch", "priority": 300, "replay": False, "text": text},)}

    _ = await ctx.inject((MATERIALS_V4,), lambda child: child.require(MATERIALS_V4).register(
        child, name="watch", kind="context", prepare=pointer), name="pointer")
    # 主 Agent 平时聊天想知道"用户现在怎么样"时，经统一的用户信息入口读到同一份状态。
    _ = await ctx.inject((USER_INFORMATION,), lambda child: child.require(USER_INFORMATION).register(child, Current(runtime)),
                         name="information")
    watcher: asyncio.Task[None] | None = None

    async def start(_event: object) -> None:
        nonlocal watcher
        if config.target:
            watcher = await ctx.spawn(runtime.follow(), name="watch")

    async def stop(_event: object) -> None:
        await stop_spawned(watcher)

    _ = await ctx.on(RUNTIME_STARTED, start)
    _ = await ctx.on(RUNTIME_STOPPING, stop)

    # 值班面板：侧栏插件面板里的一项，数据从日志、事件文件和账本现读。
    async def register_panel(child: Context) -> object:
        display = child.require(TOOL_DISPLAY)
        call_stats = child.require(MODEL_CALL_STATS)

        def tool_name(binding_id: str) -> str:
            try:
                return display(binding_id).name
            except Exception:
                return binding_id[:8]

        async def query(method: str, payload: dict[str, object], *, session_id: str | None, turn_id: str | None) -> dict[str, object]:
            now = datetime.now(runtime.zone)
            catalog = ctx.require(MESSAGE_CATALOG)
            if method == "status":
                reader = catalog.reader(config.target) if config.target else None
                return await run_file_io(lambda: panel.read_status(
                    runtime.root, now.date(), reader, now, read=panel.read_visible_talk))
            if method == "growth":
                day = panel.parse_day(payload, now.date())
                feedback = runtime.feedback
                def growth() -> dict[str, object]:
                    refs = feedback.day(day, catalog.reader(config.target)) if feedback else []
                    return panel.growth(runtime.root, day, health.Index.read(runtime.trace, now), refs,
                                        bool(feedback and config.feedback_enabled and config.trace_enabled))
                return await run_file_io(growth)
            if method == "evidence":
                book = runtime.concerns
                version = panel.parse_int_arg(payload, "version", maximum=10**12 - 1)
                cid = payload.get("id")
                if not book or not isinstance(cid, str) or version is None or set(payload) != {"id", "version"}:
                    raise PluginUiRpcInvalidRequest("需要开启关注并仅指定关注编号和修订版本")
                with child.borrow(DELIVERY_READ) as history:
                    result = await run_file_io(lambda: book.evidence(cid, version, catalog, tool_name, history))
                if "at" in result:
                    result["at"] = datetime.fromisoformat(result["at"]).astimezone(runtime.zone).isoformat()
                return dict(result)
            if method == "concerns":
                book = runtime.concerns
                items = await run_file_io(lambda: book.rows(now, history=True)) if book else []
                attempts = await book.project(items) if book else {}
                runs: dict[str, dict[str, object]] = {}
                if attempts and runtime.trace.enabled:
                    index = await run_file_io(lambda: health.Index.read(runtime.trace, now))
                    for session in attempts.values():
                        if session in index.runs:
                            runs[session] = dict(index.runs[session])
                            if session in runtime.trace.active and not runs[session].get("status"):
                                runs[session]["status"] = "running"
                return {"enabled": bool(book), "items": items, "limit": config.daily_thoughts if config.background_queue else 0,
                        "attempts": attempts, "runs": runs, "now": now.isoformat(),
                        "thought": await runtime.thought_status(now) if book and book.timed else None}
            if method == "discoveries":
                day = panel.parse_day(payload, now.date())
                book = runtime.concerns
                changes = await run_file_io(lambda: book.revisions(day=day.isoformat())) if book else []
                discoveries: dict[str, dict[str, object]] = {}
                if changes:
                    index = await run_file_io(lambda: health.Index.read(runtime.trace, now))
                    for change in changes:
                        session = str(change["session"])
                        if session in index.runs:
                            discoveries[session] = dict(index.runs[session])
                return {"enabled": bool(book), "changes": changes, "runs": discoveries}
            if method == "health":
                day = panel.parse_day(payload, now.date())
                cursor, active = runtime.state.judged, dict(runtime.trace.active)
                live = runtime.health(now)
                return {**live, **await run_file_io(lambda: health.snapshot(
                    runtime.root, runtime.trace, day, now, cursor, config.fast_sources, active))}
            if method == "event":
                day = panel.parse_day(payload, now.date())
                event_id = str(payload.get("id"))
                def original() -> dict[str, object]:
                    event = next((e for e in read_day(runtime.root, day) if e.id == event_id), None)
                    if event is None:
                        raise PluginUiRpcInvalidRequest("当日无此原始事件")
                    return {"title": event.title, "text": event.text, "url": event.url, "at": event.at,
                            "reasons": panel.explain(runtime.root, event, health.Index.read(runtime.trace, now))}
                return await run_file_io(original)
            if method == "round":
                session = panel.parse_session(payload)
                reader = catalog.reader(session)
                book = runtime.concerns
                changes = await run_file_io(lambda: book.revisions(session=session)) if book else []
                with child.borrow(DELIVERY_READ) as history:
                    steps, usage = await run_file_io(lambda: panel.read_round_detail(reader, tool_name, call_stats, history=history))
                for step in steps:
                    for field in ("at", "result_at"):
                        if field in step:
                            step[field] = datetime.fromisoformat(step[field]).astimezone(runtime.zone).isoformat()
                return {"steps": steps, "usage": usage, "changes": changes}
            if method == "log_verdicts":
                day = panel.parse_day(payload, now.date())
                start = panel.parse_int_arg(payload, "start", default=None, minimum=0)
                end = panel.parse_int_arg(payload, "end", default=None, minimum=0)
                offset = panel.parse_int_arg(payload, "offset", default=0, minimum=0) or 0
                limit = panel.parse_int_arg(payload, "limit", default=200, minimum=1, maximum=200) or 200
                return await run_file_io(
                    lambda: panel.read_log_verdicts(runtime.root, day, start=start, end=end, offset=offset, limit=limit)
                )
            if method != "day":
                raise PluginUiRpcInvalidRequest(f"不支持的查询：{method}")
            day = panel.parse_day(payload, now.date())
            reader = catalog.reader(config.target) if config.target else None
            with child.borrow(DELIVERY_READ) as history:
                talk, unavailable = await run_file_io(lambda: panel.read_visible_talk(reader, day, now, history))
            # 只对今天返回当前快照；历史页不倒填当下的关注数量和队列状态。
            live: dict[str, object] = {}
            book = runtime.concerns
            if day == now.date():
                live = {"configured": bool(config.target), "degraded": runtime.state.degraded,
                        "running": len(runtime.trace.active), "jobs": len(runtime.state.jobs),
                        "pending": max(0, runtime.state.next_id - 1 - runtime.state.judged),
                        "checked": runtime.state.orders_checked, "concerns": None}
                if book:
                    try:
                        active = await run_file_io(lambda: book.active(now))
                        live["concerns"] = sum(item["status"] != "saved" for item in active)
                    except (RuntimeError, OSError, ValueError, KeyError):
                        live["concerns_error"] = True
            ticks, usage = await run_file_io(lambda: panel.read_day_usage(runtime.root, day, catalog.reader, call_stats, tool_name))
            ticks = panel.compact_ticks_for_day(ticks)
            lanes = await run_file_io(lambda: panel.read_lanes(runtime.root, day))
            files = await run_file_io(
                lambda: {name: runtime.files.text(f"watch/{name}") or "" for name in ("WATCH.md", "notes.md", "inbox.md")}
            )
            return {"date": day.isoformat(), "today": now.date().isoformat(), "now": f"{now:%H:%M}", "interval": config.interval_minutes,
                    "ticks": ticks, "lanes": lanes, "talk": talk, "files": files, "usage": usage,
                    "live": live, "talk_unavailable": unavailable}

        return await child.require(UI_SLOTS).register_plugin_ui(
            child, PluginUiDefinition(module="plugin_ui.js", stylesheet="plugin_ui.css", slots=("sidebar.panels",)), query=query)

    _ = await ctx.inject((UI_SLOTS, TOOL_DISPLAY, MODEL_CALL_STATS), register_panel, name="panel")
