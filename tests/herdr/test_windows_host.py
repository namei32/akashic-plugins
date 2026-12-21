from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from agent.plugin_composition import CompositionRoot, Context, PluginRuntime
from plugins.herdr import dashboard
from plugins.herdr.contract import HERDR_SERVICE
from plugins.herdr.machines import MachineRegistry
from plugins.herdr.plugin import HerdrConfig
from plugins.herdr.protocol import HerdrError, MachineConfig
from plugins.herdr.service import HerdrService
from plugins.host_execution.contract import PROCESS_STREAMS
from plugins.host_execution.process_runtime import ShellProcessManager
from plugins.host_execution.processes import PluginProcesses, PluginProcessStreams


@pytest.fixture
def native_bridge(tmp_path: Path) -> Path:
    binary = tmp_path / "Windows Herdr" / "herdr.exe"
    binary.parent.mkdir()
    binary.write_text(
        '''#!/usr/bin/python3
import json, select, sys
from pathlib import Path
assert sys.argv[1:] == ["--session", "research", "remote-api-bridge"]
request = json.loads(sys.stdin.buffer.readline())
# Reproduce official bridge's half-close behavior.
if select.select([sys.stdin.buffer], [], [], .02)[0]:
    sys.exit(0)
method = request["method"]
with Path(__file__).with_suffix(".calls").open("a") as log:
    print(method, file=log)
result = {}
if method == "session.snapshot":
    result = {"snapshot": {
        "workspaces": [{"workspace_id": "w1", "label": "Research", "cwd": r"D:\\sample\\project"}],
        "tabs": [{"tab_id": "w1:t2", "workspace_id": "w1", "label": "Codex"}],
        "panes": [{"pane_id": "w1:p2", "tab_id": "w1:t2", "agent": "codex"}],
    }}
elif method == "pane.read":
    result = {"read": {"text": "PowerShell ready", "revision": 42}}
elif method == "pane.send_text":
    if request["params"]["text"] == "lost-reply":
        sys.exit(0)
    assert request["params"] == {"pane_id": "w1:p2", "text": "Write-Output '科研'"}
print(json.dumps({"id": request["id"], "result": result}), flush=True)
''', encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary


def test_windows_host_config_is_opt_in_and_not_web_writable(tmp_path: Path) -> None:
    assert HerdrConfig().windows_host is None
    assert MachineRegistry(tmp_path).get("windows-host") is None
    for binary, session in [("herdr.exe", "research"), ("/mnt/c/../herdr.exe", "research"), ("/mnt/c/herdr.exe", "--help")]:
        with pytest.raises(ValidationError):
            HerdrConfig.model_validate({"windows_host": {"binary": binary, "session": session}})
    machine = MachineConfig("windows-host", "Windows", "windows_host", session="research", herdr_bin="/mnt/c/herdr.exe")
    registry = MachineRegistry(tmp_path, windows_host=machine)
    with pytest.raises(HerdrError, match="服务端配置"):
        registry.upsert({"id": "Windows-Host", "ssh_target": "elsewhere"})
    with pytest.raises(HerdrError, match="服务端配置"):
        registry.remove(machine.id)
    with pytest.raises(HerdrError):
        registry.upsert({"id": "spoof", "transport": "windows_host", "herdr_bin": "/mnt/c/herdr.exe"})
    registry.upsert({"id": "other", "ssh_target": "elsewhere"})
    assert all(row["id"] != machine.id for row in json.loads((tmp_path / "machines.json").read_text()))
    registry.load()
    assert registry.get(machine.id) == machine
    MachineRegistry(tmp_path).upsert({"id": machine.id, "ssh_target": "existing"})
    with pytest.raises(HerdrError, match="已被现有机器使用"):
        MachineRegistry(tmp_path, windows_host=machine)


@asynccontextmanager
async def connected_dashboard(binary: Path, data_root: Path):
    machine = MachineConfig("windows-host", "Windows", "windows_host", session="research", herdr_bin=str(binary))
    service = HerdrService(data_root, local_socket=str(data_root / "unused.sock"), windows_host=machine)
    root = CompositionRoot("herdr-windows-test")
    processes = PluginProcesses(factory=ShellProcessManager)
    streams = PluginProcessStreams(processes)
    app = FastAPI()

    async def provide(ctx: Context) -> None:
        await ctx.provide(PROCESS_STREAMS, streams)
        await ctx.provide(HERDR_SERVICE, service)

    async def attach(ctx: Context) -> None:
        service.attach_process_streams(ctx, ctx.require(PROCESS_STREAMS))
        dashboard.register(app, ctx)  # type: ignore[arg-type]
        await ctx.effect(lambda: service.detach_process_streams, label="detach")

    await root.mount(provide, name="host-execution")
    await root.mount(
        attach, name="herdr", inject=(PROCESS_STREAMS, HERDR_SERVICE),
        runtime=PluginRuntime("herdr", "test", data_root, data_root, data_root, {}),
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield service, client
    finally:
        await service.close()
        await root.dispose()
        await processes.close()


async def read_windows(client: AsyncClient) -> dict:
    response = await client.get("/api/dashboard/herdr/fleet", params={"refresh": True})
    assert response.status_code == 200, response.text
    machine = next(row for row in response.json()["machines"] if row["id"] == "windows-host")
    assert machine["online"], machine.get("error")
    project = next(row for row in machine["projects"] if row["label"] == "Research")
    codex = next(row for row in project["sessions"] if row["title"] == "Codex")
    screen = await client.get("/api/dashboard/herdr/screen", params={"machine_id": machine["id"], "pane_id": codex["pane_id"]})
    assert screen.status_code == 200, screen.text
    assert "text" in screen.json()
    return project


@pytest.mark.asyncio
async def test_windows_dashboard_read_and_input(native_bridge: Path, tmp_path: Path) -> None:
    async with connected_dashboard(native_bridge, tmp_path / "data") as (service, client):
        project = await read_windows(client)
        assert project["cwd"] == r"D:\sample\project"
        assert await service.ensure_machine_mcp_assets("windows-host") == ""
        windows = service._client_for("windows-host")
        await asyncio.gather(windows.ensure_server(), windows.snapshot())
        params = {"machine_id": "windows-host", "pane_id": "w1:p2"}
        response = await client.post("/api/dashboard/herdr/terminal/input", json={**params, "text": "Write-Output '科研'"})
        assert response.status_code == 200, response.text
        response = await client.post("/api/dashboard/herdr/terminal/input", json={**params, "text": "lost-reply"})
        assert response.status_code == 503 and "未自动重试" in response.text
        with pytest.raises(HerdrError) as unsupported:
            await windows.call("server.stop")
        assert unsupported.value.code == "not_supported"
        calls = native_bridge.with_suffix(".calls").read_text().splitlines()
        assert calls[-3:] == ["pane.send_text", "pane.send_keys", "pane.send_text"]


@pytest.mark.asyncio
async def test_windows_host_requires_managed_process_stream(tmp_path: Path) -> None:
    machine = MachineConfig("windows-host", "Windows", "windows_host", session="research", herdr_bin="/mnt/c/herdr.exe")
    service = HerdrService(tmp_path, windows_host=machine)
    try:
        machine_snapshot = await service.refresh_machine(machine.id)
        assert not machine_snapshot["online"]
        assert "需启用受管宿主进程流" in machine_snapshot["error"]
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("HERDR_WINDOWS_READONLY_BINARY"), reason="需手动指定现有 Windows research 会话；只读")
async def test_real_windows_research_read_only(tmp_path: Path) -> None:
    binary = Path(os.environ["HERDR_WINDOWS_READONLY_BINARY"])
    async with connected_dashboard(binary, tmp_path / "data") as (_, client):
        project = await read_windows(client)
        assert {"Codex", "Gemini"} <= {row["title"] for row in project["sessions"]}
        assert {"w1:p1", "w1:p2", "w1:p3"} <= {row["pane_id"] for row in project["sessions"]}
