"""Exercise request permissions and boot fencing through an isolated Host Bridge socket."""

from __future__ import annotations

import asyncio
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory

import grpc

from plugins.host_execution.bridge import transport
from plugins.host_execution.bridge.client import HostBridgeShellProcessManager
from plugins.host_execution.bridge.factory import HostBridgeRpcError
from plugins.host_execution.bridge.server import HostBridgeService
from plugins.host_execution.contract import ExecutionResult


async def execute(client: HostBridgeShellProcessManager, workdir: Path,
                  owner: str, argv: list[str]) -> ExecutionResult:
    return await client.exec_command(
        command="lease probe", argv=argv, cwd=workdir, env={}, tty=False,
        yield_time_ms=2_000, max_output_tokens=128, hard_timeout_s=10,
        owner_session_key=owner,
    )


async def probe() -> None:
    with TemporaryDirectory(prefix="hb-lease-", dir="/tmp") as directory:
        root = Path(directory)
        token = secrets.token_hex(16)
        socket = root / "bridge.sock"
        release, toolchain = "a" * 40, "b" * 64
        service = HostBridgeService(
            token=token, lease_timeout_s=10, artifact_root=root / "artifacts",
            release_commit=release, toolchain_digest=toolchain,
            runtime_checkout=Path.cwd(), bridge_python=Path(sys.executable),
        )
        server = transport.Server(service)
        await server.start(socket)
        client = HostBridgeShellProcessManager(socket, "initial", token, release, toolchain)
        successor = HostBridgeShellProcessManager(socket, "successor", token, release, toolchain)
        try:
            await client.claim_boot()
            normal_command = [sys.executable, "-c", "print('lease still active')"]
            initial = await execute(client, root, "owner:first", normal_command)
            assert initial.exit_code == 0, initial

            # A real process launch failure after this manager has registered.
            denied_program = root / "no-execute"
            denied_program.write_text("#!/bin/sh\nexit 0\n")
            denied_program.chmod(0o600)
            try:
                await execute(client, root, "owner:first", [str(denied_program)])
            except HostBridgeRpcError as error:
                assert error.method == "Exec" and error.code == grpc.StatusCode.PERMISSION_DENIED, error
            else:
                raise AssertionError("Non-executable program unexpectedly ran")

            sibling = await execute(client, root, "owner:sibling", normal_command)
            assert sibling.exit_code == 0 and sibling.output == b"lease still active\n", sibling

            # A real ownership change must still fence the already-open client.
            claim = await successor.claim_boot()
            assert claim["previousBootId"] == "initial" and claim["cleanedManagerCount"] == 1, claim
            marker = root / "stale-boot-wrote"
            try:
                await execute(client, root, "owner:sibling", [sys.executable, "-c",
                              f"from pathlib import Path; Path({str(marker)!r}).touch()"])
            except HostBridgeRpcError as error:
                assert error.code == grpc.StatusCode.PERMISSION_DENIED, error
            else:
                raise AssertionError("Stale boot unexpectedly executed a command")
            assert not marker.exists()

            async with asyncio.timeout(5):
                while True:
                    try:
                        await client.active_execution_ids()
                    except HostBridgeRpcError as error:
                        assert error.code == grpc.StatusCode.PERMISSION_DENIED, error
                        if error.method == "Heartbeat":
                            break
                    else:
                        raise AssertionError("Stale boot unexpectedly queried executions")
                    await asyncio.sleep(0.05)

            fresh = await execute(successor, root, "owner:sibling", normal_command)
            assert fresh.exit_code == 0, fresh
            report = await successor.shutdown()
            assert not report.failures, report
        finally:
            try:
                await client.close_transport()
                await successor.close_transport()
                await service.shutdown()
            finally:
                await server.stop()


if __name__ == "__main__":
    asyncio.run(probe())
    print("PASS: request permission denied, sibling execution survived, and stale boot was fenced")
