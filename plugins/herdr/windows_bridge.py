"""WSL 通过 Herdr 自带的 stdio 桥连接同机 Windows 会话；不创建网络监听。"""

# 由宿主的 PROCESS_STREAMS 托管。Herdr 的 API 每连接只接受一个请求，
# 因此每次请求单独启动原生客户端；不能对失败的写操作自动重发。
WINDOWS_BRIDGE_SCRIPT = r'''
import base64
import json
import mimetypes
import ntpath
import os
import re
import secrets
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit

BINARY, SESSION = sys.argv[1:]
RPC = frozenset({
    "ping", "session.snapshot", "workspace.create", "workspace.close", "tab.create", "pane.read",
    "pane.send_text", "pane.send_keys", "pane.close", "agent.list", "agent.prompt", "agent.start",
    "worktree.create", "worktree.list", "worktree.remove",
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

# Only structured transcripts may cross this bridge. Return typed, root-relative
# locators, never raw Windows/WSL filesystem paths.
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLLOUT = re.compile(r"rollout-[0-9T:-]+-" + UUID + r"(?:_" + UUID + r")?\.jsonl", re.I)
CODEX_LOCATOR = re.compile(r"codex/[0-9]{4}/[0-9]{2}/[0-9]{2}/(?i:" + ROLLOUT.pattern + ")")
AGY_LOCATOR = re.compile(r"agy/brain/" + UUID + r"/\.system_generated/logs/transcript\.jsonl")
MAX_READ = 8 * 1024 * 1024
AGY_MATCH_WINDOW = 256 * 1024
AGY_MATCH_CHARS = 24
AGY_MAX_CANDIDATES = 32


def strip_win_verbatim(raw):
    s = str(raw or "")
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def norm_win_cwd(raw):
    s = strip_win_verbatim(raw).strip()
    return ntpath.normcase(ntpath.normpath(s)) if s else ""


def wsl_path(raw):
    clean = strip_win_verbatim(raw)
    if not re.match(r"^[a-zA-Z]:[\\/]", clean):
        raise ValueError("需要 Windows 本地绝对路径")
    return Path(subprocess.check_output(["wslpath", "-a", "-u", clean], text=True, timeout=2).strip())


_ROOT_LOCK = threading.Lock()
_ROOT_CACHE = {}


def codex_root():
    with _ROOT_LOCK:
        cached = _ROOT_CACHE.get("codex")
        if cached is not None:
            return cached
        val = windows_root("if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }")
        _ROOT_CACHE["codex"] = val
        return val


def agy_root():
    # Antigravity desktop has a separate brain. Never discover from it.
    with _ROOT_LOCK:
        cached = _ROOT_CACHE.get("agy")
        if cached is not None:
            return cached
        val = windows_root(r"Join-Path $env:USERPROFILE '.gemini\antigravity-cli'")
        _ROOT_CACHE["agy"] = val
        return val


def windows_root(command):
    ps = shutil.which("powershell.exe") or wsl_path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    # Read Windows variables, not the WSL user's profile. The commands are fixed.
    script = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + command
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


def _open_ro_sqlite(index_path):
    try:
        return sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True, timeout=0.4)
    except sqlite3.Error:
        return sqlite3.connect(index_path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0.4)


def _match_fragments_in_screen(text, screen):
    key = screen_key(text)
    if len(key) < AGY_MATCH_CHARS:
        return len(key) >= 8 and key in screen
    if key[-min(len(key), 64):] in screen or key[:min(len(key), 48)] in screen or key[-AGY_MATCH_CHARS:] in screen:
        return True
    for raw_line in reversed(text.splitlines()):
        lk = screen_key(raw_line)
        if len(lk) >= 16 and lk[-min(len(lk), 48):] in screen:
            return True
    return False


def _codex_tail_matches_screen(candidate, screen):
    try:
        lines = transcript_tail(candidate, 128 * 1024)
    except OSError:
        return False
    checked = 0
    for line in reversed(lines):
        rec = agy_record(line)
        if rec.get("type") != "response_item":
            continue
        pl = rec.get("payload")
        if not isinstance(pl, dict) or pl.get("type") != "message" or pl.get("role") not in {"assistant", "user"}:
            continue
        parts = pl.get("content")
        if isinstance(parts, str):
            body = parts
        elif isinstance(parts, list):
            body = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text"))
        else:
            body = ""
        if body.strip():
            checked += 1
            if _match_fragments_in_screen(body, screen):
                return True
            if checked >= 4:
                break
    return False


def _codex_title_variants(title):
    cleaned = re.sub(r"^[\s⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●○•·▸▹◆◇]+", "", str(title or "")).strip()
    if not cleaned:
        return set()
    variants = {cleaned.casefold()}
    if "|" in cleaned:
        head = cleaned.split("|", 1)[0].strip()
        if head:
            variants.add(head.casefold())
    return variants


def _codex_sqlite_candidates(home, root, ids, excluded, norm_cwd):
    paths = []
    seen = set()
    for dbp in sorted(home.glob("state_*.sqlite"), reverse=True):
        checked_db = checked_file(home, dbp)
        if checked_db is None:
            continue
        try:
            with _open_ro_sqlite(checked_db) as con:
                rows = con.execute(
                    "SELECT id, cwd, rollout_path FROM threads ORDER BY updated_at DESC LIMIT 200"
                ).fetchall()
        except sqlite3.Error:
            continue
        for row_id, row_cwd, rollout_raw in rows:
            sid = str(row_id or "").strip().lower()
            if not sid or not rollout_raw or sid in excluded:
                continue
            if ids and sid not in ids:
                continue
            if not ids and norm_cwd and norm_win_cwd(row_cwd) != norm_cwd:
                continue
            try:
                cand = checked_file(root, wsl_path(str(rollout_raw)))
            except (ValueError, subprocess.SubprocessError, OSError):
                continue
            if cand is not None and ROLLOUT.fullmatch(cand.name) and cand not in seen:
                seen.add(cand)
                paths.append(cand)
        if paths:
            break
    return paths


def locate_codex(args, request_id=""):
    if args.get("agent", "").lower() != "codex" or args.get("kind", "id") != "id":
        return None
    value = args.get("value") or ""
    title, cwd, pane_id = args.get("terminal_title") or "", args.get("cwd") or "", args.get("pane_id") or ""
    if value and not re.fullmatch(UUID, value, re.I):
        return None
    if not value and not cwd:
        return None
    home = codex_root()
    root = home / "sessions"
    ids = {value.lower()} if value else set()
    excluded = {str(x).lower() for x in args.get("excluded_ids") or ()}
    want_titles = _codex_title_variants(title)
    if not value and want_titles:
        index = checked_file(home, home / "session_index.jsonl")
        if index is not None:
            names = {}
            with index.open("rb") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(entry, dict) and re.fullmatch(UUID, str(entry.get("id") or ""), re.I):
                        names[entry["id"].lower()] = str(entry.get("thread_name") or "").strip()
            ids = {
                sid for sid, name in names.items()
                if sid not in excluded and (
                    name.casefold() in want_titles
                    or re.sub(r"\s*\(\d+\)$", "", name.casefold()).strip() in want_titles
                )
            }
    norm_cwd = norm_win_cwd(cwd) if cwd else ""
    candidates = _codex_sqlite_candidates(home, root, ids, excluded, norm_cwd)
    used_cwd_fallback = bool(not value and not ids and candidates)
    if not candidates:
        if not ids and not value:
            return None
        for path in root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]/rollout-*.jsonl"):
            if not ROLLOUT.fullmatch(path.name):
                continue
            cand = checked_file(root, path)
            if cand is not None and (path.stem[-36:].lower() in ids or any(sid in path.stem.lower() for sid in ids)):
                candidates.append(cand)
    matches = []
    for candidate in candidates:
        try:
            with candidate.open("rb") as f:
                meta = json.loads(f.readline(64 * 1024))
            if not isinstance(meta, dict) or meta.get("type") != "session_meta":
                continue
            payload = meta.get("payload")
            if not isinstance(payload, dict):
                continue
            sid = str(payload.get("id") or "").lower()
            if not re.fullmatch(UUID, sid) or sid not in candidate.stem.lower():
                continue
            if ids and sid not in ids:
                continue
            if not value and sid in excluded:
                continue
            if not value:
                actual = payload.get("cwd") or ""
                orig = str(payload.get("originator") or "")
                if (orig not in {"codex-tui", "codex_cli_rs"} or not isinstance(actual, str)
                        or not actual or norm_win_cwd(actual) != norm_cwd):
                    continue
            mt = candidate.stat().st_mtime
            matches.append((mt, "codex/" + candidate.relative_to(root).as_posix(), candidate))
        except (OSError, ValueError, UnicodeError):
            continue
    if not matches:
        return None
    if len(matches) == 1 and not used_cwd_fallback:
        return matches[0][1]
    # 重名标题或纯 cwd 回落时，先用当前窗格屏幕核对，再按最近修改消歧
    matches.sort(key=lambda item: item[0], reverse=True)
    if pane_id and request_id:
        try:
            read = call("pane.read", {
                "pane_id": pane_id, "source": "recent_unwrapped", "lines": 160, "format": "text",
            }, 4, request_id)
            screen = screen_key(str((read.get("read") or {}).get("text") or ""))
            if screen:
                screen_hits = [loc for _, loc, cand in matches[:8] if _codex_tail_matches_screen(cand, screen)]
                if screen_hits:
                    return screen_hits[0]
        except BridgeError:
            pass
    if used_cwd_fallback and args.get("has_cwd_rival"):
        return None
    return matches[0][1]


def agy_locator(sid):
    return f"agy/brain/{sid}/.system_generated/logs/transcript.jsonl"


def workspace_path(uri):
    parsed = urlsplit(uri)
    raw = unquote(parsed.path)
    if parsed.scheme != "file" or parsed.netloc or not re.match(r"^/[a-zA-Z]:/", raw):
        return ""
    return ntpath.normcase(ntpath.normpath(raw[1:]))


def transcript_tail(path, window):
    with path.open("rb") as f:
        end = f.seek(0, os.SEEK_END)
        start = max(0, end - window)
        f.seek(max(0, start - 1))
        partial = start > 0 and f.read(1) != b"\n"
        data = f.read(end - start)
    if partial:
        _, _, data = data.partition(b"\n")
    return data[:data.rfind(b"\n") + 1].split(b"\n")


def agy_record(line):
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError):
        return {}
    return record if isinstance(record, dict) else {}


def screen_key(text):
    return re.sub(r"[\W_]+", "", text).casefold()


def locate_agy(args, request_id):
    if args.get("kind", "id") != "id":
        return None
    sid = (args.get("value") or "").lower()
    if sid and not re.fullmatch(UUID, sid):
        return None
    if sid:
        locator = agy_locator(sid)
        return locator if transcript_file(locator) else None

    # Older Windows Herdr does not report the Agy session ID. CWD is only a
    # filter: verify against replies visible in this pane and active presence locks.
    # The screen never supplies message text to the chat API.
    cwd, pane_id = args.get("cwd"), args.get("pane_id")
    if not cwd or not pane_id:
        return None
    cwd = ntpath.normcase(ntpath.normpath(cwd))
    root = agy_root()
    index = checked_file(root, root / "conversation_summaries.db")
    if not index:
        return None
    excluded = {str(x).lower() for x in args.get("excluded_ids") or ()}
    pres_dir = root / "presence"
    active_locks = set()
    if pres_dir.is_dir():
        try:
            active_locks = {p.stem.lower() for p in pres_dir.iterdir() if p.suffix == ".lock"}
        except OSError:
            active_locks = set()
    candidates = []
    try:
        db = _open_ro_sqlite(index)
        try:
            for sid, raw_uris in db.execute(
                "SELECT conversation_id, workspace_uris FROM conversation_summaries "
                "WHERE step_count > 0 AND nesting_depth = 0 "
                "ORDER BY last_modified_time DESC"
            ):
                if not isinstance(sid, str) or not re.fullmatch(UUID, sid, re.I):
                    continue
                sid = sid.lower()
                if sid in excluded:
                    continue
                try:
                    uris = json.loads(raw_uris)
                    matches = isinstance(uris, list) and any(
                        isinstance(uri, str) and workspace_path(uri) == cwd for uri in uris
                    )
                except (ValueError, TypeError):
                    continue
                if matches:
                    locator = agy_locator(sid)
                    candidate = transcript_file(locator)
                    if candidate:
                        candidates.append((sid in active_locks, locator, candidate))
                        if len(candidates) >= AGY_MAX_CANDIDATES:
                            break
        finally:
            db.close()
    except sqlite3.Error:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    read = call("pane.read", {
        "pane_id": pane_id, "source": "recent_unwrapped", "lines": 200, "format": "text",
    }, 4, request_id)
    screen = screen_key(str((read.get("read") or {}).get("text") or ""))
    hits = []
    for has_lock, locator, candidate in candidates:
        try:
            lines = transcript_tail(candidate, AGY_MATCH_WINDOW)
        except FileNotFoundError:
            continue
        checked = 0
        for line in reversed(lines):
            record = agy_record(line)
            rtype = record.get("type")
            content = record.get("content")
            if rtype not in {"PLANNER_RESPONSE", "USER_INPUT"} or not isinstance(content, str) or not content.strip():
                continue
            checked += 1
            if _match_fragments_in_screen(content, screen):
                hits.append((has_lock, locator))
                break
            if checked >= 6:
                break
    if len(hits) == 1:
        return hits[0][1]
    lock_hits = [loc for has_lock, loc in hits if has_lock]
    if len(lock_hits) == 1:
        return lock_hits[0]
    if hits:
        return hits[0][1]
    lock_only = [loc for has_lock, loc, _ in candidates if has_lock]
    if len(lock_only) == 1 and not args.get("has_cwd_rival"):
        return lock_only[0]
    return None


def transcript_file(locator, *, full=False):
    if CODEX_LOCATOR.fullmatch(locator) and not full:
        root = codex_root() / "sessions"
        return checked_file(root, root / locator.removeprefix("codex/"))
    if AGY_LOCATOR.fullmatch(locator):
        root = agy_root()
        path = root / locator.removeprefix("agy/")
        return checked_file(root, path.with_name("transcript_full.jsonl") if full else path)
    raise BridgeError("bad_request", "Windows Herdr 只允许读取受支持的会话日志")


def read_agy_full(args):
    path = transcript_file(args.get("path") or "", full=True)
    steps = {step for step in args.get("steps") or () if type(step) is int}
    records = {}
    if path and steps:
        for line in reversed(transcript_tail(path, MAX_READ)):
            record = agy_record(line)
            step = record.get("step_index")
            if type(step) is int and step in steps:
                records[str(step)] = record
                steps.remove(step)
                if not steps:
                    break
    return {"records": records}


def read_transcript(args, op):
    candidate = transcript_file(args.get("path") or "")
    out = {"exists": False, "size": 0, "b64": ""}
    if op == "file_stat":
        if not candidate:
            return {}
        st = candidate.stat()
        return {"mtime_ms": st.st_mtime_ns // 1000000, "mtime_ns": st.st_mtime_ns, "size": st.st_size}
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
                    if rest.endswith(b"\n"):
                        data = data + rest
                    elif f.tell() < size:
                        # Skip past oversized single record instead of wedging offset forever.
                        while True:
                            skip = f.readline(256 * 1024)
                            if not skip or skip.endswith(b"\n"):
                                break
                        out["offset"] = f.tell()
                        out.update(exists=True, size=size, b64="")
                        return out
                    else:
                        data = b""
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
                last_nl = data.rfind(b"\n")
                if last_nl < 0:
                    out.update(start_offset=end, end_offset=end, has_older=start > 0, exists=True, size=size, b64="")
                    return out
                data = data[:last_nl + 1]
                out.update(start_offset=start, end_offset=start + len(data), has_older=start > 0)
            out.update(exists=True, size=size, b64=base64.b64encode(data).decode("ascii"))
    except FileNotFoundError:
        pass
    return out


def user_home_win():
    with _ROOT_LOCK:
        cached = _ROOT_CACHE.get("home_win")
        if cached is not None:
            return cached
        ps = shutil.which("powershell.exe") or wsl_path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
        raw = subprocess.check_output(
            [ps, "-NoProfile", "-NonInteractive", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $env:USERPROFILE"],
            encoding="utf-8",
            timeout=5,
        ).strip()
        _ROOT_CACHE["home_win"] = raw
        return raw


def find_win_cli(name):
    if name not in {"codex", "agy", "claude", "opencode"}:
        return None
    key = f"cli:{name}"
    with _ROOT_LOCK:
        if key in _ROOT_CACHE:
            return _ROOT_CACHE[key]
    ps = shutil.which("powershell.exe") or wsl_path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    cmd = f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; $c=Get-Command {name} -ErrorAction SilentlyContinue; if($c){{$c.Source}}"
    try:
        raw = subprocess.check_output([ps, "-NoProfile", "-NonInteractive", "-Command", cmd], encoding="utf-8", timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        raw = ""
    found = str(wsl_path(raw)) if raw and re.match(r"^[a-zA-Z]:[\\/]", raw) else None
    with _ROOT_LOCK:
        _ROOT_CACHE[key] = found
    return found


def probe_model_catalog(kind):
    k = str(kind or "").strip().lower()
    if k == "codex":
        try:
            cache = checked_file(codex_root(), codex_root() / "models_cache.json")
            if cache is None:
                return {"state": "unavailable", "models": []}
            raw = json.loads(cache.read_text(encoding="utf-8", errors="replace"))
            models = []
            for m in (raw.get("models") if isinstance(raw, dict) else []) or []:
                if not isinstance(m, dict) or not m.get("slug") or m.get("visibility") == "hide":
                    continue
                effs = [
                    e["effort"] for e in (m.get("supported_reasoning_levels") or [])
                    if isinstance(e, dict) and e.get("effort")
                ]
                models.append({
                    "id": str(m["slug"]),
                    "label": str(m.get("display_name") or m["slug"]),
                    "note": str(m.get("description") or "")[:80],
                    "efforts": effs,
                    "default_effort": str(m.get("default_reasoning_level") or ""),
                })
            return {"state": "ready" if models else "unavailable", "models": models}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {"state": "unavailable", "models": []}
    if k == "agy":
        binary = find_win_cli("agy")
        if not binary:
            return {"state": "not_installed", "models": []}
        try:
            res = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=18)
        except (OSError, subprocess.SubprocessError):
            return {"state": "unavailable", "models": []}
        combined = (res.stdout or "") + "\n" + (res.stderr or "")
        if res.returncode:
            return {"state": "login_required" if re.search(r"sign in|log in|authenticat", combined, re.I) else "unavailable", "models": []}
        models, seen = [], set()
        for raw_line in (res.stdout or "").splitlines():
            line = raw_line.rsplit("\r", 1)[-1].strip()
            if not line or line.startswith(("Fetching", "Available", "Usage", "─", "—")):
                continue
            if "\t" in line:
                mid, label = line.split("\t", 1)
                mid, label = mid.strip(), label.strip()
            else:
                parts = re.split(r"\s{2,}", line, maxsplit=1)
                mid = parts[0].lstrip("-*• ").strip()
                label = parts[1].strip() if len(parts) > 1 else mid
            if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{2,}$", mid) or mid in seen:
                continue
            seen.add(mid)
            models.append({"id": mid, "label": label or mid, "note": "", "efforts": ["low", "medium", "high", "xhigh", "max"]})
        return {"state": "ready" if models else "unavailable", "models": models}
    if k == "claude":
        if not find_win_cli("claude"):
            return {"state": "not_installed", "models": []}
        return {"state": "ready", "models": [
            {"id": "sonnet", "label": "Claude Sonnet", "note": "Claude Code 当前默认 Sonnet 别名", "efforts": ["low", "medium", "high", "max"]},
            {"id": "opus", "label": "Claude Opus", "note": "Claude Code 当前 Opus 别名", "efforts": ["low", "medium", "high", "max"]},
            {"id": "haiku", "label": "Claude Haiku", "note": "Claude Code 当前 Haiku 别名", "efforts": ["low", "medium", "high", "max"]},
        ]}
    return {"state": "unsupported", "models": []}


def list_commands_win(args):
    ag = str(args.get("agent") or "").strip().lower()
    k = str(args.get("kind") or "slash").strip().lower()
    cwd_raw = str(args.get("cwd") or "").strip()
    try:
        home_p = wsl_path(user_home_win())
    except (OSError, subprocess.SubprocessError, BridgeError):
        home_p = None
    try:
        codex_p = codex_root()
    except (OSError, subprocess.SubprocessError, BridgeError):
        codex_p = (home_p / ".codex") if home_p else None
    proj_roots = []
    if cwd_raw and re.match(r"^[a-zA-Z]:[\\/]", cwd_raw):
        try:
            cur = wsl_path(ntpath.normpath(cwd_raw))
            if cur.is_dir():
                for _ in range(5):
                    proj_roots.append(cur)
                    if (cur / ".git").exists() or cur == cur.parent or (str(cur).startswith("/mnt/") and len(cur.parts) <= 3):
                        break
                    cur = cur.parent
        except (OSError, BridgeError):
            pass

    def _fm(fp):
        try:
            raw_t = fp.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            return "", ""
        nm, ds = "", ""
        if raw_t.startswith("---"):
            end = raw_t.find("\n---", 3)
            blk = raw_t[3:end] if end > 0 else raw_t[3:1024]
            for ln in blk.splitlines():
                s = ln.strip()
                if s.startswith("name:"):
                    nm = s[5:].strip().strip("\"'")
                elif s.startswith("description:"):
                    ds = s[12:].strip().strip("\"'")
            if not ds and end > 0:
                body = raw_t[end + 4:].strip().splitlines()
                ds = next((b.strip().lstrip("# ") for b in body if b.strip()), "")
        else:
            body = raw_t.strip().splitlines()
            ds = next((b.strip().lstrip("# ") for b in body if b.strip()), "")
        return nm, ds[:180]

    def _walk_sk(roots, source):
        out, seen_s = [], set()
        for r in roots:
            if not r or not r.is_dir():
                continue
            try:
                kids = sorted(r.iterdir(), key=lambda x: x.name.lower())[:200]
            except OSError:
                continue
            for ch in kids:
                smd = (ch / "SKILL.md") if ch.is_dir() else (ch if ch.suffix.lower() == ".md" else None)
                if not smd or not smd.is_file():
                    continue
                fn, desc = _fm(smd)
                tok = (fn or (ch.name if ch.is_dir() else ch.stem)).strip()
                if not tok or tok in seen_s:
                    continue
                seen_s.add(tok)
                out.append({"name": tok, "description": desc or f"{source} skill", "source": source})
        return out

    mentions = []
    if k in {"mentions", "all"}:
        sdirs = []
        for pr in proj_roots:
            sdirs.extend([pr / ".codex" / "skills", pr / ".agents" / "skills"])
        if codex_p:
            sdirs.extend([codex_p / "skills", codex_p / "skills" / ".system"])
        if home_p:
            sdirs.append(home_p / ".agents" / "skills")
            if ag == "agy":
                sdirs.append(home_p / ".gemini" / "antigravity" / "builtin" / "skills")
        mentions = [{**it, "sigil": "$"} for it in _walk_sk(sdirs, "skill")]
        if k == "mentions":
            return mentions
    cmds, seen_c = [], set()

    def _add_c(nm, ds, src):
        if nm and nm not in seen_c:
            seen_c.add(nm)
            cmds.append({"name": nm, "sigil": "/", "description": ds, "source": src})

    if ag == "codex":
        for nm, ds in (
            ("compact", "压缩当前上下文并保留核心摘要"), ("review", "审阅当前工作区变更或 PR Diff"),
            ("model", "切换当前会话模型与推理强度"), ("diff", "查看当前未提交的 Git 改动"),
            ("status", "显示当前会话状态、上下文用量与配置"),
        ):
            _add_c(nm, ds, "builtin")
        if codex_p and (codex_p / "prompts").is_dir():
            for md in sorted((codex_p / "prompts").glob("*.md"), key=lambda x: x.name.lower())[:200]:
                _, ds = _fm(md)
                _add_c(f"prompts:{md.stem}", ds or "Codex 自定义 Prompt", "prompt")
    elif ag == "agy":
        for nm, ds in (
            ("goal", "设定长期目标并持续自主推进直到完成"), ("plan", "复杂任务先做分步规划与方案对齐"),
            ("compact", "压缩当前对话上下文释放窗口"), ("grill-me", "通过深度反问压力测试当前设计方案"),
            ("boost", "开启深度思考、多视角规划与严格核验"), ("learn", "把本次纠偏或配置沉淀为长期规则"),
            ("browser", "通过内置浏览器执行网页交互任务"),
        ):
            _add_c(nm, ds, "workflow")
        wdirs = [pr / ".agents" / "workflows" for pr in proj_roots]
        if home_p:
            wdirs.append(home_p / ".agents" / "workflows")
        for wdir in wdirs:
            if wdir.is_dir():
                for md in sorted(wdir.glob("*.md"), key=lambda x: x.name.lower())[:200]:
                    _, ds = _fm(md)
                    _add_c(md.stem, ds or "工作流", "workflow")
        sk_dirs = [pr / ".agents" / "skills" for pr in proj_roots] + ([home_p / ".agents" / "skills"] if home_p else [])
        for sk in _walk_sk(sk_dirs, "skill"):
            _add_c(sk["name"], sk["description"], "skill")
    elif ag == "claude":
        for nm, ds in (
            ("compact", "压缩对话历史并保留摘要"), ("clear", "清空当前会话上下文"),
            ("context", "查看当前上下文占用分布"), ("cost", "查看本会话耗时与费用"),
            ("review", "代码审查"), ("init", "生成项目 CLAUDE.md 说明"),
        ):
            _add_c(nm, ds, "builtin")
        sk_dirs = [pr / ".claude" / "skills" for pr in proj_roots] + ([home_p / ".claude" / "skills", home_p / ".agents" / "skills"] if home_p else [])
        for sk in _walk_sk(sk_dirs, "skill"):
            _add_c(sk["name"], sk["description"], "skill")
    else:
        _add_c("compact", "压缩当前对话上下文", "builtin")
    return mentions + cmds


def search_transcripts_win(args, request_id):
    q = str(args.get("query") or "").strip()
    items = args.get("items") or []
    if not q or not isinstance(items, list):
        return {}
    q_low = q.lower()
    cap = max(16 * 1024, min(512 * 1024, int(args.get("max_bytes") or (512 * 1024))))
    deadline = time.monotonic() + 3.5
    snippets = {}
    for it in items:
        if time.monotonic() >= deadline:
            break
        if not isinstance(it, dict):
            continue
        pid = str(it.get("pane_id") or "")
        ag = str(it.get("agent") or "").lower()
        if not pid or ag not in ("codex", "agy"):
            continue
        try:
            loc = locate_agy(it, request_id) if ag == "agy" else locate_codex(it, request_id)
            if not loc:
                continue
            cand = transcript_file(loc)
            if not cand or not cand.is_file():
                continue
            sz = cand.stat().st_size
            with cand.open("rb") as fh:
                if sz > cap:
                    fh.seek(sz - cap)
                txt = fh.read(cap).decode("utf-8", errors="ignore")
        except (OSError, BridgeError, subprocess.SubprocessError):
            continue
        idx = txt.lower().rfind(q_low)
        if idx < 0:
            continue
        lo = max(0, idx - 32)
        hi = min(len(txt), idx + len(q) + 64)
        sn = re.sub(r'\\n|\\t|[\r\n\t]+', " ", txt[lo:hi])
        sn = re.sub(r'["{}\[\]]+', " ", sn)
        sn = re.sub(r"\s+", " ", sn).strip()
        snippets[pid] = ("…" if lo > 0 else "") + sn[:110] + ("…" if hi < len(txt) else "")
    return snippets


def list_prs_win(args):
    cwd_raw = str(args.get("cwd") or "").strip()
    if not cwd_raw or not re.match(r"^[a-zA-Z]:[\\/]", cwd_raw):
        return []
    gh_bin = shutil.which("gh.exe")
    if not gh_bin:
        return []
    try:
        cwd_p = wsl_path(ntpath.normpath(cwd_raw))
        if not cwd_p.is_dir():
            return []
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
        res = subprocess.run(
            [gh_bin, "pr", "list", "--limit", "5", "--json", "number,title,state,headRefName,url,statusCheckRollup"],
            cwd=str(cwd_p),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
        )
        if res.returncode != 0:
            return []
        raw = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except Exception:
        return []
    prs = []
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        checks = row.get("statusCheckRollup") or []
        failing = any(str(c.get("conclusion") or "").upper() in {"FAILURE", "ERROR", "TIMED_OUT"} for c in checks if isinstance(c, dict))
        pending = any(str(c.get("status") or "").upper() in {"IN_PROGRESS", "QUEUED", "PENDING"} for c in checks if isinstance(c, dict))
        ci_state = "fail" if failing else ("pending" if pending else "pass")
        prs.append({
            "number": row.get("number"),
            "title": str(row.get("title") or ""),
            "branch": str(row.get("headRefName") or ""),
            "url": str(row.get("url") or ""),
            "ci": ci_state,
            "checks": ci_state,
        })
    return prs


_SAFE_RASTER_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".avif"}
_MARKDOWN_EXTS = {".md", ".markdown", ".mdx"}
_STRIP_GIT_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
    "GIT_SUPER_PREFIX", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
})

def _sniff_raster_win(ext, head):
    checks = (
        ({".png"}, "image/png", head.startswith(b"\x89PNG\r\n\x1a\n")),
        ({".jpg", ".jpeg"}, "image/jpeg", head.startswith(b"\xff\xd8\xff")),
        ({".gif"}, "image/gif", head.startswith((b"GIF87a", b"GIF89a"))),
        ({".webp"}, "image/webp", len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"),
        ({".bmp"}, "image/bmp", head.startswith(b"BM")),
        ({".ico"}, "image/x-icon", head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"))),
        ({".avif"}, "image/avif", len(head) >= 12 and head[4:8] == b"ftyp"),
    )
    return next((mime for exts, mime, ok in checks if ext in exts and ok), None)

def _win_root(cwd):
    raw = str(cwd or "").strip()
    if not raw or not re.match(r"^[a-zA-Z]:[\\/]", raw):
        raise BridgeError("bad_request", "Windows 工作区需要盘符绝对路径")
    root = wsl_path(ntpath.normpath(raw)).resolve()
    if not root.is_dir():
        raise BridgeError("not_found", f"工作区目录不存在：{raw}")
    return root, ntpath.normpath(raw)

def _win_rel_parts(rel_path):
    s = str(rel_path or "")
    if "\x00" in s:
        raise BridgeError("bad_request", "路径包含非法空字节")
    if s.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", s):
        raise BridgeError("forbidden", "拒绝访问项目目录之外的绝对路径")
    parts = [seg for seg in s.replace("\\", "/").split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise BridgeError("forbidden", "拒绝访问项目目录之外的路径")
    return parts

def _win_under(root, rel_path):
    parts = _win_rel_parts(rel_path)
    if not parts:
        return root, ""
    resolved = root.joinpath(*parts).resolve()
    if resolved != root and root not in resolved.parents:
        raise BridgeError("forbidden", "拒绝访问项目目录之外的路径")
    return resolved, "/".join(parts)

def _win_git(cwd_p, gargs, *, timeout=10.0, max_stdout=2 * 1024 * 1024):
    git_bin = shutil.which("git.exe") or shutil.which("git") or "git"
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_GIT_ENV}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"})
    cmd = [git_bin, "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", "-c", "diff.external=", "-c", "diff.mnemonicPrefix=false", *gargs]
    proc = subprocess.Popen(cmd, cwd=str(cwd_p), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    chunks, total, trunc, deadline = [], 0, False, time.monotonic() + timeout
    try:
        rd = proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                proc.kill(); proc.wait()
                return 124, b"".join(chunks), True
            rlist, _, _ = select.select([rd], [], [], min(0.5, left))
            if not rlist:
                if proc.poll() is not None:
                    break
                continue
            data = os.read(rd, 65536)
            if not data:
                break
            if total + len(data) > max_stdout:
                chunks.append(data[:max(0, max_stdout - total)]); trunc = True; proc.kill(); break
            chunks.append(data); total += len(data)
        rc = proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill(); proc.wait(timeout=1.0)
        except Exception:
            pass
        return 124, b"".join(chunks), True
    finally:
        if proc.stdout:
            proc.stdout.close()
    return rc, b"".join(chunks), trunc

def _win_git_scope(root):
    rc, out, _ = _win_git(root, ["rev-parse", "--show-toplevel"], timeout=5.0, max_stdout=16384)
    if rc != 0 or not out.strip():
        return None
    raw_top = out.decode("utf-8", errors="replace").strip()
    top = wsl_path(raw_top).resolve() if re.match(r"^[a-zA-Z]:[\\/]", raw_top) else Path(raw_top).resolve()
    try:
        rel_pfx = root.relative_to(top).as_posix()
        return top, ("" if rel_pfx == "." else rel_pfx)
    except ValueError:
        return None

def _strip_pfx(path_s, pfx):
    return path_s if not pfx else (path_s[len(pfx) + 1:] if path_s.startswith(pfx + "/") else None)

def _parse_numstat_win(raw, pfx):
    out, toks, i = {}, raw.split(b"\x00"), 0
    while i < len(toks):
        tok = toks[i]; i += 1
        if not tok:
            continue
        parts = tok.decode("utf-8", errors="replace").split("\t", 2)
        if len(parts) < 3:
            continue
        a_s, d_s, p_f = parts
        av = None if a_s == "-" else (int(a_s) if a_s.isdigit() else None)
        dv = None if d_s == "-" else (int(d_s) if d_s.isdigit() else None)
        if p_f == "" and i + 1 < len(toks):
            p_f = toks[i + 1].decode("utf-8", errors="replace"); i += 2
        m = _strip_pfx(p_f, pfx)
        if m is not None:
            out[m] = (av, dv)
    return out

def _parse_porcelain_win(raw, pfx):
    out, toks, i = [], raw.split(b"\x00"), 0
    while i < len(toks):
        tok = toks[i]; i += 1
        if len(tok) < 4:
            continue
        xy, p_s = tok[:2].decode("ascii", errors="replace"), tok[3:].decode("utf-8", errors="replace")
        if (xy[0] in ("R", "C") or xy[1] in ("R", "C")) and i < len(toks):
            i += 1
        m = _strip_pfx(p_s, pfx)
        if m is None:
            continue
        untracked = xy == "??"
        st = "A" if untracked else ("U" if ("U" in xy or xy in {"AA", "DD"}) else ("D" if "D" in xy else ("A" if "A" in xy else ("R" if "R" in xy else "M"))))
        out.append({"path": m, "status": st, "untracked": untracked})
    return out

def browse_workspace_win(args):
    root, win_root = _win_root(args.get("cwd"))
    show_hidden = bool(args.get("show_hidden"))
    target, cur_rel = _win_under(root, args.get("rel_dir") or "")
    if not target.is_dir():
        raise BridgeError("not_found", f"目录不存在：{cur_rel or '.'}")
    scanned = []
    with os.scandir(target) as it:
        for de in it:
            nm = de.name
            if nm == ".git" or (not show_hidden and nm.startswith(".")):
                continue
            try:
                lst = de.stat(follow_symlinks=False)
                if stat.S_ISLNK(lst.st_mode):
                    res = Path(de.path).resolve()
                    if res != root and root not in res.parents:
                        continue
                    st = res.stat()
                else:
                    st = lst
            except OSError:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if not is_dir and not stat.S_ISREG(st.st_mode):
                continue
            rel = Path(de.path).relative_to(root).as_posix()
            scanned.append((not is_dir, nm.lower(), {"name": nm, "path": rel, "kind": "directory" if is_dir else "file", "size": 0 if is_dir else int(st.st_size), "mtime_ms": int(st.st_mtime * 1000)}))
    scanned.sort(key=lambda x: (x[0], x[1]))
    total = len(scanned)
    parent = ("" if "/" not in cur_rel else cur_rel.rsplit("/", 1)[0]) if cur_rel else None
    return {"root": win_root, "dir": cur_rel, "parent": parent, "truncated": total > 400, "total": total, "entries": [x[2] for x in scanned[:400]]}

def read_workspace_file_win(args):
    root, _ = _win_root(args.get("cwd"))
    cap = max(4096, min(1024 * 1024, int(args.get("max_bytes") or (256 * 1024))))
    commit = str(args.get("commit") or "").strip()
    if commit:
        if any(c not in "0123456789abcdefABCDEF" for c in commit):
            raise BridgeError("bad_request", "无效的提交哈希")
        parts = _win_rel_parts(args.get("rel_path") or "")
        if not parts:
            raise BridgeError("bad_request", "缺少文件路径")
        clean_rel = "/".join(parts)
        sc = _win_git_scope(root)
        if not sc:
            raise BridgeError("not_found", "当前目录不是 Git 仓库")
        top, pfx = sc
        rc, raw, trunc = _win_git(top, ["show", f"{commit}:{f'{pfx}/{clean_rel}' if pfx else clean_rel}"], timeout=10.0, max_stdout=cap + 1)
        if rc != 0 and not trunc:
            raise BridgeError("not_found", f"提交 {commit[:8]} 中不存在文件 {clean_rel}")
        if len(raw) > cap:
            raw, trunc = raw[:cap], True
        nm, ext = Path(clean_rel).name, Path(clean_rel).suffix.lower()
        is_bin = b"\x00" in raw[:8192]
        return {"path": clean_rel, "name": nm, "size": len(raw), "mtime_ms": 0, "mime": mimetypes.guess_type(nm)[0] or "text/plain", "is_binary": is_bin, "is_image": False, "is_markdown": (not is_bin) and ext in _MARKDOWN_EXTS, "truncated": trunc, "text": "" if is_bin else raw.decode("utf-8", errors="replace")}
    target, clean_rel = _win_under(root, args.get("rel_path") or "")
    if not clean_rel or not target.is_file():
        raise BridgeError("not_found", f"文件不存在：{clean_rel}")
    st = target.stat()
    with target.open("rb") as fh:
        raw = fh.read(cap + 1)
    nm, ext = Path(clean_rel).name, Path(clean_rel).suffix.lower()
    mime = mimetypes.guess_type(nm)[0] or "text/plain"
    if ext in _SAFE_RASTER_EXTS:
        sniff = _sniff_raster_win(ext, raw[:32])
        if sniff:
            return {"path": clean_rel, "name": nm, "size": int(st.st_size), "mtime_ms": int(st.st_mtime * 1000), "mime": sniff, "is_binary": True, "is_image": True, "is_markdown": False, "truncated": False, "text": ""}
    trunc = len(raw) > cap
    raw = raw[:cap] if trunc else raw
    is_bin = b"\x00" in raw[:8192]
    return {"path": clean_rel, "name": nm, "size": int(st.st_size), "mtime_ms": int(st.st_mtime * 1000), "mime": mime, "is_binary": is_bin, "is_image": False, "is_markdown": (not is_bin) and ext in _MARKDOWN_EXTS, "truncated": (False if is_bin else trunc), "text": "" if is_bin else raw.decode("utf-8", errors="replace")}

def read_workspace_binary_win(args):
    root, _ = _win_root(args.get("cwd"))
    target, clean_rel = _win_under(root, args.get("rel_path") or "")
    ext = Path(clean_rel).suffix.lower()
    if ext not in _SAFE_RASTER_EXTS:
        raise BridgeError("forbidden", "仅允许预览安全光栅图片文件")
    if not target.is_file():
        raise BridgeError("not_found", f"文件不存在：{clean_rel}")
    if target.stat().st_size > 12 * 1024 * 1024:
        raise BridgeError("too_large", "图片超过 12MB 预览上限")
    data = target.read_bytes()
    mime = _sniff_raster_win(ext, data[:32])
    if not mime:
        raise BridgeError("bad_request", "图片文件头校验失败")
    return {"b64": base64.b64encode(data).decode("ascii"), "media": mime}

def list_files_win(args):
    root, _ = _win_root(args.get("cwd"))
    needle, lim = str(args.get("query") or "").strip().lower(), max(1, min(100, int(args.get("limit") or 50)))
    skip = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", "target"}
    res, visited = [], 0
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in skip and not d.startswith("."))
        rel_d = Path(dp).relative_to(root)
        for fn in sorted(fns):
            if fn.startswith("."):
                continue
            visited += 1
            if visited > 4000:
                return {"files": res}
            rel = (rel_d / fn).as_posix() if str(rel_d) != "." else fn
            if needle and needle not in rel.lower():
                continue
            res.append({"path": rel, "name": fn})
            if len(res) >= lim:
                return {"files": res}
    return {"files": res}

def git_status_win(args):
    root, _ = _win_root(args.get("cwd"))
    scope = str(args.get("scope") or "wt").strip() or "wt"
    sc = _win_git_scope(root)
    if not sc:
        return {"is_git_repo": False, "toplevel": "", "branch": "", "scope": scope, "files": [], "commits": [], "total_added": 0, "total_removed": 0, "total_files": 0, "truncated": False}
    top, pfx = sc
    p_args = ["--", f":(literal){pfx}"] if pfx else []
    rc_b, br_o, _ = _win_git(top, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0, max_stdout=4096)
    branch = br_o.decode("utf-8", errors="replace").strip() if rc_b == 0 else ""
    rc_l, lo_o, _ = _win_git(top, ["log", "-n", "20", "--format=%H%x1f%h%x1f%s%x1f%cr%x1f%an", *p_args], timeout=6.0, max_stdout=65536)
    commits = [{"sha": ps[0], "short": ps[1], "subject": ps[2], "time": ps[3], "author": ps[4]} for ln in (lo_o.decode("utf-8", errors="replace").splitlines() if rc_l == 0 else ()) for ps in [ln.split("\x1f")] if len(ps) >= 5]
    files, total_files, trunc = [], 0, False
    if scope.startswith("commit:"):
        sha = scope.split(":", 1)[1].strip()
        if not sha or any(c not in "0123456789abcdefABCDEF" for c in sha):
            raise BridgeError("bad_request", f"无效的提交哈希：{sha}")
        rc_s, ns_o, _ = _win_git(top, ["show", "--numstat", "-z", "--no-textconv", "--format=", sha, *p_args])
        rc_n, st_o, _ = _win_git(top, ["show", "--name-status", "-z", "--no-textconv", "--format=", sha, *p_args])
        stats = _parse_numstat_win(ns_o, pfx) if rc_s == 0 else {}
        toks, i = (st_o.split(b"\x00") if rc_n == 0 else []), 0
        while i < len(toks):
            cb = toks[i]; i += 1
            code = cb.decode("ascii", errors="replace").strip()
            if not code or i >= len(toks):
                continue
            if code[0] in ("R", "C") and i + 1 < len(toks):
                fp_s = toks[i + 1].decode("utf-8", errors="replace"); i += 2
            else:
                fp_s = toks[i].decode("utf-8", errors="replace"); i += 1
            m = _strip_pfx(fp_s, pfx)
            if m is not None:
                av, dv = stats.get(m, (None, None))
                files.append({"path": m, "status": code[:1] if code[:1] in {"A", "D", "R", "C", "M", "T"} else "M", "untracked": False, "added": av, "removed": dv})
        total_files = len(files)
        if total_files > 500:
            trunc, files = True, files[:500]
    else:
        rc_st, st_o, st_tr = _win_git(top, ["status", "--porcelain=v1", "-z", "-uall", *p_args])
        rc_h, _, _ = _win_git(top, ["rev-parse", "--verify", "HEAD"], timeout=4.0, max_stdout=256)
        rc_nm, nm_o, _ = _win_git(top, ["diff", "--numstat", "-z", "--no-textconv", "HEAD" if rc_h == 0 else "--cached", *p_args])
        stats = _parse_numstat_win(nm_o, pfx) if rc_nm == 0 else {}
        parsed = _parse_porcelain_win(st_o, pfx) if (rc_st == 0 or st_tr) else []
        total_files = len(parsed)
        if total_files > 500 or st_tr:
            trunc, parsed = True, parsed[:500]
        for row in parsed:
            p_s = row["path"]; av, dv = stats.get(p_s, (None, None))
            if row["untracked"] and av is None:
                try:
                    up, _ = _win_under(root, p_s)
                    if up.is_file() and up.stat().st_size <= 2 * 1024 * 1024:
                        raw_u = up.read_bytes()
                        if b"\x00" not in raw_u[:8192]:
                            av, dv = raw_u.count(b"\n") + (1 if raw_u and not raw_u.endswith(b"\n") else 0), 0
                except (OSError, BridgeError):
                    pass
            files.append({"path": p_s, "status": row["status"], "untracked": row["untracked"], "added": av, "removed": dv})
    return {
        "is_git_repo": True, "toplevel": str(top), "branch": branch, "scope": scope, "files": files, "commits": commits,
        "total_added": sum(int(f["added"]) for f in files if isinstance(f.get("added"), int)),
        "total_removed": sum(int(f["removed"]) for f in files if isinstance(f.get("removed"), int)),
        "total_files": total_files, "truncated": trunc,
    }

def git_diff_win(args):
    root, _ = _win_root(args.get("cwd"))
    sc = _win_git_scope(root)
    if not sc:
        raise BridgeError("not_found", "当前目录不是 Git 仓库")
    top, pfx = sc
    clean_p = "/".join(_win_rel_parts(args.get("path") or "")) if str(args.get("path") or "").strip() else ""
    target = f"{pfx}/{clean_p}" if (pfx and clean_p) else (clean_p or pfx)
    p_args = ["--", f":(literal){target}"] if target else []
    commit = str(args.get("commit") or "").strip()
    cap = max(8192, min(1024 * 1024, int(args.get("max_bytes") or (256 * 1024))))
    if commit:
        if any(c not in "0123456789abcdefABCDEF" for c in commit):
            raise BridgeError("bad_request", "无效的提交哈希")
        rc, raw, tr = _win_git(top, ["show", "--no-ext-diff", "--no-textconv", "--format=", commit, *p_args], timeout=12.0, max_stdout=cap + 1)
        if rc != 0 and not tr:
            raise BridgeError("not_found", f"无法读取提交 Diff：{commit}")
        patch = raw[:cap].decode("utf-8", errors="replace")
        return {"path": clean_p, "commit": commit, "patch": patch, "is_binary": "Binary files " in patch or "GIT binary patch" in patch, "truncated": tr or len(raw) > cap}
    rc_h, _, _ = _win_git(top, ["rev-parse", "--verify", "HEAD"], timeout=4.0, max_stdout=256)
    rc, raw, tr = _win_git(top, ["diff", "--no-ext-diff", "--no-textconv", "HEAD" if rc_h == 0 else "--cached", *p_args], timeout=12.0, max_stdout=cap + 1)
    if rc != 0 and not tr:
        raise BridgeError("io_error", "读取工作区 Git Diff 失败")
    patch, is_tr = raw[:cap].decode("utf-8", errors="replace"), (tr or len(raw) > cap)
    if not patch.strip() and clean_p:
        rc_s, st_o, _ = _win_git(top, ["status", "--porcelain=v1", "-z", "-uall", "--", f":(literal){target}"], timeout=6.0, max_stdout=16384)
        if any(e["path"] == clean_p and e["untracked"] for e in (_parse_porcelain_win(st_o, pfx) if rc_s == 0 else [])):
            up, _ = _win_under(root, clean_p)
            if up.is_file():
                u_raw = up.read_bytes()[:cap + 1]
                if b"\x00" in u_raw[:8192]:
                    return {"path": clean_p, "commit": "", "patch": "", "is_binary": True, "truncated": False}
                lns = u_raw[:cap].decode("utf-8", errors="replace").splitlines()
                hdr = [f"diff --git a/{clean_p} b/{clean_p}", "new file mode 100644", "--- /dev/null", f"+++ b/{clean_p}", f"@@ -0,0 +1,{len(lns)} @@"]
                return {"path": clean_p, "commit": "", "patch": "\n".join(hdr + [f"+{x}" for x in lns]), "is_binary": False, "truncated": len(u_raw) > cap}
    return {"path": clean_p, "commit": "", "patch": patch, "is_binary": "Binary files " in patch or "GIT binary patch" in patch, "truncated": is_tr}

def mkdir_win(args):
    parent_p, parent_win = _win_root(str(args.get("parent") or "").strip() or user_home_win())
    name = str(args.get("name") or "").strip()
    if not name or name in {".", ".."} or any(c in name for c in "/\\\x00:"):
        raise BridgeError("bad_request", "无效的目录名")
    (parent_p / name).mkdir(parents=True, exist_ok=True)
    return {"path": ntpath.join(parent_win, name)}

def write_upload_win(args):
    raw_name = ntpath.basename(str(args.get("name") or "image.png").replace("\x00", "")).strip()
    clean = raw_name[:160] if raw_name and raw_name not in {".", ".."} else "image.png"
    ext = Path(clean).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        raise BridgeError("unsupported_media_type", "仅支持常见图片格式")
    data = base64.b64decode(args.get("b64") or "")
    if not data or len(data) > 20 * 1024 * 1024 or not _sniff_raster_win(ext, data[:32]):
        raise BridgeError("bad_request", "图片为空、过大或格式无效")
    rel_win = ntpath.join(user_home_win(), ".cache", "akashic-herdr", "uploads", secrets.token_hex(6), clean)
    dest = wsl_path(rel_win)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return {"path": rel_win}

def read_image_win(args):
    raw = str(args.get("path") or "").strip()
    if not raw or not re.match(r"^[a-zA-Z]:[\\/]", raw):
        raise BridgeError("bad_request", "Windows 图片读取需要盘符绝对路径")
    ext = Path(raw.replace("\\", "/")).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        raise BridgeError("forbidden", "仅允许读取图片文件")
    target, home_p = wsl_path(ntpath.normpath(raw)).resolve(), wsl_path(user_home_win()).resolve()
    if target != home_p and home_p not in target.parents:
        raise BridgeError("forbidden", "拒绝读取 Windows 用户目录之外的图片")
    if not target.is_file() or target.stat().st_size > 20 * 1024 * 1024:
        raise BridgeError("not_found", "图片不存在或过大")
    data = target.read_bytes()
    if not _sniff_raster_win(ext, data[:32]):
        raise BridgeError("forbidden", "文件内容不是有效图片")
    return {"b64": base64.b64encode(data).decode("ascii")}

def file_stat_win(args):
    raw = str(args.get("path") or "").strip()
    if re.match(r"^[a-zA-Z]:[\\/]", raw):
        try:
            st = wsl_path(ntpath.normpath(raw)).stat()
        except FileNotFoundError:
            return {}
        if not stat.S_ISREG(st.st_mode):
            raise BridgeError("bad_request", "done_file 需要普通文件")
        return {"mtime_ms": st.st_mtime_ns // 1000000, "mtime_ns": st.st_mtime_ns, "size": st.st_size}
    return read_transcript(args, "file_stat")


def list_dirs_win(args):
    home_win = user_home_win()
    raw_path = str(args.get("path") or "").strip() or home_win
    if not re.match(r"^[a-zA-Z]:[\\/]", raw_path):
        raise BridgeError("bad_request", "Windows 宿主需要盘符绝对路径（如 E:\\project）")
    win_cur = ntpath.normpath(raw_path)
    p = wsl_path(win_cur)
    if not p.is_dir():
        raise BridgeError("not_found", f"目录不存在：{win_cur}")
    entries = []
    for child in sorted(p.iterdir(), key=lambda x: x.name.lower()):
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir():
                entries.append({"name": child.name, "path": ntpath.join(win_cur, child.name)})
        except OSError:
            continue
    is_git, branch = False, ""
    cur_p = p
    for _ in range(10):
        gd = cur_p / ".git"
        if gd.exists():
            is_git = True
            try:
                head_p = gd / "HEAD" if gd.is_dir() else None
                if head_p and head_p.is_file():
                    htxt = head_p.read_text(encoding="utf-8", errors="replace").strip()
                    branch = htxt[16:].strip() if htxt.startswith("ref: refs/heads/") else htxt[:12]
            except OSError:
                pass
            break
        if cur_p.parent == cur_p or str(cur_p).startswith("/mnt/") and len(cur_p.parts) <= 3:
            break
        cur_p = cur_p.parent
    parent_win = ntpath.dirname(win_cur) or win_cur
    return {"path": win_cur, "parent": parent_win, "home": home_win, "is_git_repo": is_git, "git_branch": branch, "entries": entries}


_SUB_LOCK = threading.Lock()
_SUB_COND = threading.Condition()
_SUB_STARTED = False
_STOP_SUB = threading.Event()
_WAKE_SUB = False


def _wake_sub():
    global _WAKE_SUB
    with _SUB_COND:
        _WAKE_SUB = True
        _SUB_COND.notify_all()


def _wait_sub_retry(seconds):
    global _WAKE_SUB
    with _SUB_COND:
        if _STOP_SUB.is_set():
            return False
        if _WAKE_SUB:
            _WAKE_SUB = False
            return True
        _SUB_COND.wait(timeout=seconds)
        if _WAKE_SUB:
            _WAKE_SUB = False
            return True
        return False


def _extract_sub_topology(snap):
    pane_ids, seen = [], set()
    ws_ids, tab_ids = set(), set()
    for ag in (snap or {}).get("agents") or []:
        if isinstance(ag, dict) and isinstance(ag.get("pane_id"), str):
            pid = ag["pane_id"].strip()
            if pid and pid not in seen:
                seen.add(pid)
                pane_ids.append(pid)
    for pane in (snap or {}).get("panes") or []:
        if isinstance(pane, dict) and isinstance(pane.get("pane_id"), str):
            pid = pane["pane_id"].strip()
            if pid and pid not in seen:
                seen.add(pid)
                pane_ids.append(pid)
    for ws in (snap or {}).get("workspaces") or []:
        if isinstance(ws, dict) and isinstance(ws.get("workspace_id"), str):
            ws_ids.add(ws["workspace_id"].strip())
    for tab in (snap or {}).get("tabs") or []:
        if isinstance(tab, dict) and isinstance(tab.get("tab_id"), str):
            tab_ids.add(tab["tab_id"].strip())
    return pane_ids, seen, ws_ids, tab_ids


def start_sub(args):
    global _SUB_STARTED
    with _SUB_LOCK:
        if _SUB_STARTED:
            return {"ok": True, "already_started": True}
        _SUB_STARTED = True
    ev_kinds = [str(k) for k in (args.get("event_kinds") or []) if isinstance(k, str) and k]
    pane_kinds = [str(k) for k in (args.get("pane_event_kinds") or []) if isinstance(k, str) and k]
    topo_names = {str(k) for k in (args.get("pane_topology_events") or []) if isinstance(k, str) and k}

    def _loop():
        include_panes = True
        backoff = 2.0
        while not _STOP_SUB.is_set():
            proc = None
            try:
                pane_ids, sub_panes, sub_ws, sub_tabs = [], set(), set(), set()
                if include_panes and pane_kinds:
                    try:
                        raw_snap = (call("session.snapshot", {}, 5, "sub-snap") or {}).get("snapshot")
                        pane_ids, sub_panes, sub_ws, sub_tabs = _extract_sub_topology(raw_snap)
                    except BridgeError as exc:
                        if exc.code in ("herdr_unavailable", "timeout"):
                            raise
                        include_panes = False
                    except Exception:
                        include_panes = False
                subs = [{"type": k} for k in ev_kinds]
                if include_panes:
                    for pid in pane_ids:
                        for k in pane_kinds:
                            subs.append({"type": k, "pane_id": pid})
                proc = subprocess.Popen(
                    [BINARY, "--session", SESSION, "remote-api-bridge"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                req = (json.dumps({"id": "sub", "method": "events.subscribe", "params": {"subscriptions": subs}}) + "\n").encode("utf-8")
                proc.stdin.write(req)
                proc.stdin.flush()
                rd = proc.stdout.fileno()
                rlist, _, _ = select.select([rd], [], [], 5.0)
                if not rlist:
                    raise TimeoutError("windows subscribe ack timeout")
                ack_raw = proc.stdout.readline()
                if not ack_raw:
                    raise RuntimeError("windows subscribe ack empty")
                ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
                if ack.get("error"):
                    err = ack["error"]
                    code = str(err.get("code") or "subscribe_failed")
                    if include_panes and pane_ids and code in ("pane_not_found", "invalid_request"):
                        include_panes = False
                        continue
                    raise RuntimeError(f"{code}:{err.get('message') or 'subscribe failed'}")
                retry = None if include_panes else time.monotonic() + 5.0
                include_panes = True
                backoff = 2.0
                _emit({"kind": "ready"})
                while not _STOP_SUB.is_set():
                    wait_s = 1.0 if retry is None else min(1.0, max(0.1, retry - time.monotonic()))
                    rlist, _, _ = select.select([rd], [], [], wait_s)
                    if retry is not None and time.monotonic() >= retry:
                        break
                    if not rlist:
                        continue
                    raw = proc.stdout.readline()
                    if not raw:
                        break
                    try:
                        ev = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and isinstance(ev.get("event"), str):
                        _emit({"kind": "event", "payload": ev})
                        ev_name = ev["event"]
                        if ev_name in topo_names or ev_name.replace(".", "_") in topo_names:
                            try:
                                nxt_snap = (call("session.snapshot", {}, 5, "sub-snap") or {}).get("snapshot")
                                _, nxt_panes, nxt_ws, nxt_tabs = _extract_sub_topology(nxt_snap)
                            except Exception:
                                break
                            if nxt_panes != sub_panes:
                                break
                            sub_ws, sub_tabs = nxt_ws, nxt_tabs
            except Exception as exc:
                _emit({"kind": "sub_error", "message": str(exc)})
                woken = _wait_sub_retry(backoff)
                backoff = 2.0 if woken else min(30.0, backoff * 2.0)
            finally:
                if proc is not None:
                    for stream in (proc.stdin, proc.stdout):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except OSError:
                            pass

    threading.Thread(target=_loop, daemon=True).start()
    return {"ok": True}


def dispatch(request, request_id):
    args = request.get("params") or {}
    op = request.get("op")
    if op == "start_sub":
        return start_sub(args)
    if op == "wake_sub":
        _wake_sub()
        return {"ok": True}
    if op == "rpc":
        return call(args.get("method"), args.get("params") or {}, args.get("timeout", 10), request_id)
    if op == "ensure_server":
        # 仅核验明确指定的既有会话，不会启动或替换服务。
        return call("ping", {}, 3, request_id)
    if op == "model_catalog":
        return probe_model_catalog(args.get("kind"))
    if op == "list_commands":
        return {"commands": list_commands_win(args)}
    if op == "search_transcripts":
        return {"snippets": search_transcripts_win(args, request_id)}
    if op == "list_prs":
        return {"prs": list_prs_win(args)}
    if op == "list_dirs":
        return list_dirs_win(args)
    if op == "mkdir":
        return mkdir_win(args)
    if op == "write_upload":
        return write_upload_win(args)
    if op == "read_image":
        return read_image_win(args)
    if op == "list_files":
        return list_files_win(args)
    if op == "browse_workspace":
        return browse_workspace_win(args)
    if op == "read_workspace_file":
        return read_workspace_file_win(args)
    if op == "read_workspace_binary":
        return read_workspace_binary_win(args)
    if op == "git_status":
        return git_status_win(args)
    if op == "git_diff":
        return git_diff_win(args)
    if op == "locate_transcript":
        if (args.get("agent") or "").lower() == "agy":
            return {"path": locate_agy(args, request_id)}
        return {"path": locate_codex(args, request_id)}
    if op == "read_agy_full":
        return read_agy_full(args)
    if op == "file_stat":
        return file_stat_win(args)
    if op in {"read_slice", "read_tail"}:
        return read_transcript(args, op)
    raise BridgeError("not_supported", "Windows 宿主暂不支持此文件或集成功能")

_EMIT_LOCK = threading.Lock()
_INFLIGHT = threading.BoundedSemaphore(16)


def _emit(payload):
    with _EMIT_LOCK:
        print(json.dumps(payload), flush=True)


def _handle_req(req):
    rid = req["id"]
    response = {"kind": "res", "id": rid}
    try:
        response["result"] = dispatch(req, rid)
    except BridgeError as exc:
        response["error"] = {"code": exc.code, "message": str(exc)}
    except (TypeError, ValueError, AttributeError):
        response["error"] = {"code": "bad_request", "message": "无效的 Windows Herdr 请求"}
    except (OSError, subprocess.SubprocessError, RuntimeError):
        response["error"] = {"code": "transcript_unavailable", "message": "无法读取 Windows 会话日志"}
    finally:
        _INFLIGHT.release()
    _emit(response)


try:
    with ThreadPoolExecutor(max_workers=4) as _pool:
        for line in sys.stdin:
            try:
                req = json.loads(line)
            except ValueError:
                continue
            if not isinstance(req, dict) or not isinstance(req.get("id"), str):
                continue
            if not _INFLIGHT.acquire(blocking=False):
                _emit({"kind": "res", "id": req["id"], "error": {"code": "busy", "message": "Windows 宿主并发请求过多，请稍后重试"}})
                continue
            _pool.submit(_handle_req, req)
finally:
    _STOP_SUB.set()
    with _SUB_COND:
        _SUB_COND.notify_all()
'''
