"""WSL 通过 Herdr 自带的 stdio 桥连接同机 Windows 会话；不创建网络监听。"""

# 由宿主的 PROCESS_STREAMS 托管。Herdr 的 API 每连接只接受一个请求，
# 因此每次请求单独启动原生客户端；不能对失败的写操作自动重发。
WINDOWS_BRIDGE_SCRIPT = r'''
import json
import os
import select
import subprocess
import sys
import time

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

def dispatch(request, request_id):
    args = request.get("params") or {}
    op = request.get("op")
    if op == "rpc":
        return call(args.get("method"), args.get("params") or {}, args.get("timeout", 10), request_id)
    if op == "ensure_server":
        # 仅核验明确指定的既有会话，不会启动或替换服务。
        return call("ping", {}, 3, request_id)
    if op == "model_catalog":
        return {"state": "unavailable", "models": []}
    if op == "locate_transcript":
        return {"path": None}
    raise BridgeError("not_supported", "Windows 宿主只接 Herdr 终端，暂不支持此文件或集成功能")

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
    except (TypeError, ValueError):
        response["error"] = {"code": "bad_request", "message": "无效的 Windows Herdr 请求"}
    print(json.dumps(response), flush=True)
'''
