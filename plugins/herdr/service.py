"""Herdr 多机器编排服务：聚合拓扑、增量 Transcript 读取、审批应答与图片上传回读。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import ntpath
import os
import posixpath
import re
import secrets
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from plugins.design.contract import DesignBridge
from plugins.visuals.contract import VisualRenderer
from plugins.watch.contract import WatchEvents

from .adapters import (
    HARNESS_CATALOG,
    build_launch_args,
    default_permission_mode,
    discover_commands,
    enrich_items_for_ui,
    extract_session_meta,
    is_generic_pane_title,
    locate_local_transcript,
    lookup_agy_native_title,
    normalize_permission_mode,
    parse_transcript_chunk,
)
from .blocked import (
    build_answer_steps,
    classify_visible_screen,
    parse_blocked_screen,
    raw_fallback_prompt,
)
from .client import LocalHerdrClient
from .codex_model import _EFFORT, switch_model
from .machines import MachineRegistry, default_local_machine
from .mcp_bridge import (
    MANAGED_SKILL_MARKER,
    MCP_SERVER_SCRIPT,
    LocalMcpSocketServer,
    build_managed_skills,
    default_mcp_script,
    herdr_design_session_id,
    sync_local_agent_assets,
)
from .protocol import (
    HerdrError,
    HerdrUnavailableError,
    MachineConfig,
    is_valid_image_bytes,
    machine_capabilities,
    normalize_snapshot,
)
from .remote_bridge import RemoteHerdrClient
from .watches import WatchManager, now_ms

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_VISUAL_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_MAX_DESIGN_RESULT_CHARS = 48 * 1024


def _make_agent_name(kind: str) -> str:
    prefix = re.sub(r"[^a-z0-9]", "", kind.lower())[:10] or "agent"
    return f"{prefix}-{secrets.token_hex(3)}"


class HerdrService:
    """统一管理本机与远端多机器 Herdr 生命周期、状态缓存与 Transcript 增量读取。"""

    def __init__(
        self, data_root: Path, local_session: str = "default", local_socket: str = "",
        *, windows_host: MachineConfig | None = None,
    ) -> None:
        self.data_root = data_root
        self.upload_root = data_root / "uploads"
        self.visuals_root = data_root / "visuals"
        self.registry = MachineRegistry(data_root, default_local_machine(local_session, local_socket), windows_host=windows_host)
        self._clients: dict[str, LocalHerdrClient | RemoteHerdrClient] = {}
        self._visual_renderer: VisualRenderer | None = None
        self._design_bridge: DesignBridge | None = None
        self._watch_events: WatchEvents | None = None
        self._watch_emit_tasks: set[asyncio.Task[None]] = set()
        self._local_mcp_server: LocalMcpSocketServer | None = None
        self._mcp_script_by_machine: dict[str, str] = {}
        self._mcp_sync_tasks: dict[str, asyncio.Task[None]] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._dirty: set[str] = set()
        self._broadcast_requested: set[str] = set()
        self._reconcile_wake: dict[str, asyncio.Event] = {}
        self.watches = WatchManager(data_root, self._wake)
        self._watchers: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._pending_tools: dict[str, dict[str, dict[str, Any]]] = {}
        self._queued_prompts: dict[str, tuple[str, list[str] | None, str]] = {}
        self._transcript_cache: dict[tuple[str, str, str], str] = {}
        self._pane_transcript_cache: dict[tuple[str, str, str], tuple[float, str]] = {}
        self._pane_transcript_miss: dict[tuple[str, str, str], tuple[float, int, str, str]] = {}
        self._approval_probe_ts: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._bg_refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._pane_first_seen: dict[str, float] = {}
        self._last_pane_state: dict[str, tuple[str, int | None]] = {}
        self._unread_done: dict[str, int] = {}
        self._acknowledged_done: set[str] = set()
        self._pane_settings: dict[str, dict[str, str]] = {}
        self._pane_terminals: dict[str, str] = {}
        self._pending_model_switches: dict[str, tuple[str, str]] = {}
        self._pending_permission_switches: dict[str, str] = {}
        self._pending_drain_tasks: dict[str, asyncio.Task[None]] = {}
        self._pr_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._cmd_cache: dict[tuple[str, str, str, str], tuple[float, list[dict[str, str]]]] = {}
        self._wt_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._ui_state: dict[str, Any] = {
            "pins": [],
            "mutes": [],
            "renames": {},
            "archived": {},
            "sleeping": {},
            "recent_dirs": {},
            "worktree_prefs": {},
        }
        self._catalog_cache: dict[tuple[str, str], tuple[float, dict[str, object]]] = {}
        self._catalog_inflight: dict[tuple[str, str], asyncio.Task[dict[str, object]]] = {}
        self._warmed_machines: set[str] = set()
        self._pane_locks: dict[str, asyncio.Lock] = {}
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._remote_meta_cache: dict[str, dict[str, Any]] = {}
        self._remote_meta_tasks: dict[str, asyncio.Task[None]] = {}
        self._remote_meta_last_fetch: dict[str, float] = {}
        self._host_streams: tuple[Any, Any] | None = None
        self._closed = False
        self._load_catalog_disk_cache()
        self._load_ui_state()

    def _ui_state_path(self) -> Path:
        return self.data_root / "sidebar_state.json"

    def _load_ui_state(self) -> None:
        path = self._ui_state_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        for key in ("pins", "mutes"):
            if isinstance(raw.get(key), list):
                self._ui_state[key] = [str(x) for x in raw[key] if isinstance(x, str)]
        for key in ("renames", "archived", "sleeping", "recent_dirs", "worktree_prefs"):
            if isinstance(raw.get(key), dict):
                self._ui_state[key] = dict(raw[key])
        raw_unread = raw.get("unread_done")
        if isinstance(raw_unread, dict):
            self._unread_done = {
                str(k): int(v) for k, v in raw_unread.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        raw_ack = raw.get("acknowledged_done")
        if isinstance(raw_ack, list):
            self._acknowledged_done = {str(x) for x in raw_ack if isinstance(x, str)}
        raw_settings = raw.get("pane_settings")
        if isinstance(raw_settings, dict):
            self._pane_settings = {
                str(k): {str(sk): str(sv) for sk, sv in v.items() if isinstance(sk, str) and isinstance(sv, str)}
                for k, v in raw_settings.items()
                if isinstance(k, str) and isinstance(v, dict)
            }
        raw_terms = raw.get("pane_terminals")
        if isinstance(raw_terms, dict):
            self._pane_terminals = {
                str(k): str(v) for k, v in raw_terms.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }

    def _save_ui_state(self) -> None:
        path = self._ui_state_path()
        payload = {
            **self._ui_state,
            "unread_done": dict(self._unread_done),
            "acknowledged_done": sorted(self._acknowledged_done),
            "pane_settings": {k: dict(v) for k, v in self._pane_settings.items() if v},
            "pane_terminals": dict(self._pane_terminals),
        }
        tmp_path: str | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _update_pane_settings(self, q_key: str, updates: dict[str, str], *, terminal_id: str = "") -> None:
        clean = {k: v for k, v in updates.items() if isinstance(k, str) and isinstance(v, str)}
        cur = self._pane_settings.setdefault(q_key, {})
        changed = any(cur.get(k) != v for k, v in clean.items())
        cur.update(clean)
        tid = terminal_id.strip()
        if not tid and "/" in q_key:
            mid, pid = q_key.split("/", 1)
            pane = self._find_pane_meta(mid, pid)
            tid = str((pane or {}).get("terminal_id") or "").strip()
        if tid and self._pane_terminals.get(q_key) != tid:
            self._pane_terminals[q_key] = tid
            changed = True
        if changed:
            self._save_ui_state()

    def _mark_pane_acknowledged(self, q_key: str) -> None:
        had_unread = self._unread_done.pop(q_key, None) is not None
        added_ack = q_key not in self._acknowledged_done
        self._acknowledged_done.add(q_key)
        if had_unread or added_ack:
            self._save_ui_state()

    def attach_process_streams(self, ctx: Any, streams: Any) -> None:
        """绑定宿主进程管道：容器 host-bridge 模式下由宿主机直连本机 Herdr 与 SSH。"""
        self._host_streams = (ctx, streams)
        for mid, client in list(self._clients.items()):
            self._clients.pop(mid, None)
            if isinstance(client, RemoteHerdrClient):
                asyncio.create_task(client.close())

    async def detach_process_streams(self) -> None:
        """在宿主管道 fiber 卸载前关闭所有基于它的桥接进程。"""
        for mid, client in list(self._clients.items()):
            if isinstance(client, RemoteHerdrClient):
                self._clients.pop(mid, None)
                await client.close()
        self._host_streams = None

    def attach_visual_renderer(self, renderer: VisualRenderer) -> None:
        """可选挂载 Visuals 插件提供的预检与自包含 HTML 渲染能力。"""
        self._visual_renderer = renderer

    def detach_visual_renderer(self) -> None:
        self._visual_renderer = None

    def attach_design_bridge(self, bridge: DesignBridge) -> None:
        """可选挂载 Design 插件提供的画布工具与 HTML 快照发布能力。"""
        self._design_bridge = bridge

    def detach_design_bridge(self) -> None:
        self._design_bridge = None

    def design_bridge(self) -> DesignBridge | None:
        return self._design_bridge

    def attach_watch_events(self, events: WatchEvents) -> None:
        """可选挂载 Watch 统一事件入口（ADR 0150），投递跨端阻断审批与完成提醒。"""
        self._watch_events = events

    def detach_watch_events(self) -> None:
        self._watch_events = None

    def _schedule_watch_attention(
        self,
        *,
        kind: str,
        machine_id: str,
        machine_label: str,
        project_label: str,
        pane_id: str,
        title: str,
        agent: str,
        cwd: str,
        terminal_id: str,
        seq: int | None,
        comp_seq: int | None,
    ) -> None:
        """将未被会话 AgentWatch 接管的审批阻断 / 完成事件幂等交由 Akashic Watch 统一路由。"""
        events = self._watch_events
        if events is None or self._closed:
            return
        # 已被主对话主动监听（herdr_spawn/send/answer）的窗格由 JOB_NOTICES 唤醒，不重复投递 Watch。
        if self.watches.active(machine_id, pane_id) is not None:
            return
        anchor = terminal_id or "t"
        if kind == "blocked":
            step = str(seq) if seq is not None else str(int(time.time() // 30))
            ev_title = f"[Herdr 等待确认] {title}"
            action_hint = "正在等待人工审批或选择，请打开 Herdr 确认或通过 herdr_read/herdr_answer 处理。"
        else:
            step = str(comp_seq) if comp_seq is not None else (str(seq) if seq is not None else str(int(time.time() // 30)))
            ev_title = f"[Herdr 已完成] {title}"
            action_hint = "当前轮次已完成并回到空闲态，可前往审阅结果与改动。"
        ev_key = f"herdr:{kind}:{machine_id}:{pane_id}:{anchor}:{step}"
        detail_parts = [f"{machine_label} / {project_label}" if project_label else machine_label]
        if agent:
            detail_parts.append(agent)
        if cwd:
            detail_parts.append(cwd)
        ev_text = f"{' · '.join(detail_parts)}（{machine_id}/{pane_id}）\n{action_hint}"

        async def _emit() -> None:
            try:
                await events.emit(
                    "herdr",
                    title=ev_title,
                    text=ev_text,
                    url="/herdr",
                    at=datetime.now(UTC),
                    key=ev_key,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Herdr Watch event emit failed for %s", ev_key, exc_info=True)

        task = asyncio.create_task(_emit(), name=f"herdr-watch-emit:{machine_id}:{pane_id}")
        self._watch_emit_tasks.add(task)
        task.add_done_callback(self._watch_emit_tasks.discard)

    def capabilities(self) -> dict[str, bool]:
        return {
            "visuals": self._visual_renderer is not None,
            "design": self._design_bridge is not None,
        }

    def machine_capabilities(self, machine_or_id: MachineConfig | str) -> dict[str, Any]:
        cfg = self.registry.get(machine_or_id) if isinstance(machine_or_id, str) else machine_or_id
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_or_id}")
        return machine_capabilities(
            cfg,
            visuals=self._visual_renderer is not None,
            design=self._design_bridge is not None,
        )

    def _uses_local_fs(self, machine_id: str) -> bool:
        """当前进程是否可直接访问目标机器的文件系统（容器 host-bridge 模式下 local 也经宿主桥）。"""
        cfg = self.registry.get(machine_id)
        if not cfg or cfg.transport != "local":
            return False
        return not (self._host_streams is not None and os.environ.get("AKASHIC_EXECUTION_MODE") == "host-bridge")

    def _client_for(self, machine_id: str) -> LocalHerdrClient | RemoteHerdrClient:
        cfg = self.registry.get(machine_id)
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_id}")
        client = self._clients.get(machine_id)
        if client and client.machine == cfg:
            return client
        if isinstance(client, RemoteHerdrClient):
            asyncio.create_task(client.close())
        use_host_local = (
            cfg.transport == "local"
            and self._host_streams is not None
            and os.environ.get("AKASHIC_EXECUTION_MODE") == "host-bridge"
        )
        if cfg.transport == "local" and not use_host_local:
            new_client: LocalHerdrClient | RemoteHerdrClient = LocalHerdrClient(cfg)
        else:
            mid = cfg.id
            new_client = RemoteHerdrClient(
                cfg,
                host_streams=self._host_streams,
                local_on_host=use_host_local,
                reverse_handler=lambda op, params, _mid=mid: self.handle_mcp_rpc(_mid, op, params),
            )
        self._clients[machine_id] = new_client
        return new_client

    async def file_mtime(self, machine: str, path: str) -> int | None:
        return await self._client_for(machine).file_mtime(path)

    async def file_stat_sig(self, machine: str, path: str) -> tuple[int, int] | None:
        try:
            async with asyncio.timeout(1.5):
                return await self._client_for(machine).file_stat_sig(path)
        except (OSError, HerdrError, TimeoutError):
            return None

    async def chat_offset(self, pane: dict[str, Any]) -> int | None:
        machine, pid = pane["machine_id"], pane["pane_id"]
        agent = pane["agent"].lower()
        session = pane.get("agent_session")
        if not isinstance(session, dict):
            session = {}
        path = self._transcript_cache.get((machine, agent, str(session.get("value") or "")))
        if not path:
            path = self._pane_transcript_cache.get((machine, agent, pid), (0, ""))[1]
        if path:
            try:
                async with asyncio.timeout(0.3):
                    return (await self._client_for(machine).read_file_tail(path, max_bytes=16384)).get("end_offset")
            except (OSError, HerdrError, TimeoutError):
                return None
        return None

    async def start(self) -> None:
        self.watches.restore()
        if os.environ.get("AKASHIC_EXECUTION_MODE") != "host-bridge":
            if self._local_mcp_server is None:
                self._local_mcp_server = LocalMcpSocketServer(
                    lambda op, params: self.handle_mcp_rpc("local", op, params),
                )
            try:
                await self._local_mcp_server.start()
            except OSError:
                pass
        for cfg in self.registry.list():
            self._ensure_watcher(cfg.id)
        for mid in {w.machine_id for w in self.watches.records.values() if w.state == "watching"}:
            self._ensure_watcher(mid)
            self._wake(mid)

    def _cleanup_pane_state(self, q_key: str) -> None:
        self._queued_prompts.pop(q_key, None)
        self._pending_model_switches.pop(q_key, None)
        self._pending_permission_switches.pop(q_key, None)
        drain = self._pending_drain_tasks.pop(q_key, None)
        if drain and not drain.done():
            drain.cancel()
        changed = (
            self._pane_settings.pop(q_key, None) is not None
            or self._pane_terminals.pop(q_key, None) is not None
            or self._unread_done.pop(q_key, None) is not None
            or q_key in self._acknowledged_done
        )
        self._last_pane_state.pop(q_key, None)
        self._acknowledged_done.discard(q_key)
        self._pane_locks.pop(q_key, None)
        self._remote_meta_cache.pop(q_key, None)
        for key in [k for k in self._pending_tools if k.startswith(q_key + ":")]:
            self._pending_tools.pop(key, None)
        if changed:
            self._save_ui_state()

    def _cleanup_machine_state(self, machine_id: str) -> None:
        task = self._remote_meta_tasks.pop(machine_id, None)
        if task and not task.done():
            task.cancel()
        self._remote_meta_last_fetch.pop(machine_id, None)
        self._wt_cache.pop(machine_id, None)
        prefix = f"{machine_id}/"
        keys = (
            {k for k in self._queued_prompts if k.startswith(prefix)}
            | {k for k in self._pending_model_switches if k.startswith(prefix)}
            | {k for k in self._pending_permission_switches if k.startswith(prefix)}
            | {k for k in self._pending_drain_tasks if k.startswith(prefix)}
            | {k for k in self._pane_settings if k.startswith(prefix)}
            | {k for k in self._pane_terminals if k.startswith(prefix)}
            | {k for k in self._last_pane_state if k.startswith(prefix)}
            | {k for k in self._unread_done if k.startswith(prefix)}
            | {k for k in self._acknowledged_done if k.startswith(prefix)}
            | {k for k in self._pane_locks if k.startswith(prefix)}
            | {k for k in self._remote_meta_cache if k.startswith(prefix)}
        )
        for q_key in keys:
            self._cleanup_pane_state(q_key)

    async def close(self) -> None:
        self._closed = True
        self.watches.bind(None)
        for task in list(self._mcp_sync_tasks.values()):
            task.cancel()
        self._mcp_sync_tasks.clear()
        for task in list(self._catalog_inflight.values()):
            task.cancel()
        self._catalog_inflight.clear()
        for task in list(self._remote_meta_tasks.values()):
            task.cancel()
        self._remote_meta_tasks.clear()
        for task in list(self._pending_drain_tasks.values()):
            task.cancel()
        self._pending_drain_tasks.clear()
        for task in list(self._bg_refresh_tasks.values()):
            task.cancel()
        self._bg_refresh_tasks.clear()
        for task in list(self._watch_emit_tasks):
            task.cancel()
        self._watch_emit_tasks.clear()
        watchers = list(self._watchers.values())
        for stop, task in watchers:
            stop.set()
            task.cancel()
        self._watchers.clear()
        await asyncio.gather(*(task for _, task in watchers), return_exceptions=True)
        for client in list(self._clients.values()):
            if isinstance(client, RemoteHerdrClient):
                await client.close()
        self._clients.clear()
        if self._local_mcp_server is not None:
            await self._local_mcp_server.close()
            self._local_mcp_server = None

    def _ensure_watcher(self, machine_id: str) -> None:
        if self._closed or machine_id in self._watchers:
            return
        stop = asyncio.Event()
        task = asyncio.create_task(self._watch_machine(machine_id, stop), name=f"herdr-watch-{machine_id}")
        self._watchers[machine_id] = (stop, task)

    async def _stop_watcher(self, machine_id: str) -> None:
        entry = self._watchers.pop(machine_id, None)
        if entry:
            entry[0].set()
            entry[1].cancel()
        client = self._clients.pop(machine_id, None)
        if isinstance(client, RemoteHerdrClient):
            await client.close()
        self._snapshots.pop(machine_id, None)
        self._cleanup_machine_state(machine_id)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def subscribe_updates(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        return q

    def unsubscribe_updates(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _pane_seen_since_ms(self, machine_id: str, pane_id: str) -> float:
        q_key = f"{machine_id}/{pane_id}"
        seen = self._pane_first_seen.get(q_key)
        if seen is None:
            seen = time.time() * 1000.0
            self._pane_first_seen[q_key] = seen
        return seen

    @staticmethod
    def _extract_session_id_from_path(agent: str, path: str) -> str:
        low = agent.lower()
        if low == "agy":
            m = re.search(r"/brain/([0-9a-fA-F-]{6,80})/", path)
            return m.group(1).lower() if m else ""
        if low == "codex":
            m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$", path)
            return m.group(1).lower() if m else ""
        return ""

    def _pane_discovery_context(
        self,
        machine_id: str,
        pane_id: str,
        agent: str,
        cwd: str,
    ) -> tuple[float, set[str], bool]:
        """构造对齐 Alma jGe/Jia 的回退上下文：(since_ms, excluded_ids, has_cwd_rival)。"""
        since_ms = self._pane_seen_since_ms(machine_id, pane_id)
        ag_low = agent.lower()
        excluded: set[str] = set()
        has_rival = False
        norm_cwd = cwd.rstrip("/\\") if cwd else ""
        snap = self._snapshots.get(machine_id)
        if isinstance(snap, dict):
            for proj in snap.get("projects") or []:
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions") or []:
                    other_pid = str(sess.get("pane_id") or "")
                    if not other_pid or other_pid == pane_id or sess.get("exited"):
                        continue
                    other_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                    other_ag = str((other_sess or {}).get("agent") or sess.get("agent") or "").lower()
                    if other_ag != ag_low:
                        continue
                    other_val = str((other_sess or {}).get("value") or "").strip().lower()
                    if other_val:
                        excluded.add(other_val)
                    else:
                        cached = self._pane_transcript_cache.get((machine_id, ag_low, other_pid))
                        if cached:
                            cid = self._extract_session_id_from_path(ag_low, cached[1])
                            if cid:
                                excluded.add(cid)
                        other_cwd = str(sess.get("cwd") or proj_cwd).rstrip("/\\")
                        if norm_cwd and other_cwd and other_cwd == norm_cwd:
                            has_rival = True
        for (mid, cag, cpid), (_, cpath) in self._pane_transcript_cache.items():
            if mid == machine_id and cag == ag_low and cpid != pane_id:
                cid = self._extract_session_id_from_path(ag_low, cpath)
                if cid:
                    excluded.add(cid)
        return since_ms, excluded, has_rival

    @staticmethod
    def _snapshot_broadcast_sig(snap: dict[str, Any] | None) -> str:
        if not isinstance(snap, dict):
            return ""
        slim_projects = [
            {
                "workspace_id": p.get("workspace_id"),
                "label": p.get("label"),
                "cwd": p.get("cwd"),
                "sessions": [
                    {k: v for k, v in s.items() if k != "revision"}
                    for s in (p.get("sessions") or [])
                    if isinstance(s, dict)
                ],
            }
            for p in (snap.get("projects") or [])
            if isinstance(p, dict)
        ]
        return json.dumps(
            {
                "online": snap.get("online"),
                "error": snap.get("error"),
                "projects": slim_projects,
            },
            sort_keys=True,
            ensure_ascii=False,
        )

    def _schedule_machine_refresh(self, machine_id: str) -> None:
        if self._closed:
            return
        existing = self._bg_refresh_tasks.get(machine_id)
        if existing and not existing.done():
            return

        async def _run() -> None:
            try:
                await self.refresh_machine(machine_id)
            except Exception:
                logger.debug("Background machine refresh failed for %s", machine_id, exc_info=True)
            finally:
                if self._bg_refresh_tasks.get(machine_id) is asyncio.current_task():
                    self._bg_refresh_tasks.pop(machine_id, None)

        self._bg_refresh_tasks[machine_id] = asyncio.create_task(_run(), name=f"herdr-bg-refresh-{machine_id}")

    async def _refresh_after_input(self, machine_id: str) -> None:
        if self.watches.active(machine_id):
            await self.refresh_machine(machine_id)
        else:
            self._schedule_machine_refresh(machine_id)

    def _wake(self, machine_id: str) -> None:
        self._reconcile_wake.setdefault(machine_id, asyncio.Event()).set()

    def _has_active_work(self, machine_id: str) -> bool:
        if hasattr(self, "watches") and self.watches.active(machine_id):
            return True
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict) or not snap.get("online"):
            return False
        for proj in snap.get("projects") or []:
            for sess in proj.get("sessions") or []:
                if sess.get("agent_status") in ("working", "blocked"):
                    return True
        return False

    def _patch_snapshot_pane_status(self, machine_id: str, pane_id: str, status: str) -> None:
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict):
            return
        for proj in snap.get("projects") or []:
            for sess in proj.get("sessions") or []:
                if str(sess.get("pane_id") or "") == pane_id:
                    sess["agent_status"] = status
                    if status in ("working", "blocked"):
                        self._wake(machine_id)
                    return

    async def _watch_machine(self, machine_id: str, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set() and not self._closed:
            cfg = self.registry.get(machine_id)
            if not cfg:
                break
            reconcile_task: asyncio.Task[None] | None = None
            try:
                await self.refresh_machine(machine_id)
                backoff = 1.0
                client = self._client_for(machine_id)

                async def on_event(ev: dict[str, Any]) -> None:
                    ev_name = str(ev.get("event") or "")
                    if ev_name.startswith(("worktree.", "workspace.")):
                        self._wt_cache.pop(machine_id, None)
                    await self.refresh_machine(machine_id, broadcast=False)
                    self._broadcast({"type": "event", "machine_id": machine_id, "event": ev.get("event")})

                async def reconcile_loop() -> None:
                    wake = self._reconcile_wake.setdefault(machine_id, asyncio.Event())
                    offline_streak = 0
                    while not stop.is_set():
                        wake.clear()
                        online = bool(self._snapshots.get(machine_id, {}).get("online"))
                        if online:
                            offline_streak = 0
                        idle_interval = (
                            25.0
                            if cfg.transport != "windows_host" or getattr(client, "_subscription_ready", False)
                            else 10.0
                        )
                        if cfg.transport != "windows_host":
                            idle_interval = 30.0
                        if not online and not self.watches.active(machine_id):
                            offline_streak += 1
                            interval = min(60.0, 15.0 * (2 ** min(offline_streak - 1, 2)))
                        else:
                            interval = 3.0 if self._has_active_work(machine_id) else idle_interval
                            if online:
                                interval = self.watches.interval(machine_id, interval)
                        try:
                            await asyncio.wait_for(wake.wait(), timeout=interval)
                            offline_streak = 0
                        except TimeoutError:
                            await self.refresh_machine(machine_id)

                reconcile_task = asyncio.create_task(reconcile_loop(), name=f"herdr-reconcile-{machine_id}")
                await client.subscribe(on_event, stop)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Herdr subscription failed", exc_info=True)
                self._snapshots[machine_id] = {
                    "id": cfg.id,
                    "label": cfg.label,
                    "transport": cfg.transport,
                    "ssh_target": cfg.ssh_target,
                    "session": cfg.session,
                    "online": False,
                    "error": str(exc),
                    "projects": [],
                }
                self._broadcast({"type": "status", "machine_id": machine_id, "online": False})
                wait_s = backoff
                cur_client = self._clients.get(machine_id)
                if (
                    cfg.transport == "ssh"
                    and isinstance(cur_client, RemoteHerdrClient)
                    and cur_client.is_circuit_open()
                ):
                    wait_s = max(backoff, cur_client.circuit_remaining())
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait_s)
                except TimeoutError:
                    backoff = min(15.0, backoff * 1.8)
            finally:
                if reconcile_task is not None:
                    reconcile_task.cancel()
                    await asyncio.gather(reconcile_task, return_exceptions=True)

    async def refresh_machine(self, machine_id: str, *, broadcast: bool = True) -> dict[str, Any]:
        # One caller consumes all requests made since the last fetch began.
        self._dirty.add(machine_id)
        if broadcast:
            self._broadcast_requested.add(machine_id)
        async with self._refresh_locks.setdefault(machine_id, asyncio.Lock()):
            if machine_id not in self._dirty:
                return self._snapshots[machine_id]
            self._dirty.remove(machine_id)
            notify = machine_id in self._broadcast_requested
            self._broadcast_requested.discard(machine_id)
            return await self._refresh_once(machine_id, notify)

    async def _refresh_once(self, machine_id: str, broadcast: bool) -> dict[str, Any]:
        cfg = self.registry.get(machine_id)
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_id}")
        client = self._client_for(machine_id)
        targets = self.watches.targets(machine_id)
        sampled_at = now_ms()
        try:
            raw = await client.snapshot()
            if raw.get("online") is False:
                raise HerdrError("offline", str(raw.get("error") or "Herdr 离线"))
            if not all(isinstance(raw.get(key), list) for key in ("workspaces", "tabs", "panes")):
                raise HerdrError("invalid_snapshot", "Herdr 快照缺少窗格拓扑")
            snap = normalize_snapshot(cfg, raw)
            snap["capabilities"] = self.machine_capabilities(cfg)
        except Exception as exc:
            logger.debug("Herdr snapshot failed", exc_info=True)
            snap = {
                "id": cfg.id,
                "label": cfg.label,
                "transport": cfg.transport,
                "ssh_target": cfg.ssh_target,
                "session": cfg.session,
                "online": False,
                "error": str(exc),
                "capabilities": self.machine_capabilities(cfg),
                "projects": [],
            }
        prev = self._snapshots.get(machine_id)
        # 刷新快照时保留已确认设置，并对落定窗格调度非破坏性排队切换排空
        if snap.get("online"):
            ui_dirty = False
            live_pane_keys: set[str] = set()
            if (
                cfg.transport != "windows_host"
                and (self._visual_renderer is not None or self._design_bridge is not None)
                and machine_id not in self._mcp_script_by_machine
                and machine_id not in self._mcp_sync_tasks
                and not self._closed
            ):
                self._mcp_sync_tasks[machine_id] = asyncio.create_task(
                    self._background_sync_mcp_assets(machine_id),
                    name=f"herdr-mcp-sync-{machine_id}",
                )
            for proj in snap.get("projects") or []:
                proj_ws_id = str(proj.get("workspace_id") or "")
                proj_label = str(proj.get("label") or "")
                for sess in proj.get("sessions") or []:
                    pid = str(sess.get("pane_id") or "")
                    if not pid:
                        continue
                    q_key = f"{machine_id}/{pid}"
                    tid = str(sess.get("terminal_id") or "").strip()
                    if tid:
                        prev_tid = self._pane_terminals.get(q_key)
                        if prev_tid and prev_tid != tid:
                            self._pane_settings.pop(q_key, None)
                            self._unread_done.pop(q_key, None)
                            self._acknowledged_done.discard(q_key)
                            ui_dirty = True
                        if prev_tid != tid:
                            self._pane_terminals[q_key] = tid
                            ui_dirty = True
                    live_pane_keys.add(q_key)
                    cached_cfg = self._pane_settings.get(q_key)
                    if cached_cfg:
                        if cached_cfg.get("model") and not sess.get("model"):
                            sess["model"] = cached_cfg["model"]
                        if cached_cfg.get("effort") and not sess.get("effort"):
                            sess["effort"] = cached_cfg["effort"]
                        if cached_cfg.get("permission") and not sess.get("permission"):
                            sess["permission"] = cached_cfg["permission"]
                    st = str(sess.get("agent_status") or "unknown")
                    raw_comp_seq = sess.get("completion_seq")
                    comp_seq = raw_comp_seq if isinstance(raw_comp_seq, int) and not isinstance(raw_comp_seq, bool) else None
                    prev_state = self._last_pane_state.get(q_key)
                    prev_st, prev_comp_seq = prev_state if prev_state is not None else ("", None)
                    newly_done = False
                    if st == "working":
                        if self._unread_done.pop(q_key, None) is not None or q_key in self._acknowledged_done:
                            ui_dirty = True
                        self._acknowledged_done.discard(q_key)
                    elif st in ("idle", "done") and prev_state is not None:
                        became_done = (
                            prev_st == "working"
                            or (prev_comp_seq is not None and comp_seq is not None and comp_seq > prev_comp_seq)
                            or (st == "done" and prev_st != "done" and q_key not in self._acknowledged_done)
                        )
                        if became_done:
                            newly_done = q_key not in self._unread_done
                            self._unread_done[q_key] = now_ms()
                            ui_dirty = True
                    self._last_pane_state[q_key] = (st, comp_seq)
                    if prev_state is not None and q_key not in self._ui_state["mutes"] and q_key not in self._ui_state["archived"]:
                        custom_t = self._ui_state["renames"].get(q_key)
                        display_t = str(custom_t).strip() if isinstance(custom_t, str) and custom_t.strip() else str(sess.get("title") or pid)
                        if prev_st != "blocked" and st == "blocked":
                            self._broadcast({
                                "type": "attention",
                                "kind": "blocked",
                                "machine_id": machine_id,
                                "machine_label": cfg.label,
                                "workspace_id": proj_ws_id,
                                "project_label": proj_label,
                                "pane_id": pid,
                                "title": display_t,
                            })
                            raw_seq = sess.get("state_change_seq")
                            self._schedule_watch_attention(
                                kind="blocked",
                                machine_id=machine_id,
                                machine_label=cfg.label,
                                project_label=proj_label,
                                pane_id=pid,
                                title=display_t,
                                agent=str(sess.get("agent") or ""),
                                cwd=str(sess.get("cwd") or ""),
                                terminal_id=tid,
                                seq=raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None,
                                comp_seq=comp_seq,
                            )
                        elif newly_done:
                            self._broadcast({
                                "type": "attention",
                                "kind": "done",
                                "machine_id": machine_id,
                                "machine_label": cfg.label,
                                "workspace_id": proj_ws_id,
                                "project_label": proj_label,
                                "pane_id": pid,
                                "title": display_t,
                            })
                            raw_seq = sess.get("state_change_seq")
                            self._schedule_watch_attention(
                                kind="done",
                                machine_id=machine_id,
                                machine_label=cfg.label,
                                project_label=proj_label,
                                pane_id=pid,
                                title=display_t,
                                agent=str(sess.get("agent") or ""),
                                cwd=str(sess.get("cwd") or ""),
                                terminal_id=tid,
                                seq=raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None,
                                comp_seq=comp_seq,
                            )
                    if st in ("idle", "done") and (
                        q_key in self._pending_model_switches or q_key in self._pending_permission_switches
                    ):
                        self._schedule_pending_drain(machine_id, pid)
            prefix = f"{machine_id}/"
            stale_keys = (
                {k for k in self._unread_done if k.startswith(prefix) and k not in live_pane_keys}
                | {k for k in self._acknowledged_done if k.startswith(prefix) and k not in live_pane_keys}
                | {k for k in self._pane_settings if k.startswith(prefix) and k not in live_pane_keys}
                | {k for k in self._pane_terminals if k.startswith(prefix) and k not in live_pane_keys}
            )
            for sk in stale_keys:
                self._unread_done.pop(sk, None)
                self._acknowledged_done.discard(sk)
                self._pane_settings.pop(sk, None)
                self._pane_terminals.pop(sk, None)
                ui_dirty = True
            if ui_dirty:
                self._save_ui_state()
        if snap["online"] and targets:
            # Only protocol/file RPCs run under the refresh lock. Watch transitions
            # are synchronous and wake jobs through events after persisting.
            mtimes: dict[str, int | None] = dict.fromkeys(targets)
            for wid, path in targets.items():
                if path:
                    try:
                        mtimes[wid] = await client.file_mtime(path)
                    except (HerdrError, OSError, ValueError):
                        logger.warning("Cannot check done_file %s on %s", path, machine_id, exc_info=True)
            try:
                self.watches.on_snapshot(machine_id, snap, mtimes, sampled_at=sampled_at)
            except OSError:
                logger.exception("Herdr watch persistence failed on %s, will retry", machine_id)
        was_active = self._has_active_work(machine_id)
        self._snapshots[machine_id] = snap
        if not was_active and self._has_active_work(machine_id):
            self._wake(machine_id)
        if broadcast and self._snapshot_broadcast_sig(snap) != self._snapshot_broadcast_sig(prev):
            self._broadcast({"type": "snapshot", "machine_id": machine_id})
        return snap

    @staticmethod
    def _apply_session_meta(sess: dict[str, Any], meta: dict[str, Any]) -> None:
        raw_title = str(sess.get("title") or "")
        meta_title = str(meta.get("title") or "").strip()
        if meta_title and is_generic_pane_title(raw_title):
            sess["raw_title"] = raw_title
            sess["title"] = meta_title
        if meta.get("model") and not sess.get("model"):
            sess["model"] = str(meta["model"])
        if meta.get("effort") and not sess.get("effort"):
            sess["effort"] = str(meta["effort"])
        if meta.get("permission") and not sess.get("permission"):
            sess["permission"] = str(meta["permission"])
        last_active = meta.get("last_active_ms")
        if isinstance(last_active, (int, float)) and int(last_active) > int(sess.get("last_active_ms") or 0):
            sess["last_active_ms"] = int(last_active)

    def _schedule_remote_meta_refresh(self, machine_id: str, items: list[dict[str, Any]]) -> None:
        if self._closed or not items:
            return
        existing = self._remote_meta_tasks.get(machine_id)
        if existing and not existing.done():
            return
        self._remote_meta_last_fetch[machine_id] = time.monotonic()

        async def _run() -> None:
            try:
                client = self._client_for(machine_id)
                if not isinstance(client, RemoteHerdrClient):
                    return
                metas = await client.session_metas(items)
                changed = False
                for item in items:
                    pid = str(item.get("pane_id") or "")
                    if not pid:
                        continue
                    q_key = f"{machine_id}/{pid}"
                    new_meta = metas.get(pid) or {}
                    prev_meta = self._remote_meta_cache.get(q_key)
                    if new_meta:
                        if prev_meta != new_meta:
                            changed = True
                        self._remote_meta_cache[q_key] = new_meta
                    elif prev_meta is None:
                        self._remote_meta_cache[q_key] = {}
                if changed and not self._closed:
                    self._broadcast({"type": "meta_updated", "machine_id": machine_id})
            except Exception:
                logger.debug("Remote metadata refresh failed", exc_info=True)
            finally:
                if self._remote_meta_tasks.get(machine_id) is asyncio.current_task():
                    self._remote_meta_tasks.pop(machine_id, None)

        self._remote_meta_tasks[machine_id] = asyncio.create_task(_run(), name=f"herdr-meta-{machine_id}")

    async def _apply_worktree_links(self, machine_id: str, snap: dict[str, Any], *, force: bool = False) -> None:
        """通过 worktree.list 识别仓库主检出与 linked worktree 父子关系，按 repo_key 去重并缓存 30s。"""
        now = time.monotonic()
        cached = self._wt_cache.get(machine_id)
        if not force and cached and now - cached[0] < 30.0:
            links = cached[1]
        else:
            client = self._client_for(machine_id)
            links = {}
            seen_repos: set[str] = set()
            seen_ws: set[str] = set()
            for proj in snap.get("projects") or []:
                ws_id = str(proj.get("workspace_id") or "")
                if not ws_id or ws_id in seen_ws:
                    continue
                seen_ws.add(ws_id)
                try:
                    res = await client.call("worktree.list", {"workspace_id": ws_id}, timeout=3.0)
                except (HerdrError, TimeoutError, OSError):
                    continue
                if not isinstance(res, dict):
                    continue
                raw_src = res.get("source")
                source: dict[str, Any] = raw_src if isinstance(raw_src, dict) else {}
                repo_key = str(source.get("repo_key") or source.get("repo_root") or "")
                if repo_key and repo_key in seen_repos:
                    continue
                if repo_key:
                    seen_repos.add(repo_key)
                repo_root = str(source.get("repo_root") or "")
                repo_name = str(source.get("repo_name") or "")
                raw_wts = res.get("worktrees")
                wts: list[Any] = raw_wts if isinstance(raw_wts, list) else []
                main_ws_id = ""
                for w in wts:
                    if isinstance(w, dict) and not w.get("is_linked_worktree") and w.get("open_workspace_id"):
                        main_ws_id = str(w["open_workspace_id"])
                        break
                for w in wts:
                    if not isinstance(w, dict):
                        continue
                    ow_id = str(w.get("open_workspace_id") or "")
                    if not ow_id:
                        continue
                    is_linked = bool(w.get("is_linked_worktree"))
                    links[ow_id] = {
                        "is_worktree": is_linked,
                        "parent_workspace_id": main_ws_id if (is_linked and main_ws_id and main_ws_id != ow_id) else "",
                        "repo_root": repo_root,
                        "repo_name": repo_name,
                        "worktree_path": str(w.get("path") or ""),
                        "branch": str(w.get("branch") or ""),
                    }
                    seen_ws.add(ow_id)
            self._wt_cache[machine_id] = (now, links)
        for proj in snap.get("projects") or []:
            ws_id = str(proj.get("workspace_id") or "")
            meta = links.get(ws_id) or {}
            proj["is_worktree"] = bool(meta.get("is_worktree", False))
            proj["parent_workspace_id"] = str(meta.get("parent_workspace_id") or "")
            proj["repo_root"] = str(meta.get("repo_root") or "")
            proj["repo_name"] = str(meta.get("repo_name") or "")
            proj["worktree_path"] = str(meta.get("worktree_path") or "")
            if not proj.get("branch") and meta.get("branch"):
                proj["branch"] = str(meta["branch"])

    async def machine_snapshot(self, machine_id: str, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            self._wt_cache.pop(machine_id, None)
            existing = self._clients.get(machine_id)
            if isinstance(existing, RemoteHerdrClient):
                existing.reset_circuit()
                if existing.machine.transport == "windows_host":
                    asyncio.create_task(existing.wake_subscription())
            self._wake(machine_id)
        if refresh or machine_id not in self._snapshots:
            return await self.refresh_machine(machine_id)
        return self._snapshots[machine_id]

    def pane_meta(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        pane = self._find_pane_meta(machine_id, pane_id)
        return pane.copy() if pane else None

    async def fleet_snapshot(self, refresh: bool = False) -> dict[str, Any]:
        machines: list[dict[str, Any]] = []
        blocked_count = 0
        working_count = 0
        done_count = 0
        cfgs = self.registry.list()
        snaps = await asyncio.gather(*(self.machine_snapshot(cfg.id, refresh) for cfg in cfgs))
        for cfg, snap in zip(cfgs, snaps, strict=True):
            snap["capabilities"] = self.machine_capabilities(cfg)
            machines.append(snap)
            if snap.get("online") and snap.get("projects"):
                await self._apply_worktree_links(cfg.id, snap, force=refresh)
            use_host_local = (
                cfg.transport == "local"
                and self._host_streams is not None
                and os.environ.get("AKASHIC_EXECUTION_MODE") == "host-bridge"
            )
            use_local_fs = cfg.transport == "local" and not use_host_local
            remote_meta_items: list[dict[str, Any]] = []
            need_remote_refresh = False
            now_mono = time.monotonic()
            last_meta_fetch = self._remote_meta_last_fetch.get(cfg.id, 0.0)
            for proj in snap.get("projects", []):
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions", []):
                    st = sess.get("agent_status")
                    pid = str(sess.get("pane_id") or "")
                    q_key = f"{cfg.id}/{pid}"
                    is_muted = q_key in self._ui_state["mutes"]
                    is_archived = q_key in self._ui_state["archived"]
                    is_unread_done = (q_key in self._unread_done) and st in ("idle", "done")
                    sess["unread_done"] = is_unread_done
                    if not is_archived:
                        if st == "blocked" and not is_muted:
                            blocked_count += 1
                        elif st == "working":
                            working_count += 1
                        elif is_unread_done and not is_muted:
                            done_count += 1
                    agent_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                    agent = str(sess.get("agent") or "")
                    if not agent and agent_sess and agent_sess.get("agent"):
                        agent = str(agent_sess["agent"])
                        sess["agent"] = agent
                    cached_cfg = self._pane_settings.get(q_key)
                    if cached_cfg:
                        if cached_cfg.get("model"):
                            sess["model"] = cached_cfg["model"]
                        if cached_cfg.get("effort"):
                            sess["effort"] = cached_cfg["effort"]
                        if cached_cfg.get("permission"):
                            sess["permission"] = cached_cfg["permission"]
                    if use_local_fs and agent:
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                            cfg.id, pid, agent, sess_cwd
                        )
                        path = locate_local_transcript(
                            agent,
                            str(agent_sess.get("kind") or "") if agent_sess else "",
                            str(agent_sess.get("value") or "") if agent_sess else "",
                            sess_cwd,
                            pane_id=pid,
                            terminal_title=str(sess.get("terminal_title") or ""),
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                        if path:
                            try:
                                sess["last_active_ms"] = int(path.stat().st_mtime * 1000)
                            except OSError:
                                pass
                            meta = extract_session_meta(agent, path)
                            self._apply_session_meta(sess, meta)
                        elif agent.lower() == "agy" and agent_sess and agent_sess.get("value"):
                            native_t = lookup_agy_native_title(str(agent_sess["value"]))
                            if native_t:
                                self._apply_session_meta(sess, {"title": native_t})
                    elif not use_local_fs and agent and cfg.transport != "windows_host":
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        cached_meta = self._remote_meta_cache.get(q_key)
                        if cached_meta:
                            self._apply_session_meta(sess, cached_meta)
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                            cfg.id, pid, agent, sess_cwd
                        )
                        remote_meta_items.append(
                            {
                                "pane_id": pid,
                                "agent": agent,
                                "kind": str(agent_sess.get("kind") or "") if agent_sess else "",
                                "value": str(agent_sess.get("value") or "") if agent_sess else "",
                                "cwd": sess_cwd,
                                "terminal_title": str(sess.get("terminal_title") or ""),
                                "since_ms": since_ms,
                                "excluded_ids": sorted(excluded_ids),
                                "has_cwd_rival": has_cwd_rival,
                            }
                        )
                        age = now_mono - last_meta_fetch
                        if cached_meta is None or age >= 10.0 or (age >= 2.5 and is_generic_pane_title(str(sess.get("title") or ""))):
                            need_remote_refresh = True
                    if agent and not sess.get("permission"):
                        sess["permission"] = default_permission_mode(agent)
                    custom_title = self._ui_state["renames"].get(q_key)
                    if isinstance(custom_title, str) and custom_title.strip():
                        sess["title"] = custom_title.strip()
                    sess["pinned"] = q_key in self._ui_state["pins"]
                    sess["muted"] = q_key in self._ui_state["mutes"]
                    sess["archived"] = q_key in self._ui_state["archived"]
                    sess["sleeping"] = q_key in self._ui_state["sleeping"]
                    if q_key in self._pending_model_switches:
                        pm, pe = self._pending_model_switches[q_key]
                        sess["pending_model"] = {"model": pm, "effort": pe}
                        if st in ("idle", "done"):
                            self._schedule_pending_drain(cfg.id, pid)
                    else:
                        sess["pending_model"] = None
                    if q_key in self._pending_permission_switches:
                        pp = self._pending_permission_switches[q_key]
                        sess["pending_permission"] = pp
                        if st in ("idle", "done"):
                            self._schedule_pending_drain(cfg.id, pid)
                    else:
                        sess["pending_permission"] = None
            if snap.get("online") and remote_meta_items and (need_remote_refresh or refresh):
                self._schedule_remote_meta_refresh(cfg.id, remote_meta_items)
            if snap.get("online") and cfg.transport != "windows_host" and cfg.id not in self._warmed_machines and not self._closed:
                self._warmed_machines.add(cfg.id)
                for kind in ("codex", "agy", "claude"):
                    self._schedule_catalog_fetch(cfg.id, kind)
        return {
            "machines": machines,
            "harnesses": list(HARNESS_CATALOG),
            "blocked_count": blocked_count,
            "working_count": working_count,
            "done_count": done_count,
            "archived_count": len(self._ui_state["archived"]),
            "worktree_prefs": dict(self._ui_state["worktree_prefs"]),
            "recent_dirs": dict(self._ui_state["recent_dirs"]),
        }

    def _catalog_cache_path(self) -> Path:
        return self.data_root / "catalog_cache.json"

    def _load_catalog_disk_cache(self) -> None:
        path = self._catalog_cache_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        for k, entry in raw.items():
            if not isinstance(k, str) or "|" not in k or not isinstance(entry, dict):
                continue
            saved_at = entry.get("saved_at")
            data = entry.get("data")
            if not isinstance(saved_at, (int, float)) or not isinstance(data, dict):
                continue
            if now_wall - float(saved_at) > 86400 or data.get("state") != "ready":
                continue
            mid, kind = k.split("|", 1)
            # 标记为可立即展示，同时超过 300s 后台自动刷新
            self._catalog_cache[(mid, kind)] = (now_mono - 240.0, data)

    def _save_catalog_disk_cache(self) -> None:
        path = self._catalog_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            now_wall = time.time()
            payload: dict[str, object] = {}
            for (mid, kind), (_, data) in self._catalog_cache.items():
                if data.get("state") == "ready":
                    payload[f"{mid}|{kind}"] = {"saved_at": now_wall, "data": data}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _schedule_catalog_fetch(self, machine_id: str, kind: str) -> asyncio.Task[dict[str, object]]:
        key = (machine_id, kind.strip().lower())
        existing = self._catalog_inflight.get(key)
        if existing and not existing.done():
            return existing

        async def _run() -> dict[str, object]:
            try:
                data = await self._client_for(machine_id).model_catalog(key[1])
                self._catalog_cache[key] = (time.monotonic(), data)
                if data.get("state") == "ready":
                    self._save_catalog_disk_cache()
                return data
            finally:
                if self._catalog_inflight.get(key) is task:
                    self._catalog_inflight.pop(key, None)

        task = asyncio.create_task(_run())
        self._catalog_inflight[key] = task
        return task

    async def model_catalog(self, machine_id: str, kind: str, *, refresh: bool = False) -> dict[str, object]:
        key = (machine_id, kind.strip().lower())
        now = time.monotonic()
        if not refresh and key in self._catalog_cache:
            ts, cached = self._catalog_cache[key]
            state = cached.get("state")
            ttl = 300.0 if state == "ready" else (60.0 if state == "unsupported" else 15.0)
            if now - ts < ttl:
                return cached
            # 有已就绪缓存时：先返回并静默刷新，不让用户盯着"正在读取模型…"等待 5 秒。
            if cached.get("state") == "ready":
                self._schedule_catalog_fetch(machine_id, key[1])
                return cached
        task = self._schedule_catalog_fetch(machine_id, key[1])
        return await task

    async def upsert_machine(self, row: dict[str, Any]) -> dict[str, Any]:
        cfg = self.registry.upsert(row)
        self._mcp_script_by_machine.pop(cfg.id, None)
        await self._stop_watcher(cfg.id)
        self._ensure_watcher(cfg.id)
        return await self.refresh_machine(cfg.id)

    async def remove_machine(self, machine_id: str) -> None:
        self.registry.remove(machine_id)
        self._mcp_script_by_machine.pop(machine_id, None)
        await self._stop_watcher(machine_id)
        prefix = f"{machine_id}/"
        for key in [k for k in self._pending_tools if k.startswith(prefix)]:
            self._pending_tools.pop(key, None)
        for key in [k for k in self._queued_prompts if k.startswith(prefix)]:
            self._queued_prompts.pop(key, None)
        for key in [k for k in self._pane_locks if k.startswith(prefix)]:
            self._pane_locks.pop(key, None)
        for ck in [k for k in self._transcript_cache if k[0] == machine_id]:
            self._transcript_cache.pop(ck, None)
        self._broadcast({"type": "snapshot", "machine_id": machine_id})

    async def create_project(self, machine_id: str, cwd: str, label: str = "") -> dict[str, Any]:
        client = self._client_for(machine_id)
        await client.ensure_server()
        params: dict[str, Any] = {"cwd": cwd}
        if label.strip():
            params["label"] = label.strip()
        res = await client.call("workspace.create", params, timeout=12.0)
        await self.refresh_machine(machine_id)
        ws_id = str((res.get("workspace") or {}).get("workspace_id") or "")
        pane_id = str((res.get("root_pane") or {}).get("pane_id") or "")
        return {**res, "workspace_id": ws_id, "pane_id": pane_id}

    @staticmethod
    def _auto_branch_name(prefix: str = "fork") -> str:
        stamp = datetime.now(UTC).strftime("%m%d-%H%M")
        return f"{prefix}/{stamp}-{secrets.token_hex(2)}"

    async def create_worktree(self, machine_id: str, workspace_id: str, branch: str = "") -> dict[str, Any]:
        """在指定项目 workspace 上独立创建 Git Worktree，无需立刻发送对话消息。"""
        ws_id = workspace_id.strip()
        if not ws_id:
            raise HerdrError("bad_request", "创建 git worktree 需要先选择一个已有项目 workspace")
        client = self._client_for(machine_id)
        await client.ensure_server()
        br = branch.strip() or self._auto_branch_name("wt")
        wt = await client.call("worktree.create", {"workspace_id": ws_id, "branch": br}, timeout=20.0)
        wt_ws = str((wt.get("workspace") or {}).get("workspace_id") or ws_id)
        wt_pane = str((wt.get("root_pane") or {}).get("pane_id") or "")
        wt_info = wt.get("worktree") if isinstance(wt.get("worktree"), dict) else {}
        wt_path = str((wt_info or {}).get("path") or "")
        self._wt_cache.pop(machine_id, None)
        await self.refresh_machine(machine_id)
        return {"machine_id": machine_id, "workspace_id": wt_ws, "pane_id": wt_pane, "branch": br, "path": wt_path}

    async def remove_worktree(
        self, machine_id: str, workspace_id: str = "", path: str = "", *, force: bool = False
    ) -> dict[str, Any]:
        """移除已创建的 Git Worktree 或关闭对应工作区。"""
        client = self._client_for(machine_id)
        await client.ensure_server()
        params: dict[str, Any] = {}
        if workspace_id.strip():
            params["workspace_id"] = workspace_id.strip()
        if path.strip():
            params["path"] = path.strip()
        if force:
            params["force"] = True
        if not params:
            raise HerdrError("bad_request", "移除 worktree 需提供 workspace_id 或 path")
        res = await client.call("worktree.remove", params, timeout=20.0)
        self._wt_cache.pop(machine_id, None)
        await self.refresh_machine(machine_id)
        return {"ok": True, "result": res}

    async def _start_agent_and_wait_ready(
        self,
        client: LocalHerdrClient | RemoteHerdrClient,
        pane_id: str,
        *,
        agent_name: str,
        agent_kind: str,
        launch_args: list[str],
    ) -> bool:
        """启动 Agent（含 shell 就绪重试）、等待 launch_pending 落定并探测启动期阻塞审批。"""
        start_params: dict[str, Any] = {
            "name": agent_name,
            "kind": agent_kind,
            "pane_id": pane_id,
            "timeout_ms": 45_000,
        }
        if launch_args:
            start_params["args"] = launch_args

        blocked_on_start = False
        for attempt in range(4):
            try:
                await client.call("agent.start", start_params, timeout=50.0)
                break
            except HerdrError as exc:
                if exc.code == "agent_not_ready":
                    blocked_on_start = True
                    break
                if attempt < 3 and "not an available shell" in str(exc):
                    await asyncio.sleep(0.6)
                    continue
                raise

        if not blocked_on_start:
            for _ in range(25):
                raw_snap = await client.snapshot()
                raw_agents = raw_snap.get("agents")
                agents_raw: list[Any] = raw_agents if isinstance(raw_agents, list) else []
                ag_rec = next((a for a in agents_raw if isinstance(a, dict) and a.get("pane_id") == pane_id), None)
                if ag_rec and not ag_rec.get("launch_pending") and ag_rec.get("agent_status") not in (None, "", "unknown"):
                    if ag_rec.get("agent_status") == "blocked":
                        blocked_on_start = True
                    break
                await asyncio.sleep(0.5)
            if not blocked_on_start and agent_kind == "codex":
                await asyncio.sleep(1.5)
            try:
                vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                vis_text = str((vis.get("read") or {}).get("text") or "")
                if parse_blocked_screen(vis_text):
                    blocked_on_start = True
            except HerdrError:
                pass
        return blocked_on_start

    async def create_session(
        self,
        *,
        machine_id: str,
        cwd: str = "",
        workspace_id: str = "",
        worktree_branch: str = "",
        create_worktree: bool = False,
        agent_kind: str = "codex",
        model: str = "",
        effort: str = "",
        permission: str = "",
        title: str = "",
        prompt: str = "",
        image_paths: list[str] | None = None,
        before_send: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        client = self._client_for(machine_id)
        await client.ensure_server()
        ws_id = workspace_id.strip()
        orig_cwd = cwd.strip()
        target_cwd = orig_cwd
        pane_id = ""
        resolved_branch = worktree_branch.strip()
        if create_worktree and not resolved_branch:
            resolved_branch = self._auto_branch_name("wt")

        if resolved_branch:
            if not ws_id:
                raise HerdrError("bad_request", "创建 git worktree 需要先选择一个已有项目 workspace")
            wt = await client.call("worktree.create", {"workspace_id": ws_id, "branch": resolved_branch}, timeout=20.0)
            wt_ws = (wt.get("workspace") or {}).get("workspace_id")
            wt_pane = (wt.get("root_pane") or {}).get("pane_id")
            wt_info = wt.get("worktree") or {}
            if isinstance(wt_info, dict) and wt_info.get("path"):
                target_cwd = str(wt_info["path"])
            if wt_ws and wt_pane:
                ws_id = str(wt_ws)
                pane_id = str(wt_pane)

        if not pane_id:
            if not ws_id:
                ws_res = await client.call(
                    "workspace.create",
                    {"cwd": target_cwd or "~", **({"label": Path(target_cwd).name} if target_cwd else {})},
                    timeout=12.0,
                )
                ws_id = str((ws_res.get("workspace") or {}).get("workspace_id") or "")
                pane_id = str((ws_res.get("root_pane") or {}).get("pane_id") or "")
            else:
                tab_params: dict[str, Any] = {"workspace_id": ws_id}
                if target_cwd:
                    tab_params["cwd"] = target_cwd
                if title.strip():
                    tab_params["label"] = title.strip()
                tab_res = await client.call("tab.create", tab_params, timeout=12.0)
                pane_id = str((tab_res.get("root_pane") or {}).get("pane_id") or "")

        if not pane_id:
            raise HerdrError("create_failed", "未能获取新建窗格 ID")

        # 立即锚定新窗格的诞生时间并清除可能复用的旧窗格缓存，避免启动首秒串台到同目录历史会话。
        self._pane_first_seen[f"{machine_id}/{pane_id}"] = time.time() * 1000.0
        for key in [k for k in self._pane_transcript_cache if k[0] == machine_id and k[2] == pane_id]:
            self._pane_transcript_cache.pop(key, None)

        agent_name = _make_agent_name(agent_kind)
        norm_permission = normalize_permission_mode(agent_kind, permission, strict=False)
        mcp_script = await self.ensure_machine_mcp_assets(machine_id)
        launch_args = build_launch_args(
            agent_kind,
            model=model,
            effort=effort,
            permission=norm_permission,
            mcp_script_path=mcp_script,
        )
        blocked_on_start = await self._start_agent_and_wait_ready(
            client,
            pane_id,
            agent_name=agent_name,
            agent_kind=agent_kind,
            launch_args=launch_args,
        )

        created = {
            "machine_id": machine_id, "workspace_id": ws_id, "pane_id": pane_id,
            "agent": agent_kind, "agent_name": agent_name, "blocked_on_start": blocked_on_start,
        }
        if before_send:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id) or {}
            if pane.get("agent_status") == "blocked":
                blocked_on_start = created["blocked_on_start"] = True
            await before_send({
                **created, "baseline_seq": pane.get("state_change_seq"),
                "terminal_id": pane.get("terminal_id", ""),
                "baseline_status": pane.get("agent_status", "unknown"),
            })

        if prompt.strip() or image_paths:
            if blocked_on_start:
                self._queued_prompts[f"{machine_id}/{pane_id}"] = (prompt, image_paths, agent_name)
            else:
                await self.send_prompt(machine_id, pane_id, prompt, image_paths=image_paths, agent_name=agent_name)

        self._update_pane_settings(f"{machine_id}/{pane_id}", {
            **({"model": model} if model else {}),
            **({"effort": effort} if effort else {}),
            "permission": norm_permission,
        })
        if target_cwd:
            recents = list(self._ui_state["recent_dirs"].get(machine_id) or [])
            recents = [target_cwd] + [x for x in recents if x != target_cwd]
            self._ui_state["recent_dirs"][machine_id] = recents[:8]
            if resolved_branch:
                pref_cwd = orig_cwd or target_cwd
                self._ui_state["worktree_prefs"][f"{machine_id}:{pref_cwd}"] = {
                    "enabled": True,
                    "branch": resolved_branch,
                    "last_branch": resolved_branch,
                }
            self._save_ui_state()

        await self.refresh_machine(machine_id)
        return created

    def _compose_prompt_with_images(self, text: str, image_paths: list[str] | None) -> str:
        imgs = [p.strip() for p in (image_paths or []) if isinstance(p, str) and p.strip()]
        if not imgs:
            return text
        lines = [text.strip()] if text.strip() else ["请查看以下图片附件："]
        lines.append("")
        for p in imgs:
            lines.append(f"附件图片路径: {p}")
        return "\n".join(lines)

    async def _fetch_live_pane(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        """查询目标窗格最新实时元数据（同时兼容本机与 SSH）。"""
        client = self._client_for(machine_id)
        pane: dict[str, Any] | None = None
        try:
            result = await client.call("agent.list", {}, timeout=4.0)
            pane = next((row for row in result.get("agents", []) if isinstance(row, dict) and row.get("pane_id") == pane_id), None)
        except HerdrError:
            pane = None
        if not pane:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id)
        return dict(pane) if isinstance(pane, dict) else None

    async def _resolve_effective_settings(
        self, machine_id: str, pane_id: str, pane: dict[str, Any], runner: str
    ) -> dict[str, str]:
        """在停止旧进程前收集当前窗格已生效的 model / effort / permission（兼容容器 host-bridge、SSH 与本机）。"""
        q_key = f"{machine_id}/{pane_id}"
        cached = self._pane_settings.get(q_key, {})
        snap_pane = self._find_pane_meta(machine_id, pane_id) or {}
        remote_meta = self._remote_meta_cache.get(q_key) or {}
        model = str(cached.get("model") or pane.get("model") or snap_pane.get("model") or remote_meta.get("model") or "").strip()
        effort = str(cached.get("effort") or pane.get("effort") or snap_pane.get("effort") or remote_meta.get("effort") or "").strip()
        raw_perm = str(
            cached.get("permission") or pane.get("permission") or snap_pane.get("permission") or remote_meta.get("permission") or ""
        ).strip()
        cfg = self.registry.get(machine_id)
        if cfg and runner and (not model or not effort or not raw_perm):
            agent_sess = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else snap_pane.get("agent_session")
            cwd = str(pane.get("cwd") or snap_pane.get("cwd") or "")
            title = str(pane.get("terminal_title") or snap_pane.get("terminal_title") or "")
            meta: dict[str, Any] = {}
            if self._uses_local_fs(machine_id):
                path = locate_local_transcript(
                    runner,
                    str((agent_sess or {}).get("kind") or ""),
                    str((agent_sess or {}).get("value") or ""),
                    cwd,
                    pane_id=pane_id,
                    terminal_title=title,
                )
                if path:
                    meta = extract_session_meta(runner, path)
            elif cfg.transport != "windows_host":
                client = self._client_for(machine_id)
                if isinstance(client, RemoteHerdrClient) and not client.is_circuit_open():
                    since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(machine_id, pane_id, runner, cwd)
                    try:
                        metas = await client.session_metas([{
                            "pane_id": pane_id,
                            "agent": runner,
                            "kind": str((agent_sess or {}).get("kind") or ""),
                            "value": str((agent_sess or {}).get("value") or ""),
                            "cwd": cwd,
                            "terminal_title": title,
                            "since_ms": since_ms,
                            "excluded_ids": sorted(excluded_ids),
                            "has_cwd_rival": has_cwd_rival,
                        }])
                        fetched = metas.get(pane_id) or {}
                        if fetched:
                            self._remote_meta_cache[q_key] = fetched
                            meta = fetched
                    except HerdrError:
                        logger.debug("Remote session_metas lookup failed for %s", q_key, exc_info=True)
            if not model and meta.get("model"):
                model = str(meta["model"])
            if not effort and meta.get("effort"):
                effort = str(meta["effort"])
            if not raw_perm and meta.get("permission"):
                raw_perm = str(meta["permission"])
        permission = normalize_permission_mode(runner, raw_perm, strict=False) if raw_perm else default_permission_mode(runner)
        return {"model": model, "effort": effort, "permission": permission}

    async def _stop_pane_agent_and_wait(self, client: LocalHerdrClient | RemoteHerdrClient, pane_id: str) -> bool:
        """向窗格发送退出序列并确认旧 Agent 进程已真正退出；超时返回 False，绝不并发启动第二个实例。"""
        for key in ("esc", "ctrl+c", "ctrl+c"):
            await client.call("pane.send_keys", {"pane_id": pane_id, "keys": [key]}, timeout=3.0)
            await asyncio.sleep(0.2)
        for _ in range(16):
            await asyncio.sleep(0.32)
            snap = await client.snapshot()
            raw_agents = snap.get("agents")
            agents: list[Any] = raw_agents if isinstance(raw_agents, list) else []
            cur = next((a for a in agents if isinstance(a, dict) and a.get("pane_id") == pane_id), None)
            if not cur or not cur.get("agent"):
                return True
        return False

    async def _resolve_pane_session_id(
        self, machine_id: str, pane_id: str, pane: dict[str, Any], runner: str
    ) -> str:
        """从实时元数据、已绑定缓存或日志发现中解析当前窗格的真实会话 ID（兼容旧版 Herdr 不上报 agent_session）。"""
        sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
        direct = str((sess_info or {}).get("value") or "").strip()
        if direct:
            return direct
        snap_pane = self._find_pane_meta(machine_id, pane_id) or {}
        snap_sess = snap_pane.get("agent_session") if isinstance(snap_pane.get("agent_session"), dict) else None
        snap_val = str((snap_sess or {}).get("value") or "").strip()
        if snap_val:
            return snap_val
        r = runner.strip().lower()
        cached = self._pane_transcript_cache.get((machine_id, r, pane_id))
        path = cached[1] if cached else None
        if not path and r in {"codex", "agy", "claude"}:
            cwd = str(pane.get("cwd") or snap_pane.get("cwd") or "")
            title = str(pane.get("terminal_title") or snap_pane.get("terminal_title") or "")
            since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(machine_id, pane_id, r, cwd)
            client = self._client_for(machine_id)
            if isinstance(client, RemoteHerdrClient):
                path = await client.locate_transcript(
                    r, "id", "", cwd, pane_id=pane_id, terminal_title=title,
                    since_ms=since_ms, excluded_ids=excluded_ids, has_cwd_rival=has_cwd_rival,
                )
            else:
                local_p = locate_local_transcript(
                    r, "id", "", cwd, pane_id=pane_id, terminal_title=title,
                    since_ms=since_ms, excluded_ids=excluded_ids, has_cwd_rival=has_cwd_rival,
                )
                path = str(local_p) if local_p else None
            if path:
                self._pane_transcript_cache[(machine_id, r, pane_id)] = (time.monotonic(), path)
        return self._extract_session_id_from_path(r, path) if path else ""

    def _build_fork_args(
        self,
        runner: str,
        sess_val: str,
        *,
        model: str,
        effort: str,
        permission: str,
        mcp_script_path: str = "",
    ) -> tuple[list[str], str]:
        base = build_launch_args(
            runner, model=model, effort=effort, permission=permission, mcp_script_path=mcp_script_path
        )
        if sess_val:
            if runner == "codex":
                return ["fork", sess_val, *base], "native"
            if runner == "claude":
                return ["--resume", sess_val, "--fork-session", *base], "native"
        return base, "context_handoff"

    async def _build_handoff_draft(self, machine_id: str, pane_id: str) -> str:
        try:
            chat = await self.get_chat(machine_id, pane_id, mode="tail", limit=12)
        except Exception:
            return ""
        lines: list[str] = []
        for item in (chat.get("items") or [])[-8:]:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            txt = str(item.get("text") or "").strip()
            if kind in {"user", "assistant"} and txt:
                role = "用户" if kind == "user" else "助手"
                lines.append(f"- **{role}**: {txt[:400]}{'…' if len(txt) > 400 else ''}")
        if not lines:
            return ""
        return "以下是分叉自原会话的近期上下文摘要，请在此基础上继续：\n\n" + "\n".join(lines[-6:]) + "\n\n"

    async def fork_session(
        self,
        *,
        machine_id: str,
        pane_id: str,
        worktree_branch: str = "",
        create_worktree: bool = False,
        model: str = "",
        effort: str = "",
        permission: str = "",
        title: str = "",
        prompt: str = "",
    ) -> dict[str, Any]:
        """从现有 Agent 会话分叉一条独立对话分支（Codex/Claude 走原生 fork，Agy 走上下文交接），可选同时创建新 Git Worktree。"""
        client = self._client_for(machine_id)
        await client.ensure_server()
        pane = await self._fetch_live_pane(machine_id, pane_id)
        snap_pane = self._find_pane_meta(machine_id, pane_id) or {}
        if not pane:
            raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
        runner = str(pane.get("agent") or snap_pane.get("agent") or "").strip().lower() or "codex"
        ws_id = str(pane.get("workspace_id") or snap_pane.get("workspace_id") or "").strip()
        orig_cwd = str(pane.get("cwd") or snap_pane.get("cwd") or "").strip()
        target_cwd = orig_cwd
        cur = await self._resolve_effective_settings(machine_id, pane_id, pane, runner)
        next_model = model.strip() or cur["model"]
        next_effort = effort.strip() or cur["effort"]
        next_perm = normalize_permission_mode(runner, permission.strip() or cur["permission"], strict=False)
        sess_val = await self._resolve_pane_session_id(machine_id, pane_id, pane, runner)

        resolved_branch = worktree_branch.strip()
        if create_worktree and not resolved_branch:
            resolved_branch = self._auto_branch_name("fork")

        new_ws_id = ws_id
        new_pane_id = ""
        if resolved_branch:
            if not ws_id:
                raise HerdrError("bad_request", "分叉到新 worktree 需要原会话归属某个项目 workspace")
            wt = await client.call("worktree.create", {"workspace_id": ws_id, "branch": resolved_branch}, timeout=20.0)
            wt_ws = (wt.get("workspace") or {}).get("workspace_id")
            wt_pane = (wt.get("root_pane") or {}).get("pane_id")
            wt_info = wt.get("worktree") or {}
            if isinstance(wt_info, dict) and wt_info.get("path"):
                target_cwd = str(wt_info["path"])
            if wt_ws and wt_pane:
                new_ws_id = str(wt_ws)
                new_pane_id = str(wt_pane)
        if not new_pane_id:
            tab_label = title.strip() or f"Fork · {str(snap_pane.get('title') or runner)[:24]}"
            if new_ws_id:
                tab_params: dict[str, Any] = {"workspace_id": new_ws_id, "label": tab_label}
                if target_cwd:
                    tab_params["cwd"] = target_cwd
                tab_res = await client.call("tab.create", tab_params, timeout=12.0)
                new_pane_id = str((tab_res.get("root_pane") or {}).get("pane_id") or "")
            else:
                ws_res = await client.call("workspace.create", {"cwd": target_cwd or "~", "label": tab_label}, timeout=12.0)
                new_ws_id = str((ws_res.get("workspace") or {}).get("workspace_id") or "")
                new_pane_id = str((ws_res.get("root_pane") or {}).get("pane_id") or "")
        if not new_pane_id:
            raise HerdrError("create_failed", "未能获取分叉后的新窗格 ID")

        self._pane_first_seen[f"{machine_id}/{new_pane_id}"] = time.time() * 1000.0
        agent_name = _make_agent_name(runner)
        mcp_script = await self.ensure_machine_mcp_assets(machine_id)
        launch_args, fork_mode = self._build_fork_args(
            runner, sess_val, model=next_model, effort=next_effort, permission=next_perm, mcp_script_path=mcp_script
        )
        blocked_on_start = await self._start_agent_and_wait_ready(
            client,
            new_pane_id,
            agent_name=agent_name,
            agent_kind=runner,
            launch_args=launch_args,
        )
        handoff_draft = await self._build_handoff_draft(machine_id, pane_id) if fork_mode == "context_handoff" else ""
        if prompt.strip():
            full_prompt = f"{handoff_draft}{prompt.strip()}" if handoff_draft else prompt.strip()
            if blocked_on_start:
                self._queued_prompts[f"{machine_id}/{new_pane_id}"] = (full_prompt, None, agent_name)
            else:
                await self.send_prompt(machine_id, new_pane_id, full_prompt, agent_name=agent_name)
            handoff_draft = ""
        self._update_pane_settings(f"{machine_id}/{new_pane_id}", {
            **({"model": next_model} if next_model else {}),
            **({"effort": next_effort} if next_effort else {}),
            "permission": next_perm,
        })
        if resolved_branch and orig_cwd:
            self._ui_state["worktree_prefs"][f"{machine_id}:{orig_cwd}"] = {
                "enabled": True,
                "branch": resolved_branch,
                "last_branch": resolved_branch,
            }
            self._save_ui_state()
        if resolved_branch:
            self._wt_cache.pop(machine_id, None)
        await self.refresh_machine(machine_id)
        return {
            "machine_id": machine_id,
            "workspace_id": new_ws_id,
            "pane_id": new_pane_id,
            "agent": runner,
            "agent_name": agent_name,
            "fork_mode": fork_mode,
            "blocked_on_start": blocked_on_start,
            "source_session_id": sess_val,
            "worktree_branch": resolved_branch,
            "cwd": target_cwd,
            "handoff_draft": handoff_draft,
        }

    def _build_resume_args(
        self,
        runner: str,
        sess_val: str,
        *,
        model: str,
        effort: str,
        permission: str,
        mcp_script_path: str = "",
    ) -> list[str]:
        base = build_launch_args(
            runner,
            model=model,
            effort=effort,
            permission=permission,
            mcp_script_path=mcp_script_path,
        )
        if not sess_val:
            return base
        if runner == "agy":
            return ["--conversation", sess_val, *base]
        if runner == "claude":
            return ["--resume", sess_val, *base]
        if runner == "codex":
            return ["resume", sess_val, *base]
        if runner == "opencode":
            return ["-s", sess_val, *base]
        return base

    def _schedule_pending_drain(self, machine_id: str, pane_id: str) -> None:
        """为指定窗格调度单实例非破坏性排队切换排空（读路径不直接 pop，避免并发吞掉请求）。"""
        if self._closed:
            return
        q_key = f"{machine_id}/{pane_id}"
        existing = self._pending_drain_tasks.get(q_key)
        if existing and not existing.done():
            return
        task = asyncio.create_task(self._drain_pending_switches(machine_id, pane_id), name=f"herdr-drain-{q_key}")
        self._pending_drain_tasks[q_key] = task

    async def _drain_pending_switches(self, machine_id: str, pane_id: str) -> None:
        q_key = f"{machine_id}/{pane_id}"
        try:
            lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
            async with lock:
                pending_model = self._pending_model_switches.get(q_key)
                pending_perm = self._pending_permission_switches.get(q_key)
                if pending_model is None and pending_perm is None:
                    return
                pane = await self._fetch_live_pane(machine_id, pane_id)
                if not pane:
                    self._pending_model_switches.pop(q_key, None)
                    self._pending_permission_switches.pop(q_key, None)
                    return
                status = str(pane.get("agent_status") or "")
                if status in ("working", "blocked"):
                    # 窗格重新进入忙碌态：保留队列完整，等待下次空闲再执行
                    return
                runner = str(pane.get("agent") or "").strip().lower()
                sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
                sess_val = str((sess_info or {}).get("value") or "").strip()
                cur = await self._resolve_effective_settings(machine_id, pane_id, pane, runner or "codex")
                target_model = pending_model[0] if pending_model else cur["model"]
                target_effort = pending_model[1] if pending_model else cur["effort"]
                target_perm = pending_perm if pending_perm is not None else cur["permission"]

                # 若同时排队了权限切换与模型切换，且支持原位重启，合并为一次重启避免二次中断
                if pending_perm is not None and runner in {"agy", "claude", "codex", "opencode"} and sess_val:
                    client = self._client_for(machine_id)
                    exited = await self._stop_pane_agent_and_wait(client, pane_id)
                    if not exited:
                        self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": "旧进程未在限定时间内退出"})
                        return
                    mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
                    args = self._build_resume_args(
                        runner,
                        sess_val,
                        model=target_model,
                        effort=target_effort,
                        permission=target_perm,
                        mcp_script_path=mcp_script,
                    )
                    agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name(runner))
                    await client.call(
                        "agent.start",
                        {"name": agent_name, "kind": runner, "pane_id": pane_id, "args": args, "timeout_ms": 45_000},
                        timeout=50.0,
                    )
                    self._update_pane_settings(q_key, {"model": target_model, "effort": target_effort, "permission": target_perm}, terminal_id=str(pane.get("terminal_id") or ""))
                    self._pending_permission_switches.pop(q_key, None)
                    self._pending_model_switches.pop(q_key, None)
                    await self.refresh_machine(machine_id)
                    self._broadcast({
                        "type": "permission_changed",
                        "machine_id": machine_id,
                        "pane_id": pane_id,
                        "permission": target_perm,
                        "applied": True,
                    })
                    if pending_model is not None:
                        self._broadcast({
                            "type": "model_switched",
                            "machine_id": machine_id,
                            "pane_id": pane_id,
                            "model": target_model,
                            "effort": target_effort,
                        })
                    return

            # 分别执行剩余排队的模型或权限切换（各自获取锁并在成功后提交；遇到暂时忙碌保留预约）
            if pending_model is not None:
                try:
                    await self.set_session_model(machine_id, pane_id, pending_model[0], pending_model[1], queue_if_busy=False)
                    self._broadcast({"type": "model_switched", "machine_id": machine_id, "pane_id": pane_id, "model": pending_model[0], "effort": pending_model[1]})
                except HerdrError as exc:
                    if "回复结束后" not in str(exc):
                        self._pending_model_switches.pop(q_key, None)
                        self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
            if pending_perm is not None:
                try:
                    res = await self.set_permission_mode(machine_id, pane_id, pending_perm, queue_if_busy=False)
                    if not res.get("applied") and not res.get("queued"):
                        self._pending_permission_switches.pop(q_key, None)
                except HerdrError as exc:
                    if "回复结束后" not in str(exc):
                        self._pending_permission_switches.pop(q_key, None)
                        self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Herdr switch failed", exc_info=True)
            self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
        finally:
            if self._pending_drain_tasks.get(q_key) is asyncio.current_task():
                self._pending_drain_tasks.pop(q_key, None)

    async def set_session_model(
        self, machine_id: str, pane_id: str, model: str, effort: str, *, queue_if_busy: bool = True
    ) -> dict[str, Any]:
        client = self._client_for(machine_id)
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower()
            status = str(pane.get("agent_status") or "")
            cur_settings = await self._resolve_effective_settings(machine_id, pane_id, pane, runner or "codex")
            target_model = model.strip() or cur_settings["model"]
            target_effort = effort.strip().lower()
            effort_only = bool(target_effort and (not model.strip() or target_model == cur_settings["model"]))

            catalog = await self.model_catalog(machine_id, runner)
            models = catalog.get("models", [])
            match = (
                next((row for row in models if isinstance(row, dict) and row.get("id") == target_model), None)
                if isinstance(models, list) and target_model
                else None
            )
            if not effort_only and (catalog.get("state") != "ready" or match is None):
                raise HerdrError("bad_request", "目标机器的实时目录中没有此模型")

            if status not in ("idle", "done", "unknown"):
                if queue_if_busy:
                    self._pending_model_switches[q_key] = (target_model, target_effort)
                    self._broadcast({"type": "model_queued", "machine_id": machine_id, "pane_id": pane_id, "model": target_model, "effort": target_effort})
                    return {"model": target_model, "effort": target_effort, "queued": True}
                raise HerdrError("model_switch_unavailable", "请等当前回复结束后再切换模型")

            if runner == "codex":
                supported_effs = match.get("efforts", []) if isinstance(match, dict) else []
                if target_effort:
                    if isinstance(supported_effs, list) and supported_effs:
                        if target_effort not in supported_effs:
                            raise HerdrError("bad_request", "目标模型不支持该推理强度")
                    elif target_effort not in _EFFORT:
                        raise HerdrError("bad_request", "目标模型不支持该推理强度")
                tui_ok = False
                actual_effort = target_effort
                if (
                    isinstance(match, dict)
                    and (not target_effort or target_effort in _EFFORT)
                    and (pane.get("interactive_ready") or status in ("idle", "done"))
                ):
                    try:
                        actual_effort = await switch_model(client.call, pane_id, target_model, str(match["label"]), target_effort)
                        tui_ok = True
                    except HerdrError:
                        tui_ok = False
                if not tui_ok:
                    conv_id = await self._resolve_pane_session_id(machine_id, pane_id, pane, "codex")
                    if not conv_id:
                        raise HerdrError("model_switch_unavailable", "Codex 菜单切换失败且未能识别会话 ID，请先清空终端草稿后重试")
                    exited = await self._stop_pane_agent_and_wait(client, pane_id)
                    if not exited:
                        raise HerdrError("conflict", "旧 Codex 进程未在限定时间内退出，已取消原位切换")
                    mcp_script = await self.ensure_machine_mcp_assets(machine_id)
                    agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name("codex"))
                    resume_args = self._build_resume_args(
                        "codex", conv_id, model=target_model, effort=target_effort,
                        permission=cur_settings["permission"], mcp_script_path=mcp_script,
                    )
                    await client.call(
                        "agent.start",
                        {"name": agent_name, "kind": "codex", "pane_id": pane_id, "args": resume_args, "timeout_ms": 45_000},
                        timeout=50.0,
                    )
                    await self.refresh_machine(machine_id)
                self._pending_model_switches.pop(q_key, None)
                self._update_pane_settings(q_key, {"model": target_model, "effort": actual_effort, "permission": cur_settings["permission"]}, terminal_id=str(pane.get("terminal_id") or ""))
                return {"model": target_model, "effort": actual_effort}

            if runner == "agy":
                conv_id = await self._resolve_pane_session_id(machine_id, pane_id, pane, "agy")
                if not conv_id:
                    raise HerdrError("model_switch_unavailable", "未能识别当前 Agy 会话 ID，无法原地续接换模型/强度")
                exited = await self._stop_pane_agent_and_wait(client, pane_id)
                if not exited:
                    raise HerdrError("conflict", "旧 Agy 进程未在限定时间内退出，已取消原位重启")
                mcp_script = await self.ensure_machine_mcp_assets(machine_id)
                agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name("agy"))
                resume_args = self._build_resume_args(
                    "agy", conv_id, model=target_model, effort=target_effort,
                    permission=cur_settings["permission"], mcp_script_path=mcp_script,
                )
                await client.call(
                    "agent.start",
                    {"name": agent_name, "kind": "agy", "pane_id": pane_id, "args": resume_args, "timeout_ms": 45_000},
                    timeout=50.0,
                )
                self._pending_model_switches.pop(q_key, None)
                self._update_pane_settings(q_key, {"model": target_model, "effort": target_effort, "permission": cur_settings["permission"]}, terminal_id=str(pane.get("terminal_id") or ""))
                await self.refresh_machine(machine_id)
                return {"model": target_model, "effort": target_effort}

            if runner == "claude":
                conv_id = await self._resolve_pane_session_id(machine_id, pane_id, pane, "claude")
                if target_effort and conv_id:
                    exited = await self._stop_pane_agent_and_wait(client, pane_id)
                    if not exited:
                        raise HerdrError("conflict", "旧 Claude 进程未在限定时间内退出，已取消原位切换")
                    agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name("claude"))
                    resume_args = self._build_resume_args(
                        "claude", conv_id, model=target_model, effort=target_effort, permission=cur_settings["permission"]
                    )
                    await client.call(
                        "agent.start",
                        {"name": agent_name, "kind": "claude", "pane_id": pane_id, "args": resume_args, "timeout_ms": 45_000},
                        timeout=50.0,
                    )
                else:
                    if not target_model:
                        raise HerdrError("model_switch_unavailable", "未能识别当前 Claude 会话 ID，无法单独切换强度")
                    await client.call("pane.send_text", {"pane_id": pane_id, "text": f"/model {target_model}"}, timeout=5.0)
                    await asyncio.sleep(0.12)
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=5.0)
                self._pending_model_switches.pop(q_key, None)
                eff_out = target_effort or cur_settings["effort"]
                self._update_pane_settings(q_key, {"model": target_model, "effort": eff_out, "permission": cur_settings["permission"]}, terminal_id=str(pane.get("terminal_id") or ""))
                await self.refresh_machine(machine_id)
                return {"model": target_model, "effort": eff_out}

            raise HerdrError("model_switch_unavailable", f"运行器 {runner or '未知'} 暂不支持在线切换模型")

    async def send_prompt(
        self,
        machine_id: str,
        pane_id: str,
        text: str,
        image_paths: list[str] | None = None,
        agent_name: str = "",
    ) -> dict[str, Any]:
        lock = self._pane_locks.setdefault(f"{machine_id}/{pane_id}", asyncio.Lock())
        async with lock:
            return await self._send_prompt(machine_id, pane_id, text, image_paths, agent_name)

    async def _send_prompt(
        self, machine_id: str, pane_id: str, text: str, image_paths: list[str] | None, agent_name: str,
    ) -> dict[str, Any]:
        full_text = self._compose_prompt_with_images(text, image_paths)
        if not full_text.strip():
            raise HerdrError("bad_request", "发送内容不能为空")
        self._mark_pane_acknowledged(f"{machine_id}/{pane_id}")
        client = self._client_for(machine_id)
        target_name = agent_name.strip()
        pane = self._find_pane_meta(machine_id, pane_id)
        if not target_name:
            if not pane:
                await self.refresh_machine(machine_id, broadcast=False)
                pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            if not str(pane.get("agent") or "").strip():
                raise HerdrError("bad_request", "当前窗格没有运行中的 Agent，已拒绝向普通 shell 发送对话内容")
            target_name = str(pane.get("agent_name") or "").strip()
        if target_name:
            try:
                res = await client.call("agent.prompt", {"target": target_name, "text": full_text}, timeout=15.0)
                self._pane_transcript_miss = {k: v for k, v in self._pane_transcript_miss.items() if k[0] != machine_id or k[2] != pane_id}
                await self._refresh_after_input(machine_id)
                return res
            except HerdrError as exc:
                if "not an active named agent" not in str(exc) and "unknown variant" not in str(exc):
                    raise
                if pane and not str(pane.get("agent") or "").strip():
                    raise HerdrError("bad_request", "目标 Agent 已退出，已拒绝向普通 shell 键入文本") from exc
        await client.call("pane.send_text", {"pane_id": pane_id, "text": full_text}, timeout=10.0)
        await asyncio.sleep(0.15)
        res = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=10.0)
        self._pane_transcript_miss = {k: v for k, v in self._pane_transcript_miss.items() if k[0] != machine_id or k[2] != pane_id}
        await self._refresh_after_input(machine_id)
        return res

    def _find_pane_meta(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        snap = self._snapshots.get(machine_id)
        if not snap:
            return None
        for proj in snap.get("projects", []):
            for sess in proj.get("sessions", []):
                if sess.get("pane_id") == pane_id:
                    return sess
        return None

    async def get_chat(
        self,
        machine_id: str,
        pane_id: str,
        from_offset: int = 0,
        *,
        mode: str = "since",
        before: int = -1,
        limit: int = 60,
    ) -> dict[str, Any]:
        if machine_id not in self._snapshots:
            await self.refresh_machine(machine_id, broadcast=False)
        pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            snap = self._snapshots.get(machine_id)
            if isinstance(snap, dict) and not snap.get("online"):
                raise HerdrUnavailableError(str(snap.get("error") or f"机器 {machine_id} 暂时离线"))
            raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")

        client = self._client_for(machine_id)
        agent = str(pane.get("agent") or "")
        status = str(pane.get("agent_status") or "unknown")
        sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
        cwd = str(pane.get("cwd") or "")

        transcript_path: str | None = None
        ag = str((sess_info or {}).get("agent") or agent)
        kind = str((sess_info or {}).get("kind") or "id")
        val = str((sess_info or {}).get("value") or "")
        term_title = str(pane.get("terminal_title") or "")
        if val or (ag.lower() in {"agy", "codex", "claude"} and (cwd or pane_id or term_title)):
            ag_low = ag.lower()
            if val:
                cache_key = (machine_id, ag_low, val)
                cached = self._transcript_cache.get(cache_key)
                if cached and (isinstance(client, RemoteHerdrClient) or Path(cached).is_file()):
                    transcript_path = cached
                elif isinstance(client, RemoteHerdrClient):
                    transcript_path = await client.locate_transcript(
                        ag, kind, val, cwd, pane_id=pane_id, terminal_title=term_title
                    )
                else:
                    local_p = locate_local_transcript(ag, kind, val, cwd, pane_id=pane_id, terminal_title=term_title)
                    transcript_path = str(local_p) if local_p else None
                if transcript_path:
                    self._transcript_cache[cache_key] = transcript_path
            else:
                pane_cache_key = (machine_id, ag_low, pane_id)
                now_mono = time.monotonic()
                cached_entry = self._pane_transcript_cache.get(pane_cache_key)
                miss_entry = self._pane_transcript_miss.get(pane_cache_key)
                miss_backoff = 0.0
                if miss_entry and miss_entry[2] == term_title and miss_entry[3] == status:
                    miss_backoff = min(12.0, 2.5 * (2 ** min(miss_entry[1] - 1, 2)))
                if (
                    cached_entry
                    and now_mono - cached_entry[0] < 30.0
                    and (isinstance(client, RemoteHerdrClient) or Path(cached_entry[1]).is_file())
                ):
                    transcript_path = cached_entry[1]
                elif not cached_entry and miss_entry and now_mono - miss_entry[0] < miss_backoff:
                    transcript_path = None
                else:
                    since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                        machine_id, pane_id, ag_low, cwd
                    )
                    if isinstance(client, RemoteHerdrClient):
                        transcript_path = await client.locate_transcript(
                            ag,
                            kind,
                            val,
                            cwd,
                            pane_id=pane_id,
                            terminal_title=term_title,
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                    else:
                        local_p = locate_local_transcript(
                            ag,
                            kind,
                            val,
                            cwd,
                            pane_id=pane_id,
                            terminal_title=term_title,
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                        transcript_path = str(local_p) if local_p else None
                    if transcript_path:
                        self._pane_transcript_cache[pane_cache_key] = (now_mono, transcript_path)
                        self._pane_transcript_miss.pop(pane_cache_key, None)
                    elif cached_entry and (isinstance(client, RemoteHerdrClient) or Path(cached_entry[1]).is_file()):
                        # 已成功绑定的日志不因单次重探失败而被驱逐，避免滚动或标题变化导致中途丢回复
                        transcript_path = cached_entry[1]
                        self._pane_transcript_cache[pane_cache_key] = (now_mono, transcript_path)
                    else:
                        prev_misses = miss_entry[1] if (miss_entry and miss_entry[2] == term_title and miss_entry[3] == status) else 0
                        self._pane_transcript_miss[pane_cache_key] = (now_mono, prev_misses + 1, term_title, status)
                        self._pane_transcript_cache.pop(pane_cache_key, None)
            agent = ag or agent

        items: list[dict[str, Any]] = []
        start_offset = max(0, from_offset)
        next_offset = max(0, from_offset)
        has_older = False
        file_size = 0
        reset_stream = False
        q_key = f"{machine_id}/{pane_id}"
        settings = self._pane_settings.setdefault(q_key, {})

        async def _parse_data(data_bytes: bytes, pending_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            if not data_bytes:
                return []
            local_path_obj = None if isinstance(client, RemoteHerdrClient) else (Path(transcript_path) if transcript_path else None)
            full_map_override: dict[int, dict[str, Any]] | None = None
            if agent.lower() == "agy" and isinstance(client, RemoteHerdrClient) and b"truncated_fields" in data_bytes and transcript_path:
                trunc_steps: list[int] = []
                for raw_ln in data_bytes.splitlines():
                    if b"truncated_fields" not in raw_ln:
                        continue
                    try:
                        obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                        if isinstance(obj, dict) and obj.get("truncated_fields") and isinstance(obj.get("step_index"), int):
                            trunc_steps.append(obj["step_index"])
                    except json.JSONDecodeError:
                        continue
                if trunc_steps:
                    full_map_override = await client.read_agy_full_lines(transcript_path, trunc_steps)
            parsed = parse_transcript_chunk(
                agent,
                data_bytes,
                pending_map,
                local_path_obj,
                settings=settings,
                full_map_override=full_map_override,
            )
            return enrich_items_for_ui(parsed)

        if transcript_path:
            key = f"{machine_id}/{pane_id}:{transcript_path}"
            chat_lock = self._chat_locks.setdefault(q_key, asyncio.Lock())
            use_tail = mode == "tail" or before >= 0
            async with chat_lock:
                if use_tail:
                    # 尾部优先自适应倍增读取（参考 Alma ET.readBefore）：122MB 长会话毫秒级只读尾窗！
                    target_before = before if before >= 0 else -1
                    win = max(256 * 1024, min(2 * 1024 * 1024, limit * 12 * 1024))
                    chosen_sl: dict[str, Any] = {}
                    chosen_items: list[dict[str, Any]] = []
                    temp_pending: dict[str, dict[str, Any]] = {}
                    for _ in range(4):
                        temp_pending = {}
                        sl = await client.read_file_tail(transcript_path, before_offset=target_before, max_bytes=win)
                        chosen_sl = sl
                        chosen_items = await _parse_data(sl.get("data") or b"", temp_pending)
                        if len(chosen_items) >= limit or not sl.get("has_older") or win >= 8 * 1024 * 1024:
                            break
                        win = min(8 * 1024 * 1024, win * 4)
                    if chosen_sl.get("exists") is False:
                        self._pane_transcript_cache.pop((machine_id, agent.lower(), pane_id), None)
                    file_size = int(chosen_sl.get("size") or 0)
                    start_offset = int(chosen_sl.get("start_offset") or 0)
                    next_offset = int(chosen_sl.get("end_offset") or 0)
                    has_older = bool(chosen_sl.get("has_older"))
                    items = chosen_items
                    if before < 0:
                        # 首次尾读完成后把 pending_tools 对齐到文件末尾供后续增量 WS 使用
                        self._pending_tools[key] = temp_pending
                else:
                    if from_offset <= 0:
                        self._pending_tools[key] = {}
                    pending = self._pending_tools.setdefault(key, {})
                    sl = await client.read_file_slice(transcript_path, offset=from_offset, limit=1024 * 1024)
                    if sl.get("exists") is False:
                        self._pane_transcript_cache.pop((machine_id, agent.lower(), pane_id), None)
                    file_size = int(sl.get("size") or 0)
                    if from_offset > file_size:
                        self._pending_tools[key] = {}
                        pending = self._pending_tools[key]
                        sl = await client.read_file_slice(transcript_path, offset=0, limit=1024 * 1024)
                        file_size = int(sl.get("size") or 0)
                        reset_stream = True
                    start_offset = 0 if reset_stream else max(0, from_offset)
                    next_offset = int(sl.get("offset") or 0)
                    has_older = False
                    items = await _parse_data(sl.get("data") or b"", pending)

        # 读接口不直接 pop 队列，仅在空闲时触发单实例锁内排空
        if status in ("idle", "done") and (
            q_key in self._pending_model_switches or q_key in self._pending_permission_switches
        ):
            self._schedule_pending_drain(machine_id, pane_id)

        approval: dict[str, Any] | None = None
        if status == "blocked" or (not transcript_path and status != "working"):
            now_probe = time.monotonic()
            cached_probe = self._approval_probe_ts.get(q_key)
            if status != "blocked" and cached_probe and now_probe - cached_probe[0] < 4.0:
                approval = cached_probe[1]
            else:
                try:
                    vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                    vis_text = str((vis.get("read") or {}).get("text") or "")
                    approval = parse_blocked_screen(vis_text)
                    if not approval and status == "blocked" and vis_text.strip():
                        # 防止 herdr 守护进程因 Codex 底部 warning/运行状态误报 blocked 而伪造无法解除的假确认卡
                        screen_state = classify_visible_screen(vis_text)
                        if screen_state == "working":
                            status = "working"
                            self._patch_snapshot_pane_status(machine_id, pane_id, "working")
                        elif screen_state == "idle":
                            status = "idle"
                            self._patch_snapshot_pane_status(machine_id, pane_id, "idle")
                            queued = self._queued_prompts.pop(q_key, None)
                            if queued:
                                q_text, q_imgs, q_agent = queued
                                asyncio.create_task(
                                    self.send_prompt(machine_id, pane_id, q_text, image_paths=q_imgs, agent_name=q_agent)
                                )
                        else:
                            approval = raw_fallback_prompt(vis_text)
                    self._approval_probe_ts[q_key] = (now_probe, approval)
                except HerdrError:
                    approval = None

        pending_sw = self._pending_model_switches.get(q_key)
        pending_perm = self._pending_permission_switches.get(q_key)
        return {
            "pane": pane,
            "agent": agent,
            "status": status,
            "transcript_path": transcript_path,
            "offset": next_offset,
            "start_offset": start_offset,
            "end_offset": next_offset,
            "has_older": has_older,
            "size": file_size,
            "reset": reset_stream,
            "items": items,
            "approval": approval,
            "settings": dict(settings),
            "pending_model": {"model": pending_sw[0], "effort": pending_sw[1]} if pending_sw else None,
            "pending_permission": pending_perm,
        }

    async def answer_blocked(
        self,
        machine_id: str,
        pane_id: str,
        *,
        option: int | None = None,
        options: list[int] | None = None,
        text: str | None = None,
        cancel: bool = False,
        expected_fingerprint: str = "",
    ) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
            vis_text = str((vis.get("read") or {}).get("text") or "")
            prompt = parse_blocked_screen(vis_text)
            if not prompt:
                screen_state = classify_visible_screen(vis_text)
                if screen_state in ("working", "idle"):
                    self._patch_snapshot_pane_status(machine_id, pane_id, screen_state)
                    await self.refresh_machine(machine_id)
                    return {"ok": True, "resolved": screen_state}
                if expected_fingerprint:
                    raw_fp = raw_fallback_prompt(vis_text).get("fingerprint") if vis_text.strip() else ""
                    if raw_fp != expected_fingerprint:
                        raise HerdrError("stale_prompt", "屏幕上的确认内容已变化，请刷新后再确认")
                fallback_opt = option if option is not None else (options[0] if options and len(options) == 1 else None)
                if cancel or fallback_opt == 2:
                    steps: list[dict[str, Any]] = [{"keys": ["esc"]}]
                elif fallback_opt == 1:
                    steps = [{"keys": ["enter"]}]
                elif text and fallback_opt is None and (self._find_pane_meta(machine_id, pane_id) or {}).get("agent_status") == "blocked":
                    steps = [{"text": text}, {"keys": ["enter"]}]
                else:
                    raise HerdrError("no_prompt", "当前屏幕未检测到等待确认的选项")
            else:
                if expected_fingerprint and prompt.get("fingerprint") != expected_fingerprint:
                    raise HerdrError("stale_prompt", "屏幕上的确认内容已变化，请刷新后再确认")
                if option is None and options is None and text:
                    custom = [o["number"] for o in prompt["options"] if o.get("allows_text")]
                    if len(custom) == 1:
                        option = custom[0]
                try:
                    steps = build_answer_steps(prompt, option=option, options=options, text=text, cancel=cancel)
                except ValueError as exc:
                    raise HerdrError("bad_answer", str(exc)) from exc

            for step in steps:
                if step.get("keys"):
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": step["keys"]}, timeout=5.0)
                elif "text" in step:
                    await client.call("pane.send_text", {"pane_id": pane_id, "text": step["text"]}, timeout=5.0)
                await asyncio.sleep(0.12)

            self._mark_pane_acknowledged(q_key)
            if cancel:
                self._queued_prompts.pop(q_key, None)
            elif q_key in self._queued_prompts:
                await asyncio.sleep(1.8)
                try:
                    vis2 = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                    still_blocked = bool(parse_blocked_screen(str((vis2.get("read") or {}).get("text") or "")))
                except HerdrError:
                    still_blocked = True
                if not still_blocked:
                    queued = self._queued_prompts.pop(q_key, None)
                    if queued:
                        q_prompt, q_imgs, q_agent_name = queued
                        await self._send_prompt(machine_id, pane_id, q_prompt, q_imgs, q_agent_name)
            await self.refresh_machine(machine_id)
            return {"ok": True}

    async def send_keys(self, machine_id: str, pane_id: str, keys: list[str]) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            res = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": keys}, timeout=5.0)
            await self._refresh_after_input(machine_id)
            return res

    async def visible_approval(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        res = await self._client_for(machine_id).call(
            "pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0,
        )
        text = str((res.get("read") or {}).get("text") or "")
        return parse_blocked_screen(text) or raw_fallback_prompt(text)

    async def read_screen(self, machine_id: str, pane_id: str, lines: int = 120, fmt: str = "text") -> dict[str, Any]:
        client = self._client_for(machine_id)
        use_fmt = "ansi" if fmt == "ansi" else "text"
        res = await client.call(
            "pane.read",
            {"pane_id": pane_id, "source": "recent_unwrapped", "lines": lines, "format": use_fmt},
            timeout=5.0,
        )
        read = res.get("read") if isinstance(res.get("read"), dict) else {}
        return {
            "text": str((read or {}).get("text") or ""),
            "format": use_fmt,
            "revision": int((read or {}).get("revision") or 0),
            "truncated": bool((read or {}).get("truncated")),
        }

    async def create_shell_pane(
        self, machine_id: str, workspace_id: str = "", cwd: str = "", label: str = ""
    ) -> dict[str, Any]:
        """在指定机器与工作区新建纯 Shell 终端窗格（不启动 Agent），供右侧多终端工作台使用。"""
        client = self._client_for(machine_id)
        await client.ensure_server()
        ws_id = workspace_id.strip()
        target_cwd = cwd.strip()
        tab_label = label.strip() or "终端"
        if ws_id:
            params: dict[str, Any] = {"workspace_id": ws_id, "label": tab_label}
            if target_cwd:
                params["cwd"] = target_cwd
            res = await client.call("tab.create", params, timeout=12.0)
            pane_id = str((res.get("root_pane") or {}).get("pane_id") or "")
        else:
            params = {"cwd": target_cwd or "~", "label": tab_label}
            res = await client.call("workspace.create", params, timeout=12.0)
            ws_id = str((res.get("workspace") or {}).get("workspace_id") or "")
            pane_id = str((res.get("root_pane") or {}).get("pane_id") or "")
        if not pane_id:
            raise HerdrError("create_failed", "未能获取新建终端窗格 ID")
        await self.refresh_machine(machine_id)
        return {"machine_id": machine_id, "workspace_id": ws_id, "pane_id": pane_id, "title": tab_label}

    async def send_terminal_input(
        self, machine_id: str, pane_id: str, text: str = "", *, enter: bool = True
    ) -> dict[str, Any]:
        """向本机或远端终端窗格发送原始文本与可选回车，与审批/重启共用窗格串行锁防串线。"""
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                await self.refresh_machine(machine_id, broadcast=False)
                pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到终端窗格 {machine_id}/{pane_id}")
            client = self._client_for(machine_id)
            text_sent = False
            if text:
                await client.call("pane.send_text", {"pane_id": pane_id, "text": text}, timeout=8.0)
                text_sent = True
                if enter:
                    await asyncio.sleep(0.06)
            if enter:
                try:
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=8.0)
                except HerdrError as exc:
                    if text_sent:
                        raise HerdrError("partial_send", f"文本已提交但回车发送失败：{exc}") from exc
                    raise
            return {"ok": True}

    async def close_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            res = await client.call("pane.close", {"pane_id": pane_id}, timeout=8.0)
        self._cleanup_pane_state(q_key)
        await self.refresh_machine(machine_id)
        return res

    async def list_dirs(self, machine_id: str, path: str = "") -> dict[str, Any]:
        raw = await self._client_for(machine_id).list_dirs(path)
        cur = str(raw.get("path") or path or "/")
        raw_entries = raw.get("entries")
        entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
        dirs = [str(e["name"]) for e in entries if isinstance(e, dict) and e.get("name")]
        parent = str(raw.get("parent") or (str(Path(cur).parent) if cur and cur != "/" else "/"))
        return {
            "path": cur,
            "parent": parent,
            "home": str(raw.get("home") or ""),
            "is_git_repo": bool(raw.get("is_git_repo", False)),
            "git_branch": str(raw.get("git_branch") or ""),
            "dirs": dirs,
            "entries": entries,
            "recent": list(self._ui_state["recent_dirs"].get(machine_id) or []),
        }

    async def list_commands(self, machine_id: str, agent: str, cwd: str = "", kind: str = "slash") -> dict[str, Any]:
        mid = machine_id.strip() or "local"
        ag = agent.strip().lower()
        k = kind.strip().lower() or "slash"
        norm_cwd = cwd.strip()
        cache_key = (mid, ag, norm_cwd, k)
        now = time.monotonic()
        cached = self._cmd_cache.get(cache_key)
        if cached and now - cached[0] < 30.0:
            return {"commands": cached[1]}
        try:
            client = self._client_for(mid)
            if isinstance(client, RemoteHerdrClient) and client.is_circuit_open():
                raise HerdrUnavailableError("machine circuit open")
            cmds = await client.list_commands(ag, cwd=norm_cwd, kind=k)
        except HerdrError:
            # 远端离线时仅保留内置斜杠命令，避免泄漏容器本地的无关技能目录。
            cmds = [c for c in discover_commands(ag, "", k) if c.get("source") in ("builtin", "workflow")]
            return {"commands": cmds}
        if len(self._cmd_cache) > 256:
            self._cmd_cache.clear()
        self._cmd_cache[cache_key] = (now, cmds)
        return {"commands": cmds}

    async def _validate_workspace_cwd(self, machine_id: str, cwd: str) -> str:
        """校验请求的 cwd 归属于目标机器当前已知的 Herdr 项目/工作区根目录，拒绝任意路径探查。"""
        cfg = self.registry.get(machine_id)
        raw = (cwd or "").strip()
        if not raw:
            raise HerdrError("bad_request", "缺少工作区路径 cwd")
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict) or not snap.get("online"):
            snap = await self.refresh_machine(machine_id, broadcast=False)
        allowed_roots: list[str] = []
        for proj in snap.get("projects") or []:
            pcwd = str(proj.get("cwd") or "").strip()
            if pcwd:
                allowed_roots.append(pcwd)
            for sess in proj.get("sessions") or []:
                scwd = str(sess.get("cwd") or "").strip()
                if scwd:
                    allowed_roots.append(scwd)
        for rdir in self._ui_state.get("recent_dirs", {}).get(machine_id) or []:
            if isinstance(rdir, str) and rdir.strip():
                allowed_roots.append(rdir.strip())

        if cfg and cfg.transport == "windows_host":
            if not re.match(r"^[A-Za-z]:[\\/]", raw):
                raise HerdrError("bad_request", "Windows 工作区需要盘符绝对路径")
            req_win = ntpath.normpath(raw)
            req_ci = ntpath.normcase(req_win)
            for root_str in allowed_roots:
                if not re.match(r"^[A-Za-z]:[\\/]", root_str):
                    continue
                root_ci = ntpath.normcase(ntpath.normpath(root_str))
                if req_ci == root_ci or req_ci.startswith(root_ci.rstrip("\\") + "\\"):
                    return req_win
        elif self._uses_local_fs(machine_id):
            req_path = Path(raw).expanduser().resolve()
            for root_str in allowed_roots:
                try:
                    root_path = Path(root_str).expanduser().resolve()
                except OSError:
                    continue
                if req_path == root_path or root_path in req_path.parents:
                    return str(req_path)
        else:
            req_norm = posixpath.normpath(raw)
            for root_str in allowed_roots:
                root_norm = posixpath.normpath(root_str)
                if req_norm == root_norm or req_norm.startswith(root_norm.rstrip("/") + "/"):
                    return req_norm
        raise HerdrError("forbidden", "拒绝访问未在当前机器 Herdr 工作区中登记的目录")

    async def list_files(self, machine_id: str, cwd: str, query: str = "") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        client = self._client_for(machine_id)
        return {"files": await client.list_files(safe_cwd, query=query, limit=50)}

    async def browse_workspace(
        self, machine_id: str, cwd: str, rel_dir: str = "", *, show_hidden: bool = False
    ) -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).browse_workspace(safe_cwd, rel_dir, show_hidden=show_hidden)

    async def read_workspace_file(
        self, machine_id: str, cwd: str, rel_path: str, *, max_bytes: int = 262_144, commit: str = ""
    ) -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).read_workspace_file(safe_cwd, rel_path, max_bytes=max_bytes, commit=commit)

    async def read_workspace_binary(self, machine_id: str, cwd: str, rel_path: str) -> tuple[bytes, str]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).read_workspace_binary(safe_cwd, rel_path)

    async def git_status(self, machine_id: str, cwd: str, scope: str = "wt") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).git_status(safe_cwd, scope=scope)

    async def git_diff(self, machine_id: str, cwd: str, path: str = "", commit: str = "") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).git_diff(safe_cwd, path=path, commit=commit)

    def set_pin(self, machine_id: str, pane_id: str, pinned: bool) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        pins: list[str] = list(self._ui_state["pins"])
        if pinned and key not in pins:
            pins.insert(0, key)
        elif not pinned and key in pins:
            pins.remove(key)
        self._ui_state["pins"] = pins
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "pinned": pinned}

    def ack_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        self._mark_pane_acknowledged(key)
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "unread_done": False}

    def set_mute(self, machine_id: str, pane_id: str, muted: bool) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        mutes: list[str] = list(self._ui_state["mutes"])
        if muted and key not in mutes:
            mutes.append(key)
        elif not muted and key in mutes:
            mutes.remove(key)
        self._ui_state["mutes"] = mutes
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "muted": muted}

    def rename_session(self, machine_id: str, pane_id: str, title: str) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        clean = title.strip()[:120]
        if clean:
            self._ui_state["renames"][key] = clean
        else:
            self._ui_state["renames"].pop(key, None)
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "title": clean}

    def archive_session(self, machine_id: str, pane_id: str, archived: bool, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        if archived:
            self._unread_done.pop(key, None)
            pane = self._find_pane_meta(machine_id, pane_id) or {}
            self._ui_state["archived"][key] = {
                "machine_id": machine_id,
                "pane_id": pane_id,
                "title": str((meta or {}).get("title") or self._ui_state["renames"].get(key) or pane.get("title") or pane_id),
                "agent": str((meta or {}).get("agent") or pane.get("agent") or ""),
                "cwd": str((meta or {}).get("cwd") or pane.get("cwd") or ""),
                "archived_at_ms": int(time.time() * 1000),
            }
        else:
            self._ui_state["archived"].pop(key, None)
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "archived": archived, "archived_count": len(self._ui_state["archived"])}

    def list_archived(self) -> dict[str, Any]:
        rows = sorted(
            self._ui_state["archived"].values(),
            key=lambda x: int(x.get("archived_at_ms") or 0),
            reverse=True,
        )
        return {"archived": rows, "items": rows}

    async def restart_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        """原位无损重启 Agent（锁内确认旧进程退出后再以原会话 ID 续接）。"""
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower() or "codex"
            sess_val = await self._resolve_pane_session_id(machine_id, pane_id, pane, runner)
            if not sess_val:
                raise HerdrError("conflict", "当前会话尚无落盘会话 ID，已取消原位重启以避免丢失上下文")
            cur = await self._resolve_effective_settings(machine_id, pane_id, pane, runner)

            exited = await self._stop_pane_agent_and_wait(client, pane_id)
            if not exited:
                raise HerdrError("conflict", "旧 Agent 进程未在限定时间内退出，已取消原位重启")

            mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
            args = self._build_resume_args(
                runner,
                sess_val,
                model=cur["model"],
                effort=cur["effort"],
                permission=cur["permission"],
                mcp_script_path=mcp_script,
            )
            agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name(runner))
            await client.call(
                "agent.start",
                {"name": agent_name, "kind": runner, "pane_id": pane_id, "args": args, "timeout_ms": 45_000},
                timeout=50.0,
            )
            self._update_pane_settings(q_key, cur, terminal_id=str(pane.get("terminal_id") or ""))
            await self.refresh_machine(machine_id)
            return {"ok": True, "pane_id": pane_id, "resumed": bool(sess_val)}

    async def compact_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        return await self.send_prompt(machine_id, pane_id, "/compact")

    async def set_permission_mode(
        self, machine_id: str, pane_id: str, mode: str, *, queue_if_busy: bool = True
    ) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower() or "codex"
            try:
                clean = normalize_permission_mode(runner, mode, strict=True)
            except ValueError as exc:
                raise HerdrError("bad_request", str(exc)) from exc

            status = str(pane.get("agent_status") or "")
            if status in ("working", "blocked"):
                if queue_if_busy:
                    self._pending_permission_switches[q_key] = clean
                    self._broadcast({"type": "permission_queued", "machine_id": machine_id, "pane_id": pane_id, "permission": clean})
                    return {"ok": True, "permission": clean, "queued": True, "applied": False, "effective": "queued"}
                raise HerdrError("model_switch_unavailable", "请等当前回复结束后再切换审批模式")

            cur = await self._resolve_effective_settings(machine_id, pane_id, pane, runner)
            sess_val = await self._resolve_pane_session_id(machine_id, pane_id, pane, runner)

            if runner not in {"agy", "claude", "codex", "opencode"} or not sess_val:
                # 无法原位重启时不伪造已生效状态，保留当前真实有效模式
                self._pending_permission_switches.pop(q_key, None)
                return {
                    "ok": True,
                    "permission": cur["permission"],
                    "requested_permission": clean,
                    "queued": False,
                    "applied": False,
                    "effective": "unavailable",
                    "note": "当前会话尚无落盘会话 ID，无法原位重启切换权限模式；请先发送一轮对话或新建会话",
                }

            client = self._client_for(machine_id)
            exited = await self._stop_pane_agent_and_wait(client, pane_id)
            if not exited:
                raise HerdrError("conflict", "旧 Agent 进程未在限定时间内退出，审批模式未切换")

            mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
            args = self._build_resume_args(
                runner,
                sess_val,
                model=cur["model"],
                effort=cur["effort"],
                permission=clean,
                mcp_script_path=mcp_script,
            )
            agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name(runner))
            await client.call(
                "agent.start",
                {"name": agent_name, "kind": runner, "pane_id": pane_id, "args": args, "timeout_ms": 45_000},
                timeout=50.0,
            )
            # 仅在新进程成功启动后提交新模式，失败时保持原有显示状态不变
            self._pending_permission_switches.pop(q_key, None)
            self._update_pane_settings(q_key, {
                "model": cur["model"],
                "effort": cur["effort"],
                "permission": clean,
            }, terminal_id=str(pane.get("terminal_id") or ""))
            await self.refresh_machine(machine_id)
            self._broadcast({
                "type": "permission_changed",
                "machine_id": machine_id,
                "pane_id": pane_id,
                "permission": clean,
                "applied": True,
            })
            return {
                "ok": True,
                "permission": clean,
                "queued": False,
                "applied": True,
                "effective": "live",
            }

    async def search_sessions(self, query: str) -> dict[str, Any]:
        """跨机器标题 + Transcript 尾窗正文全文搜索，返回命中片段（经机器桥兼容 host-bridge / SSH / Windows）。"""
        q = query.strip()
        if not q:
            return {"hits": []}
        q_low = q.lower()
        snap = await self.fleet_snapshot(refresh=False)

        # 按在线机器归集待检索正文窗格，并发通过各自客户端/轻桥检索。
        machine_items: dict[str, list[dict[str, Any]]] = {}
        rows: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool]] = []
        for m in snap.get("machines", []):
            mid = str(m.get("id") or "")
            online = bool(m.get("online"))
            for proj in m.get("projects", []):
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions", []):
                    pid = str(sess.get("pane_id") or "")
                    title = str(sess.get("title") or "")
                    title_hit = q_low in title.lower() or q_low in str(proj.get("label") or "").lower()
                    rows.append((m, proj, sess, title_hit))
                    if online and sess.get("agent") and pid:
                        agent_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        ag = str(sess.get("agent") or "")
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(mid, pid, ag, sess_cwd)
                        machine_items.setdefault(mid, []).append({
                            "pane_id": pid,
                            "agent": ag,
                            "kind": str((agent_sess or {}).get("kind") or ""),
                            "value": str((agent_sess or {}).get("value") or ""),
                            "cwd": sess_cwd,
                            "terminal_title": str(sess.get("terminal_title") or ""),
                            "since_ms": since_ms,
                            "excluded_ids": sorted(excluded_ids),
                            "has_cwd_rival": has_cwd_rival,
                        })

        async def _search_machine(mid: str, items: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
            try:
                client = self._client_for(mid)
                if isinstance(client, RemoteHerdrClient) and client.is_circuit_open():
                    return mid, {}
                return mid, await client.search_transcripts(q, items)
            except HerdrError:
                return mid, {}

        snippets_by_machine: dict[str, dict[str, str]] = {}
        if machine_items:
            results = await asyncio.gather(*(_search_machine(mid, items) for mid, items in machine_items.items()))
            snippets_by_machine = dict(results)

        hits: list[dict[str, Any]] = []
        for m, proj, sess, title_hit in rows:
            mid = str(m.get("id") or "")
            pid = str(sess.get("pane_id") or "")
            title = str(sess.get("title") or "")
            snippet = snippets_by_machine.get(mid, {}).get(pid, "")
            if title_hit or snippet:
                hits.append({
                    "key": f"{mid}/{pid}",
                    "machine_id": mid,
                    "machine_label": str(m.get("label") or mid),
                    "workspace_id": str(proj.get("workspace_id") or ""),
                    "project_label": str(proj.get("label") or ""),
                    "pane_id": pid,
                    "title": title or str(sess.get("agent") or pid),
                    "agent": str(sess.get("agent") or ""),
                    "title_hit": title_hit,
                    "snippet": snippet,
                    "match_field": "title" if title_hit else "content",
                })
        return {"hits": hits}

    async def list_prs(self, machine_id: str, cwd: str) -> dict[str, Any]:
        """轻量探测目标机器当前 git 仓库的开放 PR 及 CI 状态（经机器桥执行，60s 缓存）。"""
        mid = machine_id.strip() or "local"
        norm_cwd = cwd.strip()
        if not norm_cwd:
            return {"prs": []}
        key = f"{mid}:{norm_cwd}"
        now = time.monotonic()
        cached = self._pr_cache.get(key)
        if cached and now - cached[0] < 60.0:
            return {"prs": cached[1]}
        try:
            client = self._client_for(mid)
            if isinstance(client, RemoteHerdrClient) and client.is_circuit_open():
                return {"prs": []}
            prs = await client.list_prs(norm_cwd)
            self._pr_cache[key] = (now, prs)
            return {"prs": prs}
        except Exception:
            logger.debug("PR lookup failed", exc_info=True)
            self._pr_cache[key] = (now - 45.0, [])
            return {"prs": []}

    async def mkdir(self, machine_id: str, parent: str, name: str) -> dict[str, Any]:
        return await self._client_for(machine_id).mkdir(parent, name)

    async def upload_image(self, machine_id: str, filename: str, data: bytes) -> dict[str, Any]:
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise HerdrError("bad_request", "图片为空或超过 20 MB 上限")
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HerdrError("unsupported_media_type", f"仅支持图片格式: {', '.join(sorted(ALLOWED_IMAGE_EXTS))}")
        client = self._client_for(machine_id)
        saved = await client.write_upload(self.upload_root, filename, data)
        return {"path": saved, "machine_id": machine_id, "bytes": len(data)}

    async def read_image(self, machine_id: str, path: str) -> tuple[bytes, str]:
        ext = Path(path).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HerdrError("forbidden", "仅允许读取图片文件")
        media = mimetypes.guess_type(path)[0] or "application/octet-stream"
        client = self._client_for(machine_id)
        if isinstance(client, RemoteHerdrClient):
            return await client.read_image(path), media
        target = Path(path).expanduser().resolve()
        allowed_roots = (Path.home().resolve(), self.data_root.resolve(), Path("/tmp").resolve())
        if not any(str(target).startswith(str(root) + "/") for root in allowed_roots):
            raise HerdrError("forbidden", "拒绝读取允许目录之外的图片")
        if not target.is_file() or target.stat().st_size > MAX_UPLOAD_BYTES:
            raise HerdrError("not_found", "图片不存在或过大")
        raw = target.read_bytes()
        if not is_valid_image_bytes(raw):
            raise HerdrError("forbidden", "文件内容不是有效图片")
        return raw, media

    async def _background_sync_mcp_assets(self, machine_id: str) -> None:
        try:
            await self.ensure_machine_mcp_assets(machine_id)
        except Exception:
            logger.debug("Background MCP sync failed", exc_info=True)
        finally:
            self._mcp_sync_tasks.pop(machine_id, None)

    async def ensure_machine_mcp_assets(self, machine_id: str, *, register_mcp: bool = True) -> str:
        """幂等向本机或 SSH 远端同步 mcp-server.py、受管 Skill 及 Agy/Codex MCP 配置。"""
        cfg = self.registry.get(machine_id)
        if cfg and cfg.transport == "windows_host":
            return ""
        cached = self._mcp_script_by_machine.get(machine_id)
        if cached:
            return cached
        skill_dir = self._visual_renderer.skill_dir() if self._visual_renderer is not None else None
        skills = build_managed_skills(skill_dir)
        try:
            client = self._client_for(machine_id)
            if isinstance(client, RemoteHerdrClient):
                res = await asyncio.wait_for(
                    client.sync_agent_assets(
                        MCP_SERVER_SCRIPT,
                        skills,
                        register_mcp=register_mcp,
                        marker=MANAGED_SKILL_MARKER,
                    ),
                    timeout=15.0,
                )
            else:
                res = await asyncio.to_thread(sync_local_agent_assets, skills, register_mcp=register_mcp)
            script_path = str(res.get("script_path") or "")
            if script_path:
                self._mcp_script_by_machine[machine_id] = script_path
            return script_path
        except Exception:
            logger.debug("MCP asset sync failed", exc_info=True)
            if machine_id == "local":
                return str(default_mcp_script())
            return ""

    def _save_visual(self, *, machine_id: str, pane_id: str, title: str, summary: str, document: str) -> dict[str, Any]:
        """将通过预检的自包含 HTML 原子落盘为不可变记录（仅追加，不原位覆盖）。"""
        vid = secrets.token_hex(8)
        self.visuals_root.mkdir(parents=True, exist_ok=True)
        html_path = self.visuals_root / f"{vid}.html"
        meta_path = self.visuals_root / f"{vid}.json"
        meta = {
            "id": vid,
            "title": title,
            "summary": summary,
            "machine_id": machine_id,
            "pane_id": pane_id,
            "created_at": datetime.now(UTC).isoformat(),
            "size_bytes": len(document.encode("utf-8")),
        }
        tmp_html = html_path.with_suffix(".html.tmp")
        tmp_html.write_text(document, encoding="utf-8")
        tmp_html.replace(html_path)
        tmp_meta = meta_path.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_meta.replace(meta_path)
        return meta

    def read_visual(self, visual_id: str) -> dict[str, Any]:
        vid = visual_id.strip().lower()
        if not _VISUAL_ID_RE.match(vid):
            raise HerdrError("bad_request", "无效的可视化 ID")
        html_path = self.visuals_root / f"{vid}.html"
        meta_path = self.visuals_root / f"{vid}.json"
        if not html_path.is_file():
            raise HerdrError("not_found", f"可视化文档不存在: {vid}")
        meta: dict[str, Any] = {"id": vid, "title": "交互图", "summary": ""}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        meta["html"] = html_path.read_text(encoding="utf-8", errors="replace")
        return meta

    async def publish_workspace_html_to_design(
        self,
        machine_id: str,
        pane_id: str,
        cwd: str,
        rel_path: str,
        *,
        title: str = "",
        import_layers: bool = False,
    ) -> dict[str, Any]:
        """将工作区（本机或 SSH 远端）的 HTML 文件发布到该窗格对应的 Design 画布。"""
        bridge = self._design_bridge
        if bridge is None:
            raise HerdrError("bad_request", "Design 插件未启用，无法发布到设计工作台")
        file_res = await self.read_workspace_file(machine_id, cwd, rel_path, max_bytes=2 * 1024 * 1024)
        if file_res.get("is_binary"):
            raise HerdrError("bad_request", "目标文件不是文本 HTML")
        if file_res.get("truncated"):
            raise HerdrError("too_large", "HTML 文件超出读取上限且已被截断，请缩小体积或由 Agent 调用 design_show_html 发布")
        html = str(file_res.get("text") or "")
        if not html.strip():
            raise HerdrError("bad_request", "HTML 文件为空")
        design_session = herdr_design_session_id(machine_id, pane_id)
        turn_id = f"herdr:{secrets.token_hex(6)}"
        res = await bridge.publish_html(
            design_session,
            turn_id,
            source=str(file_res.get("path") or rel_path),
            title=title.strip() or Path(rel_path).stem,
            html=html,
            import_layers=import_layers,
        )
        if not res.get("ok"):
            raise HerdrError("bad_request", str(res.get("error") or "发布网页预览失败"))
        return {"session": design_session, **res}

    async def handle_mcp_rpc(self, machine_id: str, op: str, params: dict[str, Any]) -> dict[str, Any]:
        """处理来自本机或 SSH 远端 mcp-server.py 的工具清单与工具调用。"""
        if op == "mcp_list":
            tools: list[dict[str, Any]] = []
            if self._visual_renderer is not None:
                tools.append(
                    {
                        "name": "render_visual",
                        "description": (
                            "在当前 Akashic Herdr 会话中直接渲染可交互图表、架构图、流程图或参数模拟。"
                            "支持内联 style/script、SVG、Canvas、window.ak 图表库与纸张主题 token；"
                            "交互按钮可调用 window.sendPrompt('...') 向当前会话继续提问。"
                        ),
                        "inputSchema": self._visual_renderer.schema(),
                    }
                )
            if self._design_bridge is not None:
                for spec in self._design_bridge.tool_specs():
                    tools.append(
                        {
                            "name": spec.name,
                            "description": spec.description,
                            "inputSchema": dict(spec.parameters),
                        }
                    )
            return {"tools": tools}

        if op != "mcp_call":
            raise HerdrError("bad_request", f"未知 MCP 操作: {op}")

        name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        args: dict[str, Any] = dict(raw_args) if isinstance(raw_args, dict) else {}
        pane_id = str(params.get("pane_id") or "").strip()
        # 始终由服务端基于已认证的 machine_id 与 pane_id 派生 Design 会话，不接受调用方任意指定跨会话 ID。
        design_session = herdr_design_session_id(machine_id, pane_id)
        turn_id = f"herdr:{secrets.token_hex(6)}"

        if name == "render_visual":
            renderer = self._visual_renderer
            if renderer is None:
                return {"content": [{"type": "text", "text": "Visuals 插件未启用"}], "isError": True}
            rendered = await renderer.render(
                title=str(args.get("title") or ""),
                summary=str(args.get("summary") or ""),
                html=str(args.get("html") or ""),
                draft=bool(args.get("draft", False)),
            )
            if not rendered.ok:
                return {"content": [{"type": "text", "text": rendered.error or "可视化渲染失败"}], "isError": True}
            content: list[dict[str, Any]] = []
            if rendered.draft:
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"### 草稿：{rendered.title}\n\n草稿没有展示给用户。附图是 720px 宽的渲染截图；"
                            "检查后改好省略 draft 即可正式发布到会话流中。"
                        ),
                    }
                )
            else:
                meta = await asyncio.to_thread(
                    self._save_visual,
                    machine_id=machine_id,
                    pane_id=pane_id,
                    title=rendered.title,
                    summary=rendered.summary,
                    document=rendered.document,
                )
                vid = str(meta["id"])
                self._broadcast(
                    {
                        "type": "visual_published",
                        "machine_id": machine_id,
                        "pane_id": pane_id,
                        "visual": meta,
                    }
                )
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"### {rendered.title}\n\n{rendered.summary}\n\n"
                            f"[akashic-visual:{vid}]\n\n"
                            "交互图已显示在当前 Herdr 会话中，正文不要复述图里已有的数字和标签，只补充图外的含义。"
                            "不要为改善外观再次发布，否则用户会看到两张图。"
                        ),
                    }
                )
            if rendered.screenshot:
                content.append(
                    {
                        "type": "image",
                        "data": base64.b64encode(rendered.screenshot).decode("ascii"),
                        "mimeType": "image/png",
                    }
                )
            return {"content": content, "isError": False}

        if name == "design_show_html":
            bridge = self._design_bridge
            if bridge is None:
                return {"content": [{"type": "text", "text": "Design 插件未启用"}], "isError": True}
            html_content = str(args.get("_html_content") or "")
            source_path = str(args.get("_source_path") or args.get("path") or "preview.html")
            title = str(args.get("_resolved_title") or args.get("title") or Path(source_path).stem)
            import_layers = bool(args.get("import_layers", False))
            if not html_content:
                raw_path = str(args.get("path") or "").strip()
                if not raw_path:
                    return {"content": [{"type": "text", "text": "缺少 path 或 HTML 内容"}], "isError": True}
                cwd = str(params.get("cwd") or "")
                try:
                    file_res = await self.read_workspace_file(machine_id, cwd, raw_path, max_bytes=2 * 1024 * 1024)
                    html_content = str(file_res.get("text") or "")
                except Exception as exc:
                    logger.debug("Herdr HTML read failed", exc_info=True)
                    return {"content": [{"type": "text", "text": f"读取 HTML 失败：{exc}"}], "isError": True}
            res = await bridge.publish_html(
                design_session,
                turn_id,
                source=source_path,
                title=title,
                html=html_content,
                import_layers=import_layers,
            )
            if not res.get("ok"):
                return {"content": [{"type": "text", "text": str(res.get("error") or "发布网页预览失败")}], "isError": True}
            document = res.get("document")
            doc = document if isinstance(document, dict) else {}
            doc_id = str(doc.get("id") or "")
            doc_name = str(doc.get("name") or title)
            view = str(res.get("view") or "preview")
            created = bool(res.get("created"))
            lines = [
                f"已{'发布' if created else '更新'}“{doc_name}”（{source_path}，文档 {doc_id}）。",
                str(res.get("note") or "用户的右侧“设计”标签里可以查看预览。"),
                f"[akashic-design:{design_session}:{doc_id}:{view}]",
            ]
            inlined = args.get("_inlined")
            missing = args.get("_missing")
            if isinstance(inlined, list) and inlined:
                lines.append("已内联：" + "、".join(dict.fromkeys(str(x) for x in inlined)))
            if isinstance(missing, list) and missing:
                lines.append("没找到、保留原引用：" + "、".join(dict.fromkeys(str(x) for x in missing)))
            return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": False}

        if name.startswith("design_"):
            bridge = self._design_bridge
            if bridge is None:
                return {"content": [{"type": "text", "text": "Design 插件未启用"}], "isError": True}
            res = await bridge.call_tool(design_session, turn_id, name, args)
            if res.get("ok") is not True:
                return {"content": [{"type": "text", "text": str(res.get("error") or "设计工具执行失败")}], "isError": True}
            text = json.dumps(res.get("result"), ensure_ascii=False)
            if len(text) > _MAX_DESIGN_RESULT_CHARS:
                text = text[:_MAX_DESIGN_RESULT_CHARS] + f"…（结果共 {len(text)} 字符，已截断；请缩小查询范围）"
            return {"content": [{"type": "text", "text": text}], "isError": False}

        return {"content": [{"type": "text", "text": f"未知工具：{name}"}], "isError": True}
