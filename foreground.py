"""从 Herdr 返回的前台进程恢复续接线索。这个文件也随轻桥在目标机器执行。"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, cast


def codex_subagent_rollout(path: Path) -> bool:
    """自动发现只跟随主线程。0.180 的子任务与主线程共用同一进程和目录。"""
    try:
        with path.open("rb") as stream:
            head = stream.readline(128 * 1024)
        if b'"subagent"' not in head:
            return False
        parsed = json.loads(head)
        if not isinstance(parsed, dict):
            return False
        row = cast(dict[str, Any], parsed)
        if row.get("type") != "session_meta" or not isinstance(row.get("payload"), dict):
            return False
        meta: dict[str, Any] = row["payload"]
        source = meta.get("source")
        return meta.get("thread_source") == "subagent" or (isinstance(source, dict) and "subagent" in source)
    except (OSError, ValueError, RecursionError):
        return True


def codex_active_rollout(paths: set[str]) -> str | None:
    """原位 /fork 仍持有所有祖先的 fd。只接受一条可核对、父日志未越过分叉点的链。"""
    if len(paths) <= 1:
        return next(iter(paths), None)
    records: dict[str, tuple[str, dict[str, Any]]] = {}
    try:
        for path in paths:
            with Path(path).open("rb") as stream:
                row = json.loads(stream.readline(128 * 1024))
            if not isinstance(row, dict):
                return None
            entry = cast(dict[str, Any], row)
            if entry.get("type") != "session_meta" or not isinstance(entry.get("payload"), dict):
                return None
            meta: dict[str, Any] = entry["payload"]
            key = str(meta.get("id") or "")
            if not key or key in records or not path.endswith(f"-{key}.jsonl"):
                return None
            records[key] = path, meta
        parents: set[str] = set()
        for _, meta in records.values():
            parent = str(meta.get("forked_from_id") or "")
            if parent not in records:
                continue
            raw = meta.get("history_base")
            if not isinstance(raw, dict) or parent in parents:
                return None
            base = cast(dict[str, Any], raw)
            if base.get("thread_id") != parent or base.get("end_byte_offset") != Path(records[parent][0]).stat().st_size:
                return None
            parents.add(parent)
        leaves = records.keys() - parents
        if len(leaves) != 1:
            return None
        leaf = leaves.pop()
        candidate = records[leaf][0]
        cursor = leaf
        while cursor in records:
            _, meta = records.pop(cursor)
            cursor = str(meta.get("forked_from_id") or "")
        return None if records else candidate
    except (OSError, ValueError, RecursionError):
        return None


def _foreground_ids(pid: int, agent: str) -> set[str]:
    """只接受目标进程实际持有的 Codex rollout 或 Agy presence 锁。"""
    ids: set[str] = set()
    try:
        for fd in Path("/proc", str(pid), "fd").iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if agent == "codex" and "/sessions/" in target:
                match = re.fullmatch(r"rollout-.*-([\da-fA-F]{8}-(?:[\da-fA-F]{4}-){3}[\da-fA-F]{12})\.jsonl", Path(target).name)
            elif agent == "agy" and "/presence/" in target:
                match = re.fullmatch(r"([\da-fA-F-]{6,80})\.lock", Path(target).name)
            else:
                continue
            if match and Path(target).is_file():
                if agent == "codex" and codex_subagent_rollout(Path(target)):
                    continue
                ids.add(match[1])
    except (FileNotFoundError, PermissionError):
        return set()
    return ids


def _agy_cycle_mode(pid: int) -> str:
    """只读前台 Agy 持有的 CLI 日志，取最后一次完整的本会话模式切换。"""
    fd = Path("/proc", str(pid), "fd", "2")
    try:
        target = os.readlink(fd)
        if not re.search(r"/log/cli-\d+_\d+\.log$", target) or not fd.is_file():
            return ""
        mode = ""
        event = re.compile(
            rb"I\d{4} [\d:.]+\s+\d+ (?:admin_controls_)?manager\.go:\d+\] SetCycleMode called: ?(default|plan|auto|accept-edits|)\r?\n"
        )
        with fd.open("rb") as stream:
            # CLI 的长行可能含用户输入。跳过整行，不能把其中一段当成独立事件。
            continued = False
            while line := stream.readline(4096):
                if not continued and (match := event.fullmatch(line)):
                    mode = match[1].decode("ascii") or "default"
                continued = not line.endswith(b"\n")
        return mode
    except OSError:
        return ""


def _claude_session(pid: int) -> str:
    """注册文件可能在进程退出后残留。核对 Linux 进程启动时刻，拒绝复用的 PID。"""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        row = json.loads((config / "sessions" / f"{pid}.json").read_bytes())
        # /proc/PID/stat 的第 2 列进程名可以含空格和括号，第 22 列是启动时刻。
        fields = Path("/proc", str(pid), "stat").read_bytes().rsplit(b")", 1)[-1].split()
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(row, dict) or row.get("pid") != pid or row.get("kind") == "bg":
        return ""
    if len(fields) < 20 or str(row.get("procStart")) != fields[19].decode("ascii"):
        return ""
    value = row.get("sessionId")
    return value if isinstance(value, str) and re.fullmatch(r"[\da-fA-F-]{6,80}", value) else ""


def foreground_profile(agent: str, info: dict[str, Any]) -> dict[str, str]:
    """只带回能确定的会话和启动设置，不转发命令行的其余内容。"""
    if agent == "claude":
        # node 和启动脚本也可能是前台进程，只信任与本窗格唯一匹配的注册。
        sessions = {
            sid for proc in info.get("foreground_processes") or ()
            if type(proc.get("pid")) is int and (sid := _claude_session(proc["pid"]))
        }
        return {"id": sessions.pop()} if len(sessions) == 1 else {}
    if agent not in ("codex", "agy"):
        return {}
    ids: set[str] = set()
    profile: dict[str, str] = {}
    for proc in info.get("foreground_processes") or ():
        if proc.get("name") != agent or type(proc.get("pid")) is not int:
            continue
        args: list[str] = proc.get("argv") or []
        if agent == "codex" and args[1:2] == ["app-server"]:
            continue
        current = _foreground_ids(proc["pid"], agent)
        if not current:
            continue
        if ids or len(current) != 1:
            return {}
        ids.update(current)
        for index, key in enumerate(args[:-1]):
            value = args[index + 1]
            if key == "--model" or (key == "-m" and agent == "codex"):
                profile["model"] = value
            elif agent == "agy" and key == "--effort":
                profile["effort"] = value
            elif agent == "agy" and key == "--mode" and value in ("plan", "default", "accept-edits", "auto"):
                profile["permission"] = value
            elif agent == "codex" and key in ("-s", "--sandbox") and value == "read-only":
                profile["permission"] = "plan"
        if agent == "agy" and (mode := _agy_cycle_mode(proc["pid"])):
            profile["permission"] = mode
    if len(ids) != 1:
        return {}
    profile["id"] = ids.pop()
    return profile
