#!/usr/bin/env python3
"""真实入口验证外置插件 watch（PRO-004~006）、scheduler（SCH-001~003/SEC-005）与 markdown_memory（0116/证据与预算）。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any, cast
from zoneinfo import ZoneInfo

_CWD = Path.cwd()
if (_CWD / "plugins").is_dir() and str(_CWD) not in sys.path:
    sys.path.insert(0, str(_CWD))


class _FakeRuntimeMeta:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace


def _sync_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _sync_read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _sync_read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _sync_unlink(path: Path) -> None:
    path.unlink()


def _bound_descriptor(model_id: str) -> Any:
    from plugins.models.contract import BoundModelDescriptor, CapabilitySources, ModelCapabilities

    return BoundModelDescriptor(
        f"bind:{model_id}", "snap-1", 1, model_id, "c1", "stub", "1", "local", model_id,
        "chat", None, ModelCapabilities(context_window=32_000, max_output_tokens=2048),
        CapabilitySources(), "dig-1",
    )


class _ScriptedWatchCtx:
    """为 watch.Runtime 提供真实账本与确定性本地模型/程序化桩。"""

    def __init__(self, workspace: Path, catalog: object) -> None:
        from plugins.ledger.contract import MESSAGE_CATALOG
        from plugins.models.contract import (
            CHAT_MODELS, MODEL_CATALOG, CapabilitySources, ChatModelSelection, LLMResponse,
            ModelCapabilities, ModelCatalogSnapshot, ModelDescriptor, ModelRequest, ModelUnavailableError,
        )
        from plugins.programmatic.contract import PROGRAMMATIC

        self.runtime = _FakeRuntimeMeta(workspace)
        self.data_root = workspace / "plugin-data" / "watch"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.incidents: list[tuple[str, str]] = []
        self.model_behavior: dict[str, Callable[[ModelRequest], LLMResponse]] = {}
        self.wake_calls: list[dict[str, object]] = []

        @dataclass(frozen=True)
        class _ModelCatalogStub:
            def snapshot(self) -> ModelCatalogSnapshot:
                caps = ModelCapabilities(context_window=32_000, max_output_tokens=2048, supports_tool_calls=True)
                src = CapabilitySources()
                models = (
                    ModelDescriptor("primary-m", "c1", "chat", "primary-m", None, caps, src, "available"),
                    ModelDescriptor("backup-m", "c1", "chat", "backup-m", None, caps, src, "available"),
                )
                return ModelCatalogSnapshot(1, (), models, {"default": "primary-m"}, None)

        outer = self

        class _BoundChat:
            def __init__(self, model_id: str) -> None:
                self.descriptor = _bound_descriptor(model_id)

            async def complete(self, request: ModelRequest) -> LLMResponse:
                handler = outer.model_behavior.get(self.descriptor.model_id)
                if handler is None:
                    raise ModelUnavailableError(f"no handler for {self.descriptor.model_id}").exception()
                return handler(request)

        class _Execution:
            def __init__(self, model_id: str) -> None:
                self._model_id = model_id

            def chat(self) -> _BoundChat:
                return _BoundChat(self._model_id)

        class _ChatModelsStub:
            @asynccontextmanager
            async def independent_execution(
                self, *, model_id: str | None = None, reasoning_effort: str | None = None,
            ) -> AsyncIterator[_Execution]:
                _ = reasoning_effort
                yield _Execution(model_id or "primary-m")

            async def resolve(
                self, use: object, choice: object, session: object = None,
            ) -> ChatModelSelection:
                _ = use, choice, session
                return ChatModelSelection(model_id="backup-m", reasoning_effort=None)

        class _ProgrammaticStub:
            async def call(self, method: str, params: object = None) -> dict[str, object]:
                if method == "programmatic/message/send":
                    outer.wake_calls.append({"params": params})
                    return {"accepted": True}
                if method == "programmatic/message/result":
                    return {"status": "complete"}
                return {}

        self._services: dict[object, object] = {
            MESSAGE_CATALOG: catalog,
            MODEL_CATALOG: _ModelCatalogStub(),
            CHAT_MODELS: _ChatModelsStub(),
            PROGRAMMATIC: _ProgrammaticStub(),
        }

    def workspace_root(self, name: str) -> Path:
        root = self.runtime.workspace / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    def report_incident(self, kind: str, detail: str) -> None:
        self.incidents.append((kind, detail))

    @asynccontextmanager
    async def runtime_scope(self) -> AsyncIterator[None]:
        yield

    def require(self, key: Any) -> Any:
        return self._services[key]


async def _run_watch_suite(ws: Path, results: dict[str, bool]) -> None:
    from plugins.content.plugin import check_text
    from plugins.ledger.contract import ContentPart, Input, Output
    from plugins.ledger.log import MessageCatalog, MessageLog
    from plugins.models.contract import LLMResponse, ModelUnavailableError, ToolCall
    from plugins.watch.runtime import Runtime
    from plugins.watch.settings import Config

    db_path = ws / "watch_sessions.db"
    log = MessageLog(db_path)
    try:
        target_session = "akashic:probe"
        conv_in = log.writer(target_session, author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        conv_out = log.writer(target_session, author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
        conv_in.append("u1", Input((ContentPart("text", "在等合同确认邮件"),)))
        conv_out.append("a1", Output((ContentPart("text", "好的，有消息我叫你"),), "complete"))

        tz = ZoneInfo("Asia/Shanghai")
        now = datetime.now(tz).replace(hour=10, minute=30, second=0, microsecond=0)
        ctx = _ScriptedWatchCtx(ws, MessageCatalog(log))
        cfg = Config(target=target_session, watch_models=("primary-m", "backup-m"), daily_wakes=1, digest_hours=0, review_at="off")
        rt = Runtime(cast(Any, ctx), cfg)

        # 1. 单事件入口、key/状态去重与文件源合流（PRO-004）
        e1 = await rt.emit("phone.mail", title="重要邮件", text="合同已确认", key="mail-1")
        e1_dup = await rt.emit("phone.mail", title="重要邮件", text="合同已确认", key="mail-1")
        e2 = await rt.emit("phone.location", title="在家", text="书房", state=True, key="loc-1")
        e2_same = await rt.emit("phone.location", title="在家", text="书房", state=True, key="loc-2")
        e2_replay = await rt.emit("phone.location", title="在家", text="书房", state=True, key="loc-2")
        e3 = await rt.emit("phone.location", title="在公司", text="工位", state=True, key="loc-3")
        await asyncio.to_thread(
            _sync_write_text,
            rt.root / "sources" / "rss.jsonl",
            json.dumps({"title": "常规新闻", "text": "每日简报", "key": "rss-1"}, ensure_ascii=False) + "\n",
        )
        # 2. 全模型失败时游标严禁前进，保证事件不悄然丢失（PRO-006）
        await rt.tick(now, run_scripts=False)
        log_day = await asyncio.to_thread(_sync_read_text, rt.root / "log" / f"{now:%Y-%m-%d}.md")
        results["watch_single_entry_and_dedupe"] = (
            (e1, e1_dup, e2, e2_same, e2_replay, e3) == ("e1", "e1", "e2", "e2", "e2", "e3")
            and rt.state.next_id == 5
            and rt.state.offsets.get("rss", 0) > 0
        )
        results["watch_all_models_fail_preserves_cursor"] = (
            rt.state.judged == 0
            and any(kind == "watch_models_failed" for kind, _ in ctx.incidents)
            and "primary-m" in log_day
            and "backup-m" in log_day
        )

        # 3. 退避模型分流（wake/inbox/log）、每日叫醒额度降级与只读目录边界（PRO-005/PRO-006）
        def backup_decide(_req: object) -> LLMResponse:
            return LLMResponse(
                content="",
                tool_calls=(ToolCall("tc-1", "decide", {"items": [
                    {"id": "e1", "to": "wake", "why": "用户在等的合同确认邮件到了"},
                    {"id": "e2", "to": "inbox", "why": "位置状态变化"},
                    {"id": "e3", "to": "log"},
                    {"id": "e4", "to": "log"},
                ]}),),
            )

        ctx.model_behavior["primary-m"] = lambda _r: (_ for _ in ()).throw(ModelUnavailableError("primary down").exception())
        ctx.model_behavior["backup-m"] = backup_decide
        await rt.tick(now + timedelta(minutes=1), run_scripts=False)
        inbox_first = await asyncio.to_thread(_sync_read_text, rt.root / "inbox.md")

        e5 = await rt.emit("phone.mail", title="另一封急件", text="请立即签字", key="mail-2")
        ctx.model_behavior["backup-m"] = lambda _r: LLMResponse(
            content="",
            tool_calls=(ToolCall("tc-2", "decide", {"items": [{"id": e5, "to": "wake", "why": "紧急签字"}]}),),
        )
        await rt.tick(now + timedelta(minutes=2), run_scripts=False)
        inbox_second = await asyncio.to_thread(_sync_read_text, rt.root / "inbox.md")
        boundary_msg = rt.files.read("../secret.txt")
        results["watch_fallback_routing_wake_cap_and_read_boundary"] = (
            rt.state.judged == 5
            and "#e1 " in inbox_first
            and "#e2 " in inbox_first
            and "#e3 " not in inbox_first
            and "#e4 " not in inbox_first
            and len(ctx.wake_calls) == 1
            and len(rt.state.wakes) == 1
            and "#e5 " in inbox_second
            and "今日叫醒额度已用完" in inbox_second
            and "读不到这个文件" in boundary_msg
            and "#e1 " in rt.files.read("watch/inbox.md")
        )
    finally:
        log.close()


async def _run_scheduler_suite(ws: Path, results: dict[str, bool]) -> None:
    from plugins.scheduler.schedule import SCHEDULE_MAX_ACTIVE_JOBS, ScheduledJob
    from plugins.scheduler.store import JobStore

    # 1. 损坏存储必须显式失败且严禁覆盖原文件（SCH-001）
    corrupt_dir = ws / "sched_corrupt"
    corrupt_ok = True
    for idx, payload in enumerate((
        b"{broken",
        b"[]",
        b'{"version":3,"version":3,"jobs":[],"operations":{},"fires":{}}',
    )):
        path = corrupt_dir / f"s{idx}.json"
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, payload)
        store = JobStore(path)
        raised = False
        try:
            _ = store.read()
        except (ValueError, json.JSONDecodeError):
            raised = True
        corrupt_ok = corrupt_ok and raised and await asyncio.to_thread(_sync_read_bytes, path) == payload
    results["scheduler_corrupt_store_fails_loud_no_overwrite"] = corrupt_ok

    # 2. 容量上限 10 与幂等 Operation / key 冲突保护（SCH-002/SCH-003）
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    cap_store = JobStore(ws / "sched_cap" / "schedules.json")
    jobs = [
        ScheduledJob("at", "notify", now + timedelta(minutes=10 + i), "web", "c1", "s1", f"提醒 {i}", name=f"j{i}", id=f"job-{i}")
        for i in range(SCHEDULE_MAX_ACTIVE_JOBS + 1)
    ]
    for i in range(SCHEDULE_MAX_ACTIVE_JOBS):
        op = await cap_store.add(f"add-{i}", jobs[i], "ok")
        assert op.outcome == "success"
    replay_op = await cap_store.add("add-0", jobs[0], "ok")
    conflict_raised = False
    try:
        _ = await cap_store.add("add-0", jobs[1], "ok")
    except ValueError:
        conflict_raised = True
    cap_op = await cap_store.add("add-over", jobs[SCHEDULE_MAX_ACTIVE_JOBS], "ok")
    results["scheduler_capacity_cap_and_idempotent_ops"] = (
        replay_op.outcome == "success"
        and replay_op.job_ids == ("job-0",)
        and conflict_raised
        and cap_op.outcome == "error"
        and cap_op.job_ids == ()
        and "schedule_capacity_reached" in cap_op.response
        and len(cap_store.load()) == SCHEDULE_MAX_ACTIVE_JOBS
    )

    # 3. 触发防重放、重启恢复、过期清理与 prepare-fixed 取消（SCH-003/SEC-005）
    life_path = ws / "sched_life" / "schedules.json"
    life = JobStore(life_path)
    every_job = ScheduledJob("every", "notify", now, "web", "c1", "s1", "周期", interval_seconds=60, id="every-1", name="periodic")
    pending_at = ScheduledJob("at", "notify", now, "web", "c1", "s1", "待发", id="at-pending", name="shared")
    overdue_at = ScheduledJob("at", "notify", now - timedelta(seconds=600), "web", "c1", "s1", "过期", id="at-old", name="old")
    overdue_every = ScheduledJob("every", "notify", now - timedelta(seconds=150), "web", "c1", "s1", "补进", interval_seconds=60, id="every-old", name="missed")
    for item_idx, item in enumerate((every_job, pending_at, overdue_at, overdue_every)):
        _ = await life.add(f"init-{item_idx}", item, "ok")

    f1 = await life.start_fire(every_job)
    f1_dup = await life.start_fire(every_job)
    assert f1 is not None and f1_dup is not None and f1.key == f1_dup.key
    await life.settle(f1.key, "delivered", now=now + timedelta(seconds=5))
    no_refire = await life.start_fire(every_job)

    pending_fire = await life.start_fire(pending_at)
    assert pending_fire is not None
    restarted = JobStore(life_path)
    recovered = await restarted.recover(now + timedelta(minutes=10))

    cancel_op = await restarted.cancel("cancel-1", (pending_at.id,))
    same_name_new = ScheduledJob("at", "notify", now + timedelta(hours=1), "web", "c1", "s1", "同名新任务", id="at-new", name="shared")
    _ = await restarted.add("add-same-name", same_name_new, "ok")
    _ = await restarted.cancel("cancel-1", (pending_at.id,))
    after_replay = restarted.read()
    results["scheduler_fire_settle_restart_and_cancel"] = (
        no_refire is None
        and recovered.jobs["every-1"].run_count == 1
        and recovered.jobs["every-1"].fire_at > now
        and recovered.fires[pending_fire.key].status == "pending"
        and recovered.jobs["at-old"].enabled is False
        and recovered.jobs["every-old"].fire_at > now + timedelta(minutes=10)
        and cancel_op.job_ids == (pending_at.id,)
        and after_replay.fires[pending_fire.key].status == "cancelled"
        and "at-new" in after_replay.jobs
    )


async def _run_markdown_memory_suite(ws: Path, results: dict[str, bool]) -> None:
    from plugins.content.plugin import check_text
    from plugins.ledger.contract import ContentPart, Input, Output
    from plugins.ledger.log import MessageLog
    from plugins.markdown_memory.documents import MEMORY, InvalidDraft, Op
    from plugins.markdown_memory.plugin import Config, _over_budget, check_evidence, prune_memory, start_store
    from plugins.markdown_memory.store import MarkdownProfileStore
    from plugins.models.contract import LLMResponse, ModelRequest

    mem_root = ws / "memory"
    receipts_db = mem_root / "markdown-profile-writes.db"
    lock_path = mem_root / "markdown-profile.lock"
    store = MarkdownProfileStore(mem_root, receipts_db)

    # 1. 旧队列阻断、用户证据守卫、崩溃未应用草稿恢复与路径越界拒绝
    legacy_pending = mem_root / "PENDING.md"
    await asyncio.to_thread(_sync_write_text, legacy_pending, "- stale")
    legacy_blocked = False
    try:
        store.check_layout()
    except RuntimeError:
        legacy_blocked = True
    await asyncio.to_thread(_sync_unlink, legacy_pending)
    await start_store(store, lock_path)

    log = MessageLog(ws / "md_sessions.db")
    try:
        u_writer = log.writer("s1", author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        a_writer = log.writer("s1", author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
        u_msg = u_writer.append("u1", Input((ContentPart("text", "我每天早上喝黑咖啡"),)))
        a_msg = a_writer.append("a1", Output((ContentPart("text", "记下了"),), "complete"))

        assistant_rejected = False
        try:
            check_evidence((Op("add", MEMORY, line="- 用户每天喝黑咖啡", section="## 用户偏好", message_ids=("a1",)),),
                           store.workspace(None).texts, (u_msg, a_msg))
        except InvalidDraft:
            assistant_rejected = True
        check_evidence((Op("add", MEMORY, line="- 用户每天喝黑咖啡", section="## 用户偏好", message_ids=("u1",)),),
                       store.workspace(None).texts, (u_msg, a_msg))

        # 冻结账本 SQLite 原始行用于非破坏性比对
        with closing(sqlite3.connect(str(ws / "md_sessions.db"))) as conn:
            before_rows = conn.execute("SELECT seq, id, author, source, body FROM messages ORDER BY seq").fetchall()

        draft_payload: dict[str, object] = {
            "version": 3,
            "scope": None,
            "ops": [
                {"op": "add", "doc": MEMORY, "section": "## 用户事实", "message_ids": ["u1"],
                 "line": "- 核心项目：正在建设 Akashic 多插件真实场景验证体系以保障每次发布的静默回归可被阻断并覆盖游标与幂等恢复链路。"},
                {"op": "add", "doc": MEMORY, "section": "## 用户偏好", "message_ids": ["u1"],
                 "line": "- 习惯偏好：测试与提交流程严格要求静态类型门禁及动态真实入口探针在隔离临时工作区零费用稳定通过并保持账本只读。"},
                {"op": "create", "doc": "topics/project-alpha.md", "description": "Alpha 项目进展", "line": "- Alpha 使用独立隔离工作目录", "message_ids": ["u1"]},
            ],
        }
        _ = store.write_draft("ref-1", draft_payload, session_key="s1", generation=1)
        store.close()
        reopened = MarkdownProfileStore(mem_root, receipts_db)
        pending_before_start = reopened.pending_source_refs()
        await start_store(reopened, lock_path)
        reopened.apply("ref-1")  # 二次幂等重放不得重复插入
        mem_after_apply = reopened.read(MEMORY)

        escape_blocked = False
        try:
            _ = reopened.read("../escape.md")
        except ValueError:
            escape_blocked = True

        results["markdown_evidence_guard_and_receipt_replay"] = (
            legacy_blocked
            and assistant_rejected
            and pending_before_start == ("ref-1",)
            and reopened.is_applied("ref-1")
            and reopened.latest_applied("s1") == ("ref-1", 1)
            and mem_after_apply.count("核心项目：正在建设") == 1
            and (mem_root / "topics" / "project-alpha.md").is_file()
            and escape_blocked
        )

        # 2. 超额预算剪枝 + demote 下沉 + 1 次不合格草稿修正循环（ADR 0116）
        cfg = Config(memory_budget=80)
        was_over = bool(_over_budget(reopened.workspace(None), cfg))
        calls: list[str] = []

        @dataclass
        class _PruneChat:
            descriptor: Any = field(default_factory=lambda: _bound_descriptor("md-m"))

            async def complete(self, request: ModelRequest) -> LLMResponse:
                _ = request
                calls.append("call")
                if len(calls) == 1:
                    return LLMResponse(content=json.dumps({"ops": [{"op": "add", "doc": MEMORY, "line": "- illegal", "message_ids": ["u1"]}]}))
                return LLMResponse(content=json.dumps({
                    "ops": [
                        {"op": "demote", "doc": MEMORY, "old": "1", "target": "topics/details.md", "line": "- Alpha 详细背景", "description": "项目细节"},
                        {"op": "prune", "doc": MEMORY, "old": "2", "line": "- 偏好稳定通过真实探针"},
                    ],
                }, ensure_ascii=False))

        class _PruneExec:
            async def use(self, use: object, choice: object) -> _PruneChat:
                _ = use, choice
                return _PruneChat()

        class _PruneModels:
            @asynccontextmanager
            async def independent_execution(self) -> AsyncIterator[_PruneExec]:
                yield _PruneExec()

        await prune_memory(reopened, cast(Any, _PruneModels()), lock_path, cfg)
        pruned_ws = reopened.workspace(None)
        results["markdown_budget_pruning_and_demote"] = (
            was_over
            and len(calls) == 2
            and not _over_budget(pruned_ws, cfg)
            and (mem_root / "topics" / "details.md").is_file()
            and "- Alpha 详细背景" in reopened.read("topics/details.md")
            and "- 偏好稳定通过真实探针" in reopened.read(MEMORY)
        )

        # 3. 账本严格只读与非破坏性隔离
        with closing(sqlite3.connect(str(ws / "md_sessions.db"))) as conn:
            after_rows = conn.execute("SELECT seq, id, author, source, body FROM messages ORDER BY seq").fetchall()
        reopened.close()
        results["markdown_non_destructive_ledger_isolation"] = before_rows == after_rows
    finally:
        log.close()


async def run_all() -> dict[str, object]:
    started = time.monotonic()
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="akashic-extra-probe-") as td:
        root = Path(td)
        await _run_watch_suite(root, results)
        await _run_scheduler_suite(root, results)
        await _run_markdown_memory_suite(root, results)
    return {
        "checks": results,
        "all_passed": len(results) == 9 and all(results.values()),
        "elapsed_s": round(time.monotonic() - started, 3),
    }


def main() -> int:
    report = asyncio.run(run_all())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
