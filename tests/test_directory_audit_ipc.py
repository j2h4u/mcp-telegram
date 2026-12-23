"""The directory cursor stays opaque across the real daemon socket boundary."""

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import cast

import pytest
from jsonschema import validate
from mcp.types import TextContent

from mcp_telegram import server as mcp_server
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.reading.service import DirectoryRejectedRequest, DirectoryRequest
from tests.test_mcp_account_protection import _install_daemon_socket, _local_daemon


async def _assert_fractional_directory_bounds() -> None:
    for bound, expected in (
        ({"last_message_since_utc": "1970-01-01T00:01:40.5Z"}, []),
        ({"last_message_until_utc": "1970-01-01T00:01:40.5Z"}, [1, 2]),
        ({"last_message_since_utc": "1970-01-01T00:01:40.1Z", "last_message_until_utc": "1970-01-01T00:01:40.9Z"}, []),
    ):
        result = await mcp_server.call_tool("list_dialogs", {"dialog_type": "user", "exclude_self": True, **bound})
        assert result.is_error is False
        rows = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
        assert [row["id"] for row in rows] == expected


async def _assert_invalid_folder_ipc(socket: Path) -> None:
    reader, writer = await asyncio.open_unix_connection(socket)
    try:
        writer.write(json.dumps({"method": "list_dialogs", "folder_id": []}).encode() + b"\n")
        await writer.drain()
        rejected = cast(dict[str, object], json.loads(await reader.readline()))
        assert rejected["error"] == "invalid_input"
        assert rejected["message"] == "folder_id must be a scalar."
    finally:
        writer.close()
        await writer.wait_closed()


def _seed_dialog_directory(conn: sqlite3.Connection) -> None:
    """Retain drafts in dialogs 1 and 2 and unread messages in dialogs 1, 42 and 50 for account 42."""
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark) VALUES (?,?,?,?,?,0)",
        [
            (1, "one", "user", 100, 1),
            (2, "two", "user", 100, 0),
            (42, "self", "user", 100, 1),
            (50, "bot", "bot", 100, 1),
        ],
    )
    conn.execute(
        "INSERT INTO draft_sync_state(account_id,status,coverage_status,observation_completed_at) "
        "VALUES(42,'ready','complete',500)"
    )
    conn.executemany(
        "INSERT INTO draft_current(account_id,dialog_id,state,text,composition_complete,source_kind,"
        "source_observed_at,observation_started_at,observation_completed_at,projection_revision,normalization_version) "
        "VALUES(42,?,'present','draft',1,'snapshot_present',410,410,410,1,1)",
        [(1,), (2,)],
    )
    conn.commit()


async def _assert_draft_and_unread_filters(schema: dict[str, object]) -> None:
    """Both new filters cross the real socket and satisfy the published output schema."""
    drafts = await mcp_server.call_tool("list_dialogs", {"message_state": "draft"})
    assert drafts.is_error is False
    draft_payload = cast(dict[str, object], drafts.structured_content)
    validate(draft_payload, schema)
    draft_rows = cast(list[dict[str, object]], draft_payload["dialogs"])
    assert [(row["id"], row["has_draft"], row["draft_count"], row["draft_updated_at"]) for row in draft_rows] == [
        (1, True, 1, "1970-01-01T00:06:50+00:00"),
        (2, True, 1, "1970-01-01T00:06:50+00:00"),
    ]
    assert draft_payload["draft_coverage"] == {
        "state": "complete",
        "account_id": 42,
        "status": "ready",
        "observation_completed_at": "1970-01-01T00:08:20+00:00",
    }
    unread = await mcp_server.call_tool("list_dialogs", {"unread_only": True})
    assert unread.is_error is False
    unread_payload = cast(dict[str, object], unread.structured_content)
    validate(unread_payload, schema)
    unread_rows = cast(list[dict[str, object]], unread_payload["dialogs"])
    assert [row["id"] for row in unread_rows] == [1, 42, 50]


@pytest.mark.asyncio
async def test_directory_audit_registered_mcp_real_ipc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_schedule_telemetry", lambda _event: None)
    daemon, conn, feedback, _ = _local_daemon(tmp_path, object())
    _seed_dialog_directory(conn)
    daemon.self_id = 42
    await daemon._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    socket = tmp_path / "daemon.sock"
    _install_daemon_socket(monkeypatch, socket)
    try:
        async with await asyncio.start_unix_server(daemon.handle_client, path=socket):
            args = {"dialog_type": "user", "exclude_self": True, "limit": 1}
            first = await mcp_server.call_tool("list_dialogs", args)
            assert first.is_error is False and first.content == []
            payload = cast(dict[str, object], first.structured_content)
            schema = mcp_server.tool_by_name["list_dialogs"].output_schema
            assert schema is not None
            validate(payload, schema)
            assert [row["id"] for row in cast(list[dict[str, object]], payload["dialogs"])] == [1]
            cursor = cast(dict[str, object], payload["navigation"])["next_navigation"]
            assert isinstance(cursor, str)
            second = await mcp_server.call_tool("list_dialogs", {**args, "navigation": cursor})
            assert second.is_error is False and second.content == []
            payload2 = cast(dict[str, object], second.structured_content)
            validate(payload2, schema)
            assert [row["id"] for row in cast(list[dict[str, object]], payload2["dialogs"])] == [2]
            changed = await mcp_server.call_tool("list_dialogs", {**args, "dialog_type": "bot", "navigation": cursor})
            assert changed.is_error is True
            assert isinstance(changed.content[0], TextContent)
            assert "restart" in changed.content[0].text.lower()
            await _assert_draft_and_unread_filters(schema)
            malformed = await daemon._list_dialogs({"exclude_self": "false"})
            assert malformed["ok"] is False
            await _assert_invalid_folder_ipc(socket)
            await _assert_fractional_directory_bounds()
    finally:
        conn.close()
        feedback.close()


@pytest.mark.asyncio
async def test_directory_discards_threaded_read_when_account_scope_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon, conn, feedback, _ = _local_daemon(tmp_path, object())
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.commit()
    daemon.self_id = 42
    await daemon._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    reader = daemon._get_reading_service()
    original = reader._list_dialogs_from_reader
    entered = threading.Event()
    release = threading.Event()

    def blocked_read(path: Path, req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test reader not released")
        return original(path, req)

    monkeypatch.setattr(reader, "_list_dialogs_from_reader", blocked_read)
    try:
        task = asyncio.create_task(daemon._list_dialogs({"navigation": "start"}))
        assert await asyncio.to_thread(entered.wait, 5)
        await daemon._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
        release.set()
        result = await task
        assert result["error"] == "account_unverified"
        assert "data" not in result
    finally:
        release.set()
        conn.close()
        feedback.close()


@pytest.mark.asyncio
async def test_directory_account_verification_precedes_invalid_arguments(tmp_path: Path) -> None:
    daemon, conn, feedback, _ = _local_daemon(tmp_path, object())
    try:
        result = await daemon._list_dialogs({"navigation": "start", "limit": "invalid", "verified_account_id": 42})
        assert result["error"] == "account_unverified"
        daemon.self_id = 42
        await daemon._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
        conn.execute("UPDATE dialog_directory_state SET account_id=7 WHERE singleton=1")
        conn.commit()
        result = await daemon._list_dialogs({"navigation": "start", "limit": "invalid"})
        assert result["error"] == "account_unverified"
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.commit()
        result = await daemon._list_dialogs({"navigation": "start", "limit": "invalid"})
        assert result["error"] == "invalid_input"
    finally:
        conn.close()
        feedback.close()
