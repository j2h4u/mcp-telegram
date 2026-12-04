"""Reading request validation at the daemon's Unix socket boundary."""

import asyncio
import json
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from tests.test_daemon_api import make_server
from tests.test_dialog_directory_pages import _directory_db


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"method": "list_messages", "dialog_id": 1, "limit": "bad"}, "limit"),
        ({"method": "list_messages", "dialog_id": 1, "context_size": []}, "context_size"),
        ({"method": "list_messages", "dialog_id": 1, "navigation": []}, "navigation"),
        ({"method": "list_messages", "dialog_id": 1, "message_state": []}, "message_state"),
        (
            {"method": "list_messages", "dialog_id": 1, "sender_id": "bad", "navigation": [], "since_utc": "bad"},
            "sender_id",
        ),
        ({"method": "search_messages", "query": "hello", "offset": "bad"}, "offset"),
        ({"method": "search_messages", "query": []}, "query"),
        ({"method": "search_messages", "query": None}, "query"),
        ({"method": "search_messages", "query": "hello", "limit": {}}, "limit"),
        ({"method": "list_dialogs", "filter": 123}, "filter"),
    ],
)
async def test_invalid_reading_arguments_return_structured_error_over_unix_socket(
    tmp_path: Path, payload: dict[str, object], field: str
) -> None:
    server = make_server()
    path = tmp_path / "daemon.sock"
    try:
        async with await asyncio.start_unix_server(server.handle_client, path=path):
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                response = cast(object, json.loads(await reader.readline()))
            finally:
                writer.close()
                await writer.wait_closed()
        assert response == {
            "ok": False,
            "error": "invalid_arguments",
            "message": f"{field} must be an integer"
            if field in {"limit", "context_size", "offset", "sender_id"}
            else f"{field} must be a string",
        }
    finally:
        server._conn.close()


async def test_reading_nullable_options_and_time_errors_keep_existing_semantics() -> None:
    server = make_server()
    try:
        result = await server._list_messages(
            {"dialog_id": 1, "limit": None, "context_size": None, "navigation": None, "since_utc": "bad"}
        )
        assert result["error"] == "invalid_time_range"
        search = await server._search_messages({"query": "", "navigation": None, "offset": None, "limit": None})
        assert search["error"] == "invalid_query"
    finally:
        server._conn.close()


@pytest.mark.parametrize(
    ("bad_fields", "expected_error"),
    [({"filter": 123}, "invalid_input"), ({"message_state": []}, "invalid_arguments")],
)
async def test_invalid_paged_dialog_arguments_preserve_account_and_error_checks_over_unix_socket(
    tmp_path: Path, bad_fields: dict[str, object], expected_error: str
) -> None:
    conn = _directory_db()
    server = make_server(conn)
    path = tmp_path / "daemon.sock"
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.commit()
        server.self_id = 42
        await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
        async with await asyncio.start_unix_server(server.handle_client, path=path):
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                writer.write(
                    json.dumps({"method": "list_dialogs", "navigation": "start", **bad_fields}).encode() + b"\n"
                )
                await writer.drain()
                response = cast(dict[str, object], json.loads(await reader.readline()))
            finally:
                writer.close()
                await writer.wait_closed()
        assert response["ok"] is False
        assert response["error"] == expected_error
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("arguments", "error", "message"),
    [
        (
            {"navigation": [], "message_state": [], "query": None, "dialog_id": "bad", "since_utc": "bad"},
            "invalid_arguments",
            "navigation must be a string",
        ),
        (
            {"message_state": [], "query": None, "dialog_id": "bad", "since_utc": "bad"},
            "invalid_arguments",
            "message_state must be a string",
        ),
        ({"query": None, "dialog_id": "bad", "since_utc": "bad"}, "invalid_arguments", "query must be a string"),
        ({"query": "", "message_state": None}, "invalid_query", None),
        ({"query": "needle", "message_state": None}, "invalid_message_state", None),
    ],
)
async def test_search_argument_error_precedence(arguments: dict[str, object], error: str, message: str | None) -> None:
    server = make_server()
    try:
        result = await server._search_messages(arguments)
        assert result["error"] == error
        if message is not None:
            assert result["message"] == message
    finally:
        server._conn.close()
