"""Native commands preserve IPC failures and request boundaries."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from mcp.types import TextContent

from mcp_telegram.daemon_client import DaemonFailureKind, DaemonNotRunningError
from mcp_telegram.tools import _base


@pytest.mark.parametrize(
    ("method", "kind", "code", "message"),
    [
        ("manage_contact", "not_running", "daemon_not_running", "Telegram backend is not running"),
        ("manage_contact_note", "connect_timeout", "daemon_connect_timeout", "connection was not established"),
        (
            "manage_contact",
            "response_timeout",
            "contact_completion_unconfirmed",
            "operation with the same operation key",
        ),
        (
            "manage_contact_note",
            "response_timeout",
            "contact_note_completion_unconfirmed",
            "operation using the same operation key",
        ),
        (
            "manage_folder",
            "response_timeout",
            "folder_completion_unconfirmed",
            "operation using the same operation key",
        ),
    ],
)
async def test_native_management_ipc_errors(
    monkeypatch: pytest.MonkeyPatch, method: str, kind: DaemonFailureKind, code: str, message: str
) -> None:
    @asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        raise DaemonNotRunningError("failure", kind=kind)
        yield

    monkeypatch.setattr(_base, "daemon_connection", connection)
    result = await _base.native_management_request(_base.ToolArgs(), method)
    assert isinstance(result, _base.ToolResult)
    assert result.error_code == code
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert message in content.text


async def test_native_management_request_and_response(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[dict[str, object]] = []

    class Connection:
        async def request(self, payload: dict[str, object]) -> dict[str, object]:
            requests.append(payload)
            return {"ok": True, "request_id": "private", "outcome": "acknowledged"}

    @asynccontextmanager
    async def connection() -> AsyncIterator[Connection]:
        yield Connection()

    monkeypatch.setattr(_base, "daemon_connection", connection)
    result = await _base.native_management_request(_base.ToolArgs(timezone="UTC"), "manage_folder")
    assert requests == [{"method": "manage_folder"}]
    assert result == {"ok": True, "outcome": "acknowledged"}
