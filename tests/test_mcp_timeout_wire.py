from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import cast

import pytest
from devtools.mcp_client.client import HttpMcpClient, McpClientError

from mcp_telegram import server
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from tests.test_mcp_account_protection import _install_daemon_socket, _local_daemon


@pytest.mark.asyncio
async def test_timeout_across_official_http_and_real_daemon(  # noqa: PLR0915, PLR0914
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon, conn, feedback, _ = _local_daemon(tmp_path, object())
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.commit()
    daemon.self_id = 42
    await daemon._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    original = daemon._list_dialogs
    delayed = False
    release = asyncio.Event()

    async def list_dialogs(req: dict[str, object]) -> dict[str, object]:
        if delayed:
            await release.wait()
        return cast(dict[str, object], await original(req))

    async def entity_info(_req: dict[str, object]) -> dict[str, object]:
        await release.wait()
        return {"ok": False}

    monkeypatch.setattr(daemon, "_list_dialogs", list_dialogs)
    monkeypatch.setattr(daemon, "_get_entity_info", entity_info)
    monkeypatch.setattr("mcp_telegram.tools.entity_info.ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS", 0.08)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    monkeypatch.setattr(server, "_TOOL_CALL_TIMEOUT_SECONDS", 0.15)
    socket_path = tmp_path / "daemon.sock"
    _install_daemon_socket(monkeypatch, socket_path)
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = cast(int, port_socket.getsockname()[1])
    stop = asyncio.Event()
    http_task: asyncio.Task[None] | None = None
    try:
        async with await asyncio.start_unix_server(daemon.handle_client, path=socket_path):
            http_task = asyncio.create_task(server.run_mcp_http_server(port=port, stop_event=stop))
            async with asyncio.timeout(5):
                while True:
                    try:
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                        del reader
                        break
                    except OSError:
                        await asyncio.sleep(0.01)
            url = f"http://127.0.0.1:{port}/mcp"
            async with HttpMcpClient(url, timeout_seconds=2) as client:
                result = await client.call_tool("list_dialogs")
                assert result["isError"] is False
                entity = await client.call_tool("get_entity_info", {"exact_entity_id": 42})
                assert entity["structuredContent"]["error"]["code"] == "local_read_unavailable"
                delayed = True
                result = await client.call_tool("list_dialogs")
                error = cast(dict[str, object], result["structuredContent"]["error"])
                assert result["isError"] is True
                assert error["code"] == "local_read_unavailable"
                assert "Retry the read" in cast(str, error["action"])
                assert result["structuredContent"]["account_protection"]["status"] == "unavailable"
            async with HttpMcpClient(url, timeout_seconds=2) as client:
                client._timeout_seconds = 0.05
                with pytest.raises(McpClientError, match="tools/call timed out"):
                    await client.call_tool("list_dialogs")
            release.set()
    finally:
        release.set()
        stop.set()
        if http_task is not None:
            await http_task
        conn.close()
        feedback.close()
