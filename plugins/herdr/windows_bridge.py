"""WSL 通过 Herdr 自带的 stdio 桥连接同机 Windows 会话；不创建网络监听。"""

# 由宿主的 PROCESS_STREAMS 托管。Herdr 的 API 每连接只接受一个请求，
# 因此每次请求单独启动原生客户端；不能对失败的写操作自动重发。
WINDOWS_BRIDGE_SCRIPT = r'''
import base64
import json
import ntpath
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

BINARY, SESSION = sys.argv[1:]
RPC = frozenset({
    "ping", "session.snapshot", "workspace.create", "tab.create", "pane.read",
    "pane.send_text", "pane.send_keys", "pane.close", "agent.list", "agent.prompt",
})

class BridgeError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)

def exchange(payload, timeout):
    # Windows bridge stops forwarding output when stdin reaches EOF. Keep it open
    # until a whole response arrives, unlike subprocess.run(input=...).
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen([BINARY, "--session", SESSION, "remote-api-bridge"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        wr, rd = proc.stdin.fileno(), proc.stdout.fileno()
        os.set_blocking(wr, False)
        pending = memoryview(payload)
        buf = bytearray()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            readable, writable, _ = select.select([rd], [wr] if pending else [], [], left)
            if writable:
                pending = pending[os.write(wr, pending):]
            if readable:
                chunk = os.read(rd, 65536)
                if not chunk:
                    return b""
                buf.extend(chunk)
                if len(buf) > 8 * 1024 * 1024:
                    raise BridgeError("invalid_response", "Windows Herdr 回执过大")
                if b"\n" in chunk:
                    return bytes(buf.split(b"\n", 1)[0])
    finally:
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

def call(method, params, deadline, request_id):
    if method not in RPC:
        raise BridgeError("not_supported", f"Windows 宿主尚不支持 {method}")
    payload = json.dumps({"id": request_id, "method": method, "params": params}).encode("utf-8") + b"\n"
    try:
        line = exchange(payload, min(55, max(1, float(deadline))))
    except TimeoutError as exc:
        raise BridgeError("timeout", f"Windows Herdr 请求超时：{method}；未自动重试") from exc
    except OSError as exc:
        raise BridgeError("herdr_unavailable", "Windows Herdr 连接失败；请检查宿主互操作与路径。未自动重试") from exc
    if not line:
        raise BridgeError("herdr_unavailable", f"Windows Herdr 没有返回回执；请检查 {SESSION} 会话。未自动重试")
    try:
        reply = json.loads(line)
    except ValueError as exc:
        raise BridgeError("invalid_response", "Windows Herdr 返回的不是 JSON") from exc
    if not isinstance(reply, dict) or reply.get("id") != request_id:
        raise BridgeError("invalid_response", "Windows Herdr 的请求与回执不匹配")
    error = reply.get("error")
    if isinstance(error, dict):
        raise BridgeError(error.get("code") or "herdr_error", error.get("message") or "Windows Herdr 请求失败")
    result = reply.get("result")
    if not isinstance(result, dict):
        raise BridgeError("invalid_response", "Windows Herdr 返回空结果")
    return result

# Only structured Codex rollouts may cross this bridge. Paths returned to the
# service are root-relative locators, never raw Windows/WSL filesystem paths.
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLLOUT = re.compile(r"rollout-[0-9T:-]+-" + UUID + r"(?:_" + UUID + r")?\.jsonl", re.I)
LOCATOR = re.compile(r"codex/[0-9]{4}/[0-9]{2}/[0-9]{2}/(?i:" + ROLLOUT.pattern + ")")
MAX_READ = 8 * 1024 * 1024


def wsl_path(raw):
    if not re.match(r"^[a-zA-Z]:[\\/]", raw):
        raise ValueError("需要 Windows 本地绝对路径")
    return Path(subprocess.check_output(["wslpath", "-a", "-u", raw], text=True, timeout=2).strip())


@lru_cache(maxsize=1)
def codex_root():
    ps = shutil.which("powershell.exe") or wsl_path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    # Read Windows variables, not the WSL user's profile. No RPC values enter PowerShell.
    script = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }"
    )
    raw = subprocess.check_output([ps, "-NoProfile", "-NonInteractive", "-Command", script], encoding="utf-8", timeout=4)
    return wsl_path(raw.strip()).resolve()


def checked_file(root, path):
    try:
        # Do not follow log or date-directory links, even within the log root.
        if path.is_relative_to(root) and path.resolve(strict=True) == path and stat.S_ISREG(path.stat().st_mode):
            return path
    except (OSError, RuntimeError):
        pass
    return None


def locate_codex(args):
    if args.get("agent", "").lower() != "codex" or args.get("kind", "id") != "id":
        return None
    value = args.get("value") or ""
    title, cwd = args.get("terminal_title") or "", args.get("cwd") or ""
    if value and not re.fullmatch(UUID, value, re.I):
        return None
    # CWD is a check, not a session identifier. An unrelated desktop session
    # can share the same CWD or be more recent than the pane we are reading.
    if not value and (not title or not cwd or args.get("has_cwd_rival")):
        return None
    home = codex_root()
    root = home / "sessions"
    ids = {value.lower()} if value else set()
    excluded = {str(x).lower() for x in args.get("excluded_ids") or ()}
    if not value:
        index = checked_file(home, home / "session_index.jsonl")
        if index is None:
            return None
        # Latest title per ID; an earlier title for a subsequently renamed
        # thread should not continue to match this pane.
        names = {}
        with index.open("rb") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(entry, dict) and re.fullmatch(UUID, str(entry.get("id") or ""), re.I):
                    names[entry["id"].lower()] = entry.get("thread_name")
        ids = {sid for sid, name in names.items() if name == title}
    if not ids:
        return None
    norm_cwd = ntpath.normcase(ntpath.normpath(cwd))
    matches = set()
    for path in root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]/rollout-*.jsonl"):
        if not ROLLOUT.fullmatch(path.name) or path.stem[-36:].lower() not in ids:
            continue
        candidate = checked_file(root, path)
        if candidate is None:
            continue
        try:
            with candidate.open("rb") as f:
                meta = json.loads(f.readline(64 * 1024))
            if not isinstance(meta, dict) or meta.get("type") != "session_meta":
                continue
            payload = meta.get("payload")
            sid = path.stem[-36:].lower()
            if not isinstance(payload, dict) or str(payload.get("id") or "").lower() != sid:
                continue
            if not value and sid in excluded:
                return None
            if not value:
                actual = payload.get("cwd") or ""
                if (payload.get("originator") != "codex-tui" or not isinstance(actual, str)
                        or not actual or ntpath.normcase(ntpath.normpath(actual)) != norm_cwd):
                    continue
            matches.add("codex/" + path.relative_to(root).as_posix())
            if len(matches) > 1:
                return None
        except (OSError, ValueError, UnicodeError):
            continue
    return next(iter(matches), None)


def read_transcript(args, op):
    path = args.get("path") or ""
    if not LOCATOR.fullmatch(path):
        raise BridgeError("bad_request", "Windows Herdr 只允许读取 Codex 会话日志")
    root = codex_root() / "sessions"
    candidate = checked_file(root, root / path.removeprefix("codex/"))
    out = {"exists": False, "size": 0, "b64": ""}
    if op == "file_stat":
        return {"mtime_ms": candidate.stat().st_mtime_ns // 1000000} if candidate else {}
    if op == "read_slice":
        out["offset"] = 0
    else:
        out.update(start_offset=0, end_offset=0, has_older=False)
    if candidate is None:
        return out
    try:
        with candidate.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            if op == "read_slice":
                start = min(size, max(0, int(args.get("offset", 0))))
                limit = max(1, min(MAX_READ, int(args.get("limit", 512 * 1024))))
                f.seek(start)
                data = f.read(min(size - start, limit))
                last = data.rfind(b"\n")
                if last >= 0:
                    data = data[:last + 1]
                elif len(data) == limit:
                    # Allow a large record to straddle the ordinary slice limit.
                    rest = f.readline(min(size - f.tell(), MAX_READ - len(data)))
                    data = data + rest if rest.endswith(b"\n") else b""
                else:
                    data = b""
                out["offset"] = start + len(data)
            else:
                before = int(args.get("before_offset", -1))
                end = size if before < 0 else min(size, before)
                window = max(1, min(MAX_READ, int(args.get("max_bytes", 512 * 1024))))
                start = max(0, end - window)
                f.seek(max(0, start - 1))
                midline = start > 0 and f.read(1) != b"\n"
                data = f.read(end - start)
                if midline:
                    first = data.find(b"\n") + 1 or len(data)
                    start += first
                    data = data[first:]
                data = data[:data.rfind(b"\n") + 1]
                out.update(start_offset=start, end_offset=start + len(data), has_older=start > 0)
            out.update(exists=True, size=size, b64=base64.b64encode(data).decode("ascii"))
    except FileNotFoundError:
        pass
    return out


def dispatch(request, request_id):
    args = request.get("params") or {}
    op = request.get("op")
    if op == "rpc":
        return call(args.get("method"), args.get("params") or {}, args.get("timeout", 10), request_id)
    if op == "ensure_server":
        # 仅核验明确指定的既有会话，不会启动或替换服务。
        return call("ping", {}, 3, request_id)
    if op == "model_catalog":
        return {"state": "unsupported", "models": []}
    if op == "locate_transcript":
        return {"path": locate_codex(args)}
    if op in {"read_slice", "read_tail", "file_stat"}:
        return read_transcript(args, op)
    raise BridgeError("not_supported", "Windows 宿主暂不支持此文件或集成功能")

for line in sys.stdin:
    try:
        req = json.loads(line)
    except ValueError:
        continue
    if not isinstance(req, dict) or not isinstance(req.get("id"), str):
        continue
    rid = req["id"]
    response = {"kind": "res", "id": rid}
    try:
        response["result"] = dispatch(req, rid)
    except BridgeError as exc:
        response["error"] = {"code": exc.code, "message": str(exc)}
    except (TypeError, ValueError, AttributeError):
        response["error"] = {"code": "bad_request", "message": "无效的 Windows Herdr 请求"}
    except (OSError, subprocess.SubprocessError, RuntimeError):
        response["error"] = {"code": "transcript_unavailable", "message": "无法读取 Windows Codex 会话日志"}
    print(json.dumps(response), flush=True)
'''
