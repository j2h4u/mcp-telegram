from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Protocol, cast
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import pytest
from jsonschema import ValidationError, validate, validators
from mcp.types import CallToolResult, Prompt, TextContent, Tool

from mcp_telegram import server
from mcp_telegram.daemon_client import AccountProtectionError, DaemonConnection, DaemonNotRunningError
from mcp_telegram.request_timing import is_valid_operation_id
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.tools._base import ToolRegistryEntry, ToolResult, error_result, tool_description
from mcp_telegram.tools.discovery import ListDialogs
from tests.test_daemon_api import make_server

INVENTORY_PATH = Path(__file__).parent / "fixtures" / "52-TOOL-OUTPUT-INVENTORY.md"
type _TestJson = str | int | float | bool | list[_TestJson] | dict[str, _TestJson] | None


def _tool_input_schema(tool: Tool) -> dict[str, object]:
    return cast(dict[str, object], tool.input_schema)


def _tool_output_schema(tool: Tool) -> dict[str, object]:
    assert tool.output_schema is not None
    schema = cast(dict[str, object], tool.output_schema)
    success_requirements = schema.get("else")
    if isinstance(success_requirements, dict):
        schema = deepcopy(schema)
        schema["required"] = success_requirements["required"]
    return schema


def _minimal_schema_value(schema: dict[str, object]) -> object:  # noqa: PLR0911
    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if isinstance(variants, list):
            return _minimal_schema_value(cast(dict[str, object], variants[0]))
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list):
        return enum[0]
    schema_type = schema.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        return None
    if schema_type == "object":
        properties = cast(dict[str, dict[str, object]], schema.get("properties", {}))
        return {
            name: _minimal_schema_value(properties[name])
            for name in cast(list[str], schema.get("required", []))
            if name in properties
        }
    if schema_type == "array":
        return []
    if schema_type == "boolean":
        return False
    if schema_type in ("integer", "number"):
        return schema.get("minimum", 0)
    if schema_type == "null":
        return None
    return "example"


@asynccontextmanager
async def _status_context(response: dict[str, object]) -> AsyncIterator[object]:
    class _Connection:
        async def get_account_protection(self) -> dict[str, object]:
            return response

    yield _Connection()


class _ReadingTopicConnection:
    def __init__(
        self,
        topics_response: dict[str, object],
        messages_response: dict[str, object] | None,
        *,
        dialog_mapping: dict[str, int] | None = None,
        mapping_after_topic_lookup: int | None = None,
    ) -> None:
        self.topics_response = topics_response
        self.messages_response = messages_response
        self.dialog_mapping = dict(dialog_mapping or {})
        self.mapping_after_topic_lookup = mapping_after_topic_lookup
        self.topic_calls: list[dict[str, object]] = []
        self.message_calls: list[dict[str, object]] = []
        self.topic_lookup_dialog_ids: list[int] = []
        self.message_lookup_dialog_ids: list[int] = []

    async def list_topics(self, **kwargs: object) -> dict[str, object]:
        self.topic_calls.append(kwargs)
        dialog_name = kwargs.get("dialog")
        if isinstance(dialog_name, str) and dialog_name in self.dialog_mapping:
            resolved_dialog_id = self.dialog_mapping[dialog_name]
            self.topic_lookup_dialog_ids.append(resolved_dialog_id)
            if self.mapping_after_topic_lookup is not None:
                self.dialog_mapping[dialog_name] = self.mapping_after_topic_lookup
        return self.topics_response

    async def list_messages(self, **kwargs: object) -> dict[str, object]:
        self.message_calls.append(kwargs)
        dialog_id = kwargs.get("dialog_id")
        if isinstance(dialog_id, int) and not isinstance(dialog_id, bool):
            self.message_lookup_dialog_ids.append(dialog_id)
        else:
            dialog_name = kwargs.get("dialog")
            if isinstance(dialog_name, str) and dialog_name in self.dialog_mapping:
                self.message_lookup_dialog_ids.append(self.dialog_mapping[dialog_name])
        if self.messages_response is None:
            raise AssertionError("list_messages must not run after a topic resolution error")
        return self.messages_response


class _HasContent(Protocol):
    content: list[object]


def _call_tool_text(result: object) -> str:
    content = cast(_HasContent, result).content
    assert content
    first_content = content[0]
    assert isinstance(first_content, TextContent)
    return first_content.text


def _call_tool_result(result: object) -> CallToolResult:
    assert hasattr(result, "content")
    assert hasattr(result, "is_error")
    return cast(CallToolResult, result)


@pytest.mark.parametrize(
    "scenario",
    [
        ({"entity": "NoSuchPerson"}, "never", "inactive"),
        ({"exact_entity_id": 987654321}, "never", "inactive"),
        ({"entity": "@NoSuchHandle"}, "complete", "inactive"),
        ({"entity": "https://t.me/NoSuchHandle"}, "never", "manual"),
        ({"entity": "987654321"}, "never", "inactive"),
        ({"entity": "NoSuchPerson"}, "stale", "inactive"),
        ({"exact_entity_id": 987654321}, "never", "unavailable"),
    ],
)
async def test_registered_entity_miss_preserves_real_local_coverage_without_acquisition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    scenario: tuple[dict[str, object], str, str],
) -> None:
    arguments, publication, protection = scenario
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    request.addfinalizer(conn.close)
    if publication != "never":
        conn.execute(
            "UPDATE dialog_directory_publication SET generation=1, observation_started_at=? WHERE singleton=1",
            (int(time.time()) - (901 if publication == "stale" else 0),),
        )
        conn.commit()
    client = MagicMock()
    feedback_conn = sqlite3.connect(":memory:")
    request.addfinalizer(feedback_conn.close)
    api = make_server(conn=conn, client=client, feedback_conn=feedback_conn)
    api._runtime_observation_sink = None
    sink = MagicMock()
    api.bind_demand_sink(sink)
    status_reads = 0
    if protection == "manual":

        def account_safety_status() -> dict[str, object]:
            nonlocal status_reads
            status_reads += 1
            return {
                "generation": "g",
                "reason": "unresolved_outbound_outcome",
                "unresolved_request_count": 1,
                "unresolved_requests": [],
                "unresolved_requests_truncated": False,
            }

        api._account_safety_status = account_safety_status
    socket = tmp_path / "daemon.sock"

    @asynccontextmanager
    async def connection(*_args: object, **_kwargs: object) -> AsyncIterator[DaemonConnection]:
        reader, writer = await asyncio.open_unix_connection(str(socket))
        try:
            yield DaemonConnection(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr("mcp_telegram.tools.entity_info.daemon_connection", connection)

    @asynccontextmanager
    async def unavailable(*_args: object, **_kwargs: object) -> AsyncIterator[DaemonConnection]:
        raise DaemonNotRunningError("status unavailable")
        yield

    monkeypatch.setattr(server, "daemon_connection", unavailable if protection == "unavailable" else connection)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    before = conn.total_changes
    async with await asyncio.start_unix_server(api.handle_client, path=socket):
        result = _call_tool_result(await server.call_tool("get_entity_info", arguments))
    _assert_registered_entity_miss(result, publication=publication, protection=protection)
    assert status_reads == (1 if protection == "manual" else 0)
    assert conn.total_changes == before
    assert not client.mock_calls and not sink.mock_calls
    await api.shutdown_clients()


def _assert_registered_entity_miss(result: CallToolResult, *, publication: str, protection: str) -> None:
    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    schema = cast(dict[str, object], server.tool_by_name["get_entity_info"].output_schema)
    validators.validator_for(schema)(schema).validate(cast(_TestJson, payload))
    error = cast(dict[str, object], payload["error"])
    details = cast(dict[str, object], error["details"])
    coverage = cast(dict[str, object], details["directory_coverage"])
    assert error["code"] == "entity_not_observed" and details["lookup_scope"] == "local_entity_observations"
    assert details["directory_diagnostic"] == ("incomplete" if publication == "never" else publication)
    assert coverage["status"] == publication
    assert "cannot confirm absence from Telegram" in cast(str, error["message"])
    if publication == "stale":
        assert cast(int, coverage["age_seconds"]) >= 901
    assert "Action:" in _call_tool_text(result) and "list_dialogs" in cast(str, error["action"])
    if protection == "inactive":
        assert "account_protection" not in payload
    else:
        state = cast(dict[str, object], payload["account_protection"])
        assert state["status"] == ("active" if protection == "manual" else "unavailable")
        if protection == "manual":
            assert state["recovery"] == "manual" and "operator action" in cast(str, state["notice"])


def _tool(name: str) -> Tool:
    return Tool(
        name=name,
        title=name.replace("_", " ").title(),
        description=f"{name} test tool",
        input_schema={"type": "object", "properties": {}},
    )


class _AnyioClosedResourceError(Exception):
    __module__ = "anyio"


_AnyioClosedResourceError.__name__ = "ClosedResourceError"


def test_benign_mcp_http_disconnect_filter_suppresses_closed_sse_stream() -> None:
    record = logging.LogRecord(
        name="mcp.server.streamable_http",
        level=logging.ERROR,
        pathname="streamable_http.py",
        lineno=644,
        msg="SSE response error",
        args=(),
        exc_info=(_AnyioClosedResourceError, _AnyioClosedResourceError(), None),
    )

    assert server._BenignMcpHttpDisconnectFilter().filter(record) is False


def test_benign_mcp_http_disconnect_filter_keeps_other_stream_errors() -> None:
    record = logging.LogRecord(
        name="mcp.server.streamable_http",
        level=logging.ERROR,
        pathname="streamable_http.py",
        lineno=644,
        msg="SSE response error",
        args=(),
        exc_info=(RuntimeError, RuntimeError("boom"), None),
    )

    assert server._BenignMcpHttpDisconnectFilter().filter(record) is True


def test_mcp_http_lifecycle_logger_is_quieted_without_changing_root_level() -> None:
    target_logger = logging.getLogger(server._MCP_HTTP_LOGGER_NAME)
    original_level = target_logger.level
    try:
        target_logger.setLevel(logging.NOTSET)
        server._quiet_mcp_http_lifecycle_logs()
        assert target_logger.level == logging.WARNING
    finally:
        target_logger.setLevel(original_level)


def test_read_tool_descriptions_explain_selectors_and_pagination() -> None:
    dialogs = cast(str, server.tool_by_name["list_dialogs"].description)
    assert "unknown counts and non-DM fields are omitted" in dialogs
    assert 'scope="own_only"' in dialogs
    assert "personal or administered" in dialogs

    contacts = _tool_input_schema(server.tool_by_name["list_contacts"])
    properties = cast(dict[str, dict[str, object]], contacts["properties"])
    assert "next_after_entity_id" in cast(str, properties["after_entity_id"]["description"])

    entity = cast(str, server.tool_by_name["get_entity_info"].description)
    assert "Without section" in entity
    assert "next_cursor as cursor" in entity
    for name in ("prepare_message_image", "get_message_image"):
        tool = server.tool_by_name[name]
        description = cast(str, tool.description)
        assert "dialog_id and msg_id" in description
        assert "prepare_message_image" in description or name == "prepare_message_image"
        assert "get_message_image" in description or name == "get_message_image"
        image_properties = cast(dict[str, dict[str, object]], _tool_input_schema(tool)["properties"])
        assert "dialog_id" in cast(str, image_properties["exact_dialog_id"]["description"])
        assert "msg_id" in cast(str, image_properties["message_id"]["description"])


def test_list_messages_reflection_exposes_shared_navigation_schema() -> None:
    tool = server.tool_by_name["list_messages"]
    properties = cast(dict[str, object], _tool_input_schema(tool)["properties"])
    required = cast(list[str], _tool_input_schema(tool).get("required", []))

    assert "navigation" in properties
    assert "exact_dialog_id" in properties
    assert "exact_topic_id" in properties
    assert "cursor" not in properties
    assert "from_beginning" not in properties
    assert "response_order" not in properties
    assert "reply_context_mode" not in properties
    navigation = cast(dict[str, object], properties["navigation"])
    dialog = cast(dict[str, object], properties["dialog"])
    exact_dialog_id = cast(dict[str, object], properties["exact_dialog_id"])
    exact_topic_id = cast(dict[str, object], properties["exact_topic_id"])
    anchor_message_id = cast(dict[str, object], properties["anchor_message_id"])
    message_state = cast(dict[str, object], properties["message_state"])
    assert navigation["type"] == "string"
    assert exact_dialog_id["type"] == "integer"
    assert exact_topic_id["type"] == "integer"
    assert anchor_message_id["type"] == "integer"
    assert anchor_message_id["minimum"] == 1
    assert anchor_message_id["maximum"] == 2_147_483_647
    assert message_state["default"] == "all"
    assert '"latest"' in cast(str, navigation["description"])
    assert '"start"' in cast(str, navigation["description"])
    assert "same message_state" in cast(str, navigation["description"])
    assert "local dialog directory only" in cast(str, dialog["description"])
    assert "previously returned by mcp-telegram" in cast(str, exact_dialog_id["description"])
    assert "another API" in cast(str, exact_dialog_id["description"])
    assert "Mutually exclusive with dialog" in cast(str, exact_dialog_id["description"])
    assert "full topic catalog" in cast(str, exact_topic_id["description"])
    assert "dialog" not in required


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor_message_id", [0, -1, 2_147_483_648])
async def test_call_tool_rejects_out_of_range_anchor_before_runner_or_daemon(
    monkeypatch: pytest.MonkeyPatch,
    anchor_message_id: int,
) -> None:
    runner = AsyncMock()
    daemon_connection = AsyncMock()
    monkeypatch.setattr(server.tools, "tool_runner", runner)
    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", daemon_connection)

    result = _call_tool_result(await server.call_tool("list_messages", {"anchor_message_id": anchor_message_id}))

    assert result.is_error is True
    runner.assert_not_awaited()
    daemon_connection.assert_not_called()


@pytest.mark.asyncio
async def test_call_tool_validation_rejects_conflicting_list_messages_selectors() -> None:
    result = _call_tool_result(await server.call_tool("list_messages", {"dialog": "Backend", "exact_dialog_id": 701}))

    assert result.is_error is True
    message = _call_tool_text(result)
    assert "validation" in message.lower()
    assert "mutually exclusive" in message.lower()
    assert "exact_dialog_id" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_fragment"),
    [
        ("search_messages", {"query": "😀👍"}, "query violates pattern"),
        ("trace_account_messages", {"exact_account_id": True}, "exact_account_id"),
    ],
)
async def test_public_tools_reject_invalid_boundary_arguments(
    tool_name: str,
    arguments: dict[str, object],
    expected_fragment: str,
) -> None:
    result = _call_tool_result(await server.call_tool(tool_name, arguments))

    assert result.is_error is True
    assert expected_fragment in _call_tool_text(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("exact_entity_id", [True, False])
async def test_call_tool_rejects_boolean_entity_id_before_runner_or_daemon(
    monkeypatch: pytest.MonkeyPatch,
    exact_entity_id: bool,
) -> None:
    runner = AsyncMock()
    daemon_connection = AsyncMock()
    monkeypatch.setattr(server.tools, "tool_runner", runner)
    monkeypatch.setattr("mcp_telegram.tools.entity_info.daemon_connection", daemon_connection)

    result = _call_tool_result(await server.call_tool("get_entity_info", {"exact_entity_id": exact_entity_id}))

    assert result.is_error is True
    assert "exact_entity_id" in _call_tool_text(result)
    runner.assert_not_awaited()
    daemon_connection.assert_not_called()


def test_search_messages_reflection_exposes_shared_navigation_schema() -> None:
    tool = server.tool_by_name["search_messages"]
    properties = cast(dict[str, object], _tool_input_schema(tool)["properties"])

    assert "dialog" in properties
    assert "navigation" in properties
    assert "offset" not in properties
    assert "exact_dialog_id" not in properties
    dialog = cast(dict[str, object], properties["dialog"])
    navigation = cast(dict[str, object], properties["navigation"])
    assert dialog["type"] == "string"
    assert "exact numeric dialog id" in cast(str, dialog["description"])
    assert navigation["type"] == "string"
    assert "first search page" in cast(str, navigation["description"])
    assert "next_navigation" in cast(str, navigation["description"])
    query = cast(dict[str, object], properties["query"])
    assert query["pattern"] == r"[A-Za-z0-9А-Яа-яЁё]"
    assert "Cyrillic or Latin letter or ASCII digit" in cast(str, query["description"])


@pytest.mark.parametrize("query", ["", "  ", "!!!", "😀👍"])
def test_search_query_schema_rejects_unsearchable_values(query: str) -> None:
    schema = _tool_input_schema(server.tool_by_name["search_messages"])
    with pytest.raises(ValidationError):
        validate({"query": query}, schema)


@pytest.mark.asyncio
async def test_search_invalid_query_preserves_error_code_and_telemetry_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_conn = AsyncMock()
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_conn.search_messages = AsyncMock(
        return_value={
            "ok": False,
            "error": "invalid_query",
            "message": "query has no searchable token",
        }
    )

    @asynccontextmanager
    async def _connection():
        yield mock_conn

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", _connection)
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("search_messages", {"query": "needle"}))
    await server.flush_telemetry()

    assert result.is_error is True
    assert send_mock.await_count == 1
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "tool_error"
    assert event["error_code"] == "invalid_query"


@pytest.mark.parametrize("query", ["hello", "мир", "123"])
def test_search_query_schema_accepts_searchable_values(query: str) -> None:
    schema = _tool_input_schema(server.tool_by_name["search_messages"])
    validate({"query": query}, schema)


@pytest.mark.asyncio
async def test_call_tool_validation_failure_escaped_error_includes_actionable_guidance(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))

    def _raise_validation_error(tool: Tool, **kwargs: object) -> object:
        raise ValueError("dialog must be a string")

    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", _raise_validation_error)

    with caplog.at_level(logging.INFO, logger="mcp_telegram.server"):
        result = _call_tool_result(await server.call_tool("list_dialogs", {"dialog": 123}))

    assert result.is_error is True
    message = _call_tool_text(result)
    assert "validation" in message.lower() or "argument" in message.lower()
    assert "dialog" in message.lower()
    assert "action:" in message.lower() or "retry" in message.lower() or "check" in message.lower()
    assert message != "Tool list_dialogs failed"
    validation_logs = [record for record in caplog.records if "validation_failed" in record.getMessage()]
    assert validation_logs
    assert all(record.exc_info is None for record in validation_logs)


@pytest.mark.asyncio
async def test_call_tool_runtime_failure_escaped_error_includes_actionable_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        "mcp_telegram.server.tools.tool_runner",
        AsyncMock(side_effect=RuntimeError("telegram backend timed out")),
    )

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))

    assert result.is_error is True
    message = _call_tool_text(result)
    assert "runtime" in message.lower() or "execution" in message.lower()
    assert "timed out" in message.lower() or "timeout" in message.lower()
    assert "action:" in message.lower() or "retry" in message.lower() or "check" in message.lower()
    assert message != "Tool list_dialogs failed"


@pytest.mark.asyncio
async def test_call_tool_passthrough_recoverable_error_text_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "get_entity_info", _tool("get_entity_info"))

    expected = [
        TextContent(
            type="text",
            text="Could not fetch entity info for 'Iris' (boom).\nAction: Retry get_entity_info later.",
        )
    ]

    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        "mcp_telegram.server.tools.tool_runner",
        AsyncMock(return_value=ToolResult(content=expected, is_error=True)),
    )

    result = _call_tool_result(await server.call_tool("get_entity_info", {"entity": "Iris"}))

    assert result.content == expected
    assert result.is_error is True
    assert _call_tool_text(result) == expected[0].text
    assert "Action:" in _call_tool_text(result)
    assert "failed" not in _call_tool_text(result)


@pytest.mark.asyncio
async def test_call_tool_emits_one_boundary_telemetry_event_with_result_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        "mcp_telegram.server.tools.tool_runner",
        AsyncMock(return_value=ToolResult(result_count=7, has_cursor=True, page_depth=3, has_filter=True)),
    )
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))
    await server.flush_telemetry()

    assert result.is_error is False
    send_mock.assert_awaited_once()
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "success"
    assert event["error_code"] is None
    assert event["error_type"] is None
    assert event["result_count"] == 7
    assert event["has_cursor"] is True
    assert event["page_depth"] == 3
    assert event["has_filter"] is True
    assert event["tool_capability"] == "list_dialogs"
    assert event["contract_version"] == 1
    assert is_valid_operation_id(event["operation_id"])


def test_conversation_changes_telemetry_keeps_stable_capability() -> None:
    event = server._telemetry_event(
        tool_name="list_conversation_changes",
        outcome="success",
        duration_ms=1.0,
        result=None,
    )
    assert event["tool_name"] == "list_conversation_changes"
    assert event["tool_capability"] == "conversation_changes"
    assert event["contract_version"] == 1


@pytest.mark.asyncio
async def test_call_tool_validation_telemetry_has_no_arguments_or_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))

    def _raise_validation_error(tool: Tool, **kwargs: object) -> object:
        raise ValueError("secret argument text")

    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", _raise_validation_error)
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("list_dialogs", {"secret": "telegram content"}))
    await server.flush_telemetry()

    assert result.is_error is True
    send_mock.assert_awaited_once()
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "validation_error"
    assert event["error_code"] == "validation_error"
    assert "secret" not in str(event)
    assert "telegram content" not in str(event)
    assert "secret argument text" not in str(event)


@pytest.mark.asyncio
async def test_call_tool_records_tool_error_code_without_parsing_response_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        "mcp_telegram.server.tools.tool_runner",
        AsyncMock(
            return_value=ToolResult(
                content=[TextContent(type="text", text="error=secret")], is_error=True, error_code="dialog_not_found"
            )
        ),
    )
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))
    await server.flush_telemetry()

    assert result.is_error is True
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "tool_error"
    assert event["error_code"] == "dialog_not_found"
    assert "secret" not in str(event)


@pytest.mark.asyncio
async def test_call_tool_records_cancellation_once_and_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    started = asyncio.Event()

    async def _wait_forever(_args: object) -> ToolResult:
        started.set()
        await asyncio.Future()
        return ToolResult()

    monkeypatch.setattr("mcp_telegram.server.tools.tool_runner", _wait_forever)
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    call = asyncio.create_task(server.call_tool("list_dialogs", {}))
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await server.flush_telemetry()

    send_mock.assert_awaited_once()
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "cancelled"
    assert event["error_code"] == "cancelled"


@pytest.mark.asyncio
async def test_call_tool_primary_timeout_returns_schema_valid_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_TOOL_CALL_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    cancelled = asyncio.Event()

    async def blocked_runner(_args: object) -> ToolResult:
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        return ToolResult()

    monkeypatch.setattr(server.tools, "tool_runner", blocked_runner)
    protection = AsyncMock()
    monkeypatch.setattr(server, "_account_protection_status", protection)
    events: list[dict[str, object]] = []
    monkeypatch.setattr(server, "_schedule_telemetry", events.append)

    result = await asyncio.wait_for(server.call_tool("list_dialogs", {}), timeout=0.5)

    assert cancelled.is_set()
    assert result.is_error is True
    assert "Action:" in _call_tool_text(result)
    schema = server.tool_by_name["list_dialogs"].output_schema
    assert schema is not None
    validate(instance=cast(dict[str, object], result.structured_content), schema=cast(dict[str, object], schema))
    protection.assert_not_awaited()
    assert events[0]["outcome"] == "exception"
    assert events[0]["error_type"] == "TimeoutError"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_error", [False, True])
@pytest.mark.parametrize("primary_delay", [0.0, 0.06])
async def test_call_tool_delayed_protection_preserves_result_within_total_budget(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tool_error: bool, primary_delay: float
) -> None:
    caplog.set_level(logging.DEBUG, logger="mcp_telegram.server")
    monkeypatch.setattr(server, "_SLOW_TOOL_CALL_SECONDS", 0.01)
    monkeypatch.setattr(server, "_TOOL_CALL_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(server, "_OPTIONAL_DAEMON_TIMEOUT_SECONDS", 0.04)
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    schema = cast(dict[str, object], server.tool_by_name["submit_feedback"].output_schema)
    payload = cast(
        dict[str, object], _minimal_schema_value(_tool_output_schema(server.tool_by_name["submit_feedback"]))
    )
    payload["accepted"] = True
    writes: list[object] = []

    async def completed_runner(_args: object) -> ToolResult:
        await asyncio.sleep(primary_delay)
        if tool_error:
            return ToolResult(
                content=[TextContent(type="text", text="Unavailable.\nAction: Retry later.")],
                is_error=True,
                error_code="tool_error",
            )
        writes.append(_args)
        return ToolResult(structured_content=payload)

    async def blocked_protection() -> dict[str, object]:
        assert not any("call_tool[submit_feedback]" in record.message for record in caplog.records)
        await asyncio.Future()
        return {}

    monkeypatch.setattr(server.tools, "tool_runner", completed_runner)
    monkeypatch.setattr(server, "_account_protection_status", blocked_protection)
    events: list[dict[str, object]] = []
    monkeypatch.setattr(server, "_schedule_telemetry", events.append)
    started = asyncio.get_running_loop().time()
    result = await asyncio.wait_for(server.call_tool("submit_feedback", {}), timeout=0.5)

    assert asyncio.get_running_loop().time() - started < 0.10
    assert result.is_error is tool_error
    assert len(writes) == (0 if tool_error else 1)
    assert events[0]["outcome"] == ("tool_error" if tool_error else "success")
    assert cast(float, events[0]["primary_duration_ms"]) >= primary_delay * 1000
    assert cast(float, events[0]["account_protection_ms"]) >= 10
    completed = [record for record in caplog.records if "call_tool[submit_feedback]" in record.message]
    assert len(completed) == 1
    assert "timing_scope=mcp_call" in completed[0].message
    assert "primary_s=" in completed[0].message
    assert "account_protection_s=" in completed[0].message
    logged_elapsed = cast(float, cast(tuple[object, ...], completed[0].args)[1])
    assert abs(logged_elapsed - cast(float, events[0]["duration_ms"]) / 1000) < 0.01
    if not tool_error:
        assert result.content == []
        assert cast(dict[str, object], result.structured_content)["accepted"] is True
    else:
        assert _call_tool_text(result) == "Unavailable.\nAction: Retry later."
    assert (
        cast(dict[str, object], result.structured_content)["account_protection"]
        == server._account_protection_unavailable()["account_protection"]
    )
    validate(instance=cast(dict[str, object], result.structured_content), schema=schema)


@pytest.mark.asyncio
async def test_call_tool_cancellation_during_protection_is_cancelled_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        server.tools, "tool_runner", AsyncMock(return_value=ToolResult(structured_content={"count": 0}))
    )
    started = asyncio.Event()

    async def blocked_protection() -> dict[str, object]:
        started.set()
        await asyncio.Future()
        return {}

    monkeypatch.setattr(server, "_account_protection_status", blocked_protection)
    events: list[dict[str, object]] = []
    monkeypatch.setattr(server, "_schedule_telemetry", events.append)
    task = asyncio.create_task(server.call_tool("list_dialogs", {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(events) == 1
    assert events[0]["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_flush_telemetry_cancels_delivery_after_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    async def _blocked(_event: dict[str, object]) -> None:
        await release.wait()

    monkeypatch.setattr(server, "_send_telemetry_event", _blocked)
    server._telemetry_tasks.clear()
    server._schedule_telemetry({"tool_name": "slow"})
    await server.flush_telemetry(timeout_seconds=0)

    assert not server._telemetry_tasks


@pytest.mark.asyncio
async def test_submit_feedback_type_error_is_boundary_validation_once(monkeypatch: pytest.MonkeyPatch) -> None:
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("submit_feedback", {"message": 123}))
    await server.flush_telemetry()

    assert result.is_error is True
    send_mock.assert_awaited_once()
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "validation_error"
    assert event["error_code"] == "validation_error"


@pytest.mark.asyncio
async def test_malformed_runner_result_is_safe_exception_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr("mcp_telegram.server.tools.tool_runner", AsyncMock(return_value={}))
    send_mock = AsyncMock()
    monkeypatch.setattr(server, "_send_telemetry_event", send_mock)
    server._telemetry_tasks.clear()

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))
    await server.flush_telemetry()

    assert result.is_error is True
    assert "runtime" in _call_tool_text(result).lower()
    send_mock.assert_awaited_once()
    assert send_mock.await_args is not None
    event = cast(dict[str, object], send_mock.await_args.args[0])
    assert event["outcome"] == "exception"
    assert event["error_code"] == "exception"
    assert event["result_count"] == 0


@pytest.mark.asyncio
async def test_call_tool_unknown_tool_control_contract() -> None:
    with pytest.raises(ValueError, match="Unknown tool: MissingTool"):
        await server.call_tool("MissingTool", {})


@pytest.mark.asyncio
async def test_call_tool_non_dict_arguments_control_contract() -> None:
    with pytest.raises(TypeError, match="arguments must be dictionary"):
        await server.call_tool("list_dialogs", cast(dict[str, object], []))


def test_posture_tags_are_not_reflected_in_descriptions() -> None:
    """Posture is internal metadata and must not consume agent-facing description budget."""
    for tool in server.tool_by_name.values():
        description = tool.description
        assert description is not None
        assert not description.startswith("[primary]"), f"{tool.name} leaks primary posture"
        assert not description.startswith("[secondary/helper]"), f"{tool.name} leaks helper posture"


def test_list_tools_exposes_snake_case_names_titles_and_annotations() -> None:
    expected_titles = {
        "list_dialogs": "List Dialogs",
        "list_topics": "List Topics",
        "list_conversation_changes": "Conversation Changes",
        "list_messages": "List Messages",
        "search_messages": "Search Messages",
        "get_usage_stats": "Usage Stats",
        "get_dialog_stats": "Dialog Stats",
        "mark_dialog_for_sync": "Mark Sync",
        "request_message_history": "Request Message History",
        "get_sync_status": "Sync Status",
        "get_message_image": "Get Message Image",
        "prepare_message_image": "Prepare Message Image",
        "get_my_recent_activity": "Recent Activity",
        "get_inbox": "Inbox",
        "get_entity_info": "Entity Info",
        "get_folder": "Get Folder",
        "manage_folder": "Manage Folder",
        "manage_contact_note": "Manage Contact Note",
        "list_contacts": "List Contacts",
        "manage_contact": "Manage Contact",
        "submit_feedback": "Submit Feedback",
        "trace_account_messages": "Account Trace",
    }

    assert set(expected_titles).issubset(server.tool_by_name)
    for name, tool in server.tool_by_name.items():
        assert re.match(r"^[a-z][a-z0-9_]{0,63}$", tool.name)
        assert tool.name == name
        title = tool.title
        assert title is not None
        assert 1 <= len(title.split()) <= 3
        annotations = tool.annotations
        assert annotations is not None
        assert annotations.read_only_hint is not None
        assert annotations.destructive_hint is not None
        assert annotations.idempotent_hint is not None
        assert annotations.open_world_hint is not None
    for name, title in expected_titles.items():
        assert server.tool_by_name[name].title == title

    list_messages_annotations = server.tool_by_name["list_messages"].annotations
    list_topics_annotations = server.tool_by_name["list_topics"].annotations
    search_annotations = server.tool_by_name["search_messages"].annotations
    dialog_stats_annotations = server.tool_by_name["get_dialog_stats"].annotations
    mark_annotations = server.tool_by_name["mark_dialog_for_sync"].annotations
    submit_annotations = server.tool_by_name["submit_feedback"].annotations
    trace_annotations = server.tool_by_name["trace_account_messages"].annotations
    assert list_messages_annotations is not None
    assert list_topics_annotations is not None
    assert mark_annotations is not None
    assert submit_annotations is not None
    assert trace_annotations is not None
    assert search_annotations is not None
    assert dialog_stats_annotations is not None
    assert list_messages_annotations.read_only_hint is True
    assert list_topics_annotations.open_world_hint is False
    assert search_annotations.open_world_hint is False
    assert list_messages_annotations.open_world_hint is False
    profile_annotations = server.tool_by_name["get_entity_info"].annotations
    assert profile_annotations is not None
    assert profile_annotations.open_world_hint is False
    assert dialog_stats_annotations.open_world_hint is True
    assert mark_annotations.read_only_hint is False
    assert mark_annotations.idempotent_hint is True
    assert submit_annotations.read_only_hint is False
    assert submit_annotations.destructive_hint is False
    assert trace_annotations.read_only_hint is False
    assert trace_annotations.destructive_hint is False
    assert trace_annotations.idempotent_hint is True
    assert all(not any(part[:1].isupper() for part in name.split("_")) for name in server.tool_by_name)


def test_image_tool_annotations_distinguish_local_read_from_preparation() -> None:
    get_annotations = server.tool_by_name["get_message_image"].annotations
    prepare_annotations = server.tool_by_name["prepare_message_image"].annotations
    assert get_annotations is not None and get_annotations.read_only_hint is True
    assert prepare_annotations is not None and prepare_annotations.read_only_hint is False


def test_phase_52_tool_output_inventory_covers_registered_tools() -> None:
    inventory_text = INVENTORY_PATH.read_text(encoding="utf-8")
    inventory_tools = {
        columns[0].strip().strip("`")
        for line in inventory_text.splitlines()
        if line.startswith("| `")
        for columns in [line.strip("|").split("|")]
    }

    missing_tools = sorted(set(server.tool_by_name) - inventory_tools)

    assert not missing_tools, f"{INVENTORY_PATH.name} is missing registered tool(s): {', '.join(missing_tools)}"


def test_phase_52_tool_output_inventory_marks_baseline_columns() -> None:
    inventory_text = INVENTORY_PATH.read_text(encoding="utf-8")

    assert "Current Phase 52 completion status:" in inventory_text
    assert "pre-implementation baseline" in inventory_text
    assert "Baseline outputSchema" in inventory_text
    assert "Baseline successful structuredContent" in inventory_text


def test_tool_descriptor_preserves_registry_output_schema() -> None:
    output_schema = {
        "type": "object",
        "properties": {
            "dialogs": {"type": "array", "items": {"type": "object"}},
            "count": {"type": "integer"},
        },
        "required": ["dialogs", "count"],
    }
    entry = ToolRegistryEntry(
        cls=ListDialogs,
        posture="secondary/helper",
        annotations=None,
        exported_name="list_dialogs",
        title="List Dialogs",
        output_schema=output_schema,
    )

    tool = tool_description("list_dialogs", ListDialogs, entry)

    assert cast(dict[str, object], tool.input_schema)["type"] == "object"
    assert tool.output_schema == output_schema
    assert tool.title == "List Dialogs"


def test_http_server_defaults_to_loopback_bind() -> None:
    signature = inspect.signature(server.run_mcp_http_server)

    default = cast(object, signature.parameters["host"].default)
    assert default == "127.0.0.1"


def test_fast_successful_tool_completion_is_debug_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(server.time, "monotonic", lambda: 10.1)
    monkeypatch.setattr(server, "_SLOW_TOOL_CALL_SECONDS", 1.0)
    with caplog.at_level(logging.DEBUG, logger="mcp_telegram.server"):
        server._log_tool_result("list_dialogs", ToolResult(), 0.1, primary_elapsed=0.1, protection_elapsed=0.0)

    records = [record for record in caplog.records if "call_tool[list_dialogs]" in record.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    assert "slow_completed" not in records[0].getMessage()


def test_slow_successful_tool_completion_is_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(server.time, "monotonic", lambda: 11.001)
    monkeypatch.setattr(server, "_SLOW_TOOL_CALL_SECONDS", 1.0)
    with caplog.at_level(logging.INFO, logger="mcp_telegram.server"):
        server._log_tool_result("list_dialogs", ToolResult(), 1.001, primary_elapsed=1.001, protection_elapsed=0.0)

    records = [record for record in caplog.records if "call_tool[list_dialogs]" in record.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "slow_completed" in records[0].getMessage()
    assert "threshold_s=1.000" in records[0].getMessage()


def test_expected_tool_error_completion_remains_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(server.time, "monotonic", lambda: 10.1)
    monkeypatch.setattr(server, "_SLOW_TOOL_CALL_SECONDS", 1.0)
    with caplog.at_level(logging.INFO, logger="mcp_telegram.server"):
        server._log_tool_result(
            "list_dialogs",
            ToolResult(is_error=True, error_code="invalid_query"),
            0.1,
            primary_elapsed=0.1,
            protection_elapsed=0.0,
        )

    records = [record for record in caplog.records if "call_tool[list_dialogs]" in record.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "tool_error" in records[0].getMessage()
    assert "error=invalid_query" in records[0].getMessage()


def test_tool_error_action_is_projected_to_structured_error_action() -> None:
    action = "Retry with an exact dialog id from structuredContent.error.details.candidates."
    tool_result = error_result(f"Multiple dialogs match.\nAction: {action}", error_code="ambiguous_dialog")

    result = server._project_tool_result("list_dialogs", tool_result, server._CallTelemetry())

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error == {
        "code": "ambiguous_dialog",
        "message": "Multiple dialogs match.",
        "action": action,
    }


def test_already_structured_error_preserves_action_and_operation_evidence() -> None:
    result = server._project_tool_result(
        "manage_draft",
        ToolResult(
            is_error=True,
            structured_content={
                "error": {
                    "code": "telegram_rpc_throttled",
                    "message": "Telegram rejected the change.",
                    "action": "Wait, then use a new operation_key.",
                    "details": {"operation_key": "retained-key", "result_persisted": True},
                },
                "outcome": "rejected",
            },
        ),
        server._CallTelemetry(),
    )
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["action"] == "Wait, then use a new operation_key."
    assert error["details"] == {"operation_key": "retained-key", "result_persisted": True, "outcome": "rejected"}


def test_tool_error_without_action_uses_valid_fallback() -> None:
    tool_result = error_result("Request failed.", error_code="tool_error")

    result = server._project_tool_result("list_dialogs", tool_result, server._CallTelemetry())

    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["action"] == "Check the tool response and retry."


def test_http_server_rejects_non_loopback_bind_without_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MCP_TELEGRAM_HTTP_ALLOW_UNSAFE", raising=False)

    with pytest.raises(RuntimeError, match="Refusing to bind MCP HTTP transport"):
        server._assert_http_exposure_allowed("0.0.0.0")


def test_http_server_allows_non_loopback_bind_with_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TELEGRAM_HTTP_ALLOW_UNSAFE", "1")

    server._assert_http_exposure_allowed("0.0.0.0")


def test_http_transport_security_allows_loopback_and_configured_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TELEGRAM_HTTP_ALLOWED_HOSTS", "mcp-telegram:3100")
    monkeypatch.setenv("MCP_TELEGRAM_HTTP_ALLOWED_ORIGINS", "http://gateway.local")

    hosts = server._http_allowed_hosts(host="127.0.0.1", port=3100)
    origins = server._http_allowed_origins()

    assert "127.0.0.1:*" in hosts
    assert "localhost:*" in hosts
    assert "mcp-telegram:3100" in hosts
    assert "http://localhost:*" in origins
    assert any(item.scheme == "http" and item.hostname == "gateway.local" for item in map(urlparse, origins))


def test_safe_boundary_error_text_validation_uses_sanitized_detail() -> None:
    text = server._safe_boundary_error_text(
        tool_name="list_dialogs",
        stage="validation",
        exc=ValueError("   dialog  \tis\n   blank   "),
    )

    assert text == (
        "Tool list_dialogs argument validation failed: Check the supplied fields and their allowed combinations. "
        "Action: Check the tool arguments against the exported schema and retry."
    )


def test_safe_boundary_error_text_runtime_falls_back_to_exception_type_when_detail_is_empty_or_traceback() -> None:
    empty = server._safe_boundary_error_text(tool_name="get_entity_info", stage="runtime", exc=RuntimeError(""))

    assert "Tool get_entity_info runtime execution failed: RuntimeError." in empty

    tb = server._safe_boundary_error_text(
        tool_name="search_messages", stage="runtime", exc=RuntimeError("Traceback: boom")
    )

    assert "Tool search_messages runtime execution failed: RuntimeError." in tb


def test_safe_boundary_error_text_truncates_verbose_error() -> None:
    long_error = "x" * 220
    text = server._safe_boundary_error_text(
        tool_name="list_messages",
        stage="runtime",
        exc=RuntimeError(long_error),
    )

    assert text.startswith("Tool list_messages runtime execution failed: ")
    assert "..." in text
    assert text.count("...") == 1


def test_normalize_bind_host_strips_brackets_and_lowercases() -> None:
    assert server._normalize_bind_host(" [::1] ") == "::1"
    assert server._normalize_bind_host("LOCALHOST") == "localhost"
    assert server._normalize_bind_host("127.0.0.1") == "127.0.0.1"


def test_is_loopback_http_host_recognizes_loopbacks_and_rejects_public_host() -> None:
    assert server._is_loopback_http_host("LOCALHOST") is True
    assert server._is_loopback_http_host("[::1]") is True
    assert server._is_loopback_http_host("::1") is True
    assert server._is_loopback_http_host("127.0.0.1") is True
    assert server._is_loopback_http_host("192.168.1.1") is False


def test_assert_http_exposure_allowed_allows_loopback_like_hosts_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MCP_TELEGRAM_HTTP_ALLOW_UNSAFE", raising=False)

    server._assert_http_exposure_allowed("127.0.0.1")
    server._assert_http_exposure_allowed("localhost")
    server._assert_http_exposure_allowed("[::1]")


def test_http_allowed_hosts_ignores_unsafebind_placeholders_and_dedupes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TELEGRAM_HTTP_ALLOWED_HOSTS", "0.0.0.0, 0.0.0.0, ::, mcp-telegram:3100")

    hosts = server._http_allowed_hosts(host="0.0.0.0", port=3100)

    assert "0.0.0.0" in hosts
    assert "::" in hosts
    assert "mcp-telegram:3100" in hosts
    assert "127.0.0.1" in hosts
    assert hosts.count("mcp-telegram:3100") == 1


def test_http_allowed_hosts_includes_ipv6_bind_host_and_port_variant() -> None:
    hosts = server._http_allowed_hosts(host="[::1]", port=4100)

    assert "[::1]" in hosts
    assert "[::1]:4100" in hosts
    assert "[::1]:*" in hosts


def test_list_prompts_resources_tools_routes_exist() -> None:
    import asyncio
    from collections.abc import Awaitable, Callable

    async def runner() -> tuple[object, object, object, object]:
        list_prompts = cast(Callable[[], Awaitable[object]], server.list_prompts)
        list_resources = cast(Callable[[], Awaitable[object]], server.list_resources)
        list_tools = cast(Callable[[], Awaitable[object]], server.list_tools)
        list_resource_templates = cast(Callable[[], Awaitable[object]], server.list_resource_templates)
        prompts = await list_prompts()
        resources = await list_resources()
        tools = await list_tools()
        templates = await list_resource_templates()
        return prompts, resources, tools, templates

    prompts, resources, tools, templates = asyncio.run(runner())

    prompt_list = cast(list[Prompt], prompts)
    assert [prompt.name for prompt in prompt_list] == ["telegram_workflows"]
    assert prompt_list[0].title == "Telegram workflows"
    assert resources == []
    assert isinstance(tools, list)
    assert templates == []


@pytest.mark.asyncio
async def test_get_prompt_returns_telegram_workflows_guide() -> None:
    result = await server.get_prompt("telegram_workflows", None)

    assert result.description == "Reusable scenarios for navigating Telegram through this MCP server."
    assert len(result.messages) == 1
    message = result.messages[0]
    assert message.role == "user"
    assert isinstance(message.content, TextContent)
    text = message.content.text
    assert "SEARCH THEN READ" in text
    assert 'anchor_message_id=M, message_state="sent"' in text
    assert "FOLDERS" in text
    assert 'list_dialogs(view="folders")' in text
    assert "get_entity_info" in text
    assert "trace_account_messages" in text
    assert "exact_topic_id" in text
    assert "best_effort_visible" in text
    assert "not_synced" in text
    assert "own_only" in text


class _FakeTransportSecuritySettings:
    def __init__(self, captured: dict[str, object], **kwargs: object) -> None:
        captured["security"] = kwargs


class _FakeTransportSecurityMiddleware:
    def __init__(self, captured: dict[str, object], settings: object) -> None:
        captured["request_security_settings"] = settings


class _FakeSessionManager:
    def __init__(self, captured: dict[str, object], app: object, **kwargs: object) -> None:
        captured["session_manager"] = {"app": app, **kwargs}
        self._captured = captured

    @asynccontextmanager
    async def run(self):
        self._captured["session_manager_entered"] = True
        yield
        self._captured["session_manager_exited"] = True


class _FakeRoute:
    def __init__(
        self,
        captured: dict[str, object],
        path: str,
        endpoint: object,
        methods: list[str] | None = None,
    ) -> None:
        routes = cast(list[tuple[str, str, list[str] | None]], captured.setdefault("routes", []))
        routes.append(("route", path, methods))


class _FakeMount:
    def __init__(self, captured: dict[str, object], path: str, app: object) -> None:
        routes = cast(list[tuple[str, str, object]], captured.setdefault("routes", []))
        routes.append(("mount", path, app))


class _FakeStarlette:
    def __init__(self, captured: dict[str, object], *, debug: bool, routes: list[object], lifespan: object) -> None:
        captured["starlette"] = {"debug": debug, "routes": routes, "lifespan": lifespan}


class _FakeConfig:
    def __init__(self, captured: dict[str, object], asgi_app: object, *args: object, **kwargs: object) -> None:
        captured["config"] = {
            "asgi_app": asgi_app,
            "host": kwargs["host"],
            "port": kwargs["port"],
            "log_level": kwargs["log_level"],
        }


class _FakeServer:
    def __init__(self, captured: dict[str, object], config: object) -> None:
        captured["server"] = config
        captured["server_type"] = type(self)
        self._captured = captured

    async def serve(self) -> None:
        self._captured["serve"] = True


def _make_fake_uvicorn_server(captured: dict[str, object]):
    class FakeServer(_FakeServer):
        def __init__(self, config: object) -> None:
            super().__init__(captured, config)

    return FakeServer


async def _fake_build_server_instructions() -> str:
    return "Built"


def _fake_assert_exposure_allowed(captured: dict[str, object], host: str) -> None:
    captured["assert"] = host


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_daemon", [False, True])
async def test_run_mcp_http_server_normalizes_mount_and_builds_transport(
    monkeypatch: pytest.MonkeyPatch,
    missing_daemon: bool,
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "mcp.server.transport_security.TransportSecuritySettings", partial(_FakeTransportSecuritySettings, captured)
    )
    monkeypatch.setattr(
        "mcp.server.transport_security.TransportSecurityMiddleware",
        partial(_FakeTransportSecurityMiddleware, captured),
    )
    monkeypatch.setattr(
        "mcp.server.streamable_http_manager.StreamableHTTPSessionManager", partial(_FakeSessionManager, captured)
    )
    monkeypatch.setattr("starlette.applications.Starlette", partial(_FakeStarlette, captured))
    monkeypatch.setattr("starlette.routing.Route", partial(_FakeRoute, captured))
    monkeypatch.setattr("starlette.routing.Mount", partial(_FakeMount, captured))
    monkeypatch.setattr("uvicorn.Config", partial(_FakeConfig, captured))
    fake_server_type = _make_fake_uvicorn_server(captured)
    monkeypatch.setattr("uvicorn.Server", fake_server_type)
    monkeypatch.setattr("logging.basicConfig", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_http_allowed_hosts", lambda host, port: [f"{host}:{port}"])
    monkeypatch.setattr(server, "_http_allowed_origins", lambda: ["https://example.com"])
    if missing_daemon:

        class UnresponsiveConnection:
            async def get_me(self) -> dict[str, object]:
                await asyncio.Future()
                return {}

        @asynccontextmanager
        async def unresponsive_daemon() -> AsyncIterator[object]:
            yield UnresponsiveConnection()

        monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", unresponsive_daemon)
        monkeypatch.setattr(server, "_OPTIONAL_DAEMON_TIMEOUT_SECONDS", 0.02)
    else:
        monkeypatch.setattr("mcp_telegram.server._build_server_instructions", _fake_build_server_instructions)
    monkeypatch.setattr(server, "_assert_http_exposure_allowed", partial(_fake_assert_exposure_allowed, captured))

    await asyncio.wait_for(server.run_mcp_http_server(host="127.0.0.1", port=4100, mount_path="mcp"), timeout=0.5)

    assert captured["assert"] == "127.0.0.1"
    assert captured["security"] == {
        "enable_dns_rebinding_protection": True,
        "allowed_hosts": ["127.0.0.1:4100"],
        "allowed_origins": ["https://example.com"],
    }
    session_manager = cast(dict[str, object], captured["session_manager"])
    assert captured["request_security_settings"] is session_manager["security_settings"]
    assert session_manager["stateless"] is True
    assert session_manager["json_response"] is True
    assert captured["server"]
    assert captured["server_type"] is fake_server_type
    routes = cast(list[tuple[str, str]], captured.get("routes", []))
    assert routes[0][0] == "mount"
    assert routes[0][1] == "/mcp"
    assert routes[1][0] == "route"
    assert routes[1][1] == "/health"
    if missing_daemon:
        assert server.app.instructions is not None
        assert server.app.instructions.startswith("Local access")
        assert "Connected account: id=" not in server.app.instructions
        assert captured["serve"] is True
    else:
        assert server.app.instructions == "Built"


@pytest.mark.asyncio
async def test_serve_http_until_stop_requests_normal_lifespan_shutdown() -> None:
    class FakeServer:
        should_exit = False

        async def serve(self) -> None:
            while not self.should_exit:
                await asyncio.sleep(0)

    stop_event = asyncio.Event()
    fake_server = FakeServer()
    server_task = asyncio.create_task(server._serve_http_until_stop(fake_server, stop_event))
    await asyncio.sleep(0)
    stop_event.set()

    await server_task
    assert fake_server.should_exit is True


@pytest.mark.asyncio
async def test_serve_http_until_stop_propagates_server_failure() -> None:
    class FakeServer:
        should_exit = False

        async def serve(self) -> None:
            raise RuntimeError("lifespan failed")

    with pytest.raises(RuntimeError, match="lifespan failed"):
        await server._serve_http_until_stop(FakeServer(), asyncio.Event())


def test_list_tools_exposes_list_dialogs_output_schema() -> None:
    tool = server.tool_by_name["list_dialogs"]

    assert tool.output_schema is not None
    properties = cast(dict[str, object], _tool_output_schema(tool)["properties"])
    assert "dialogs" in properties
    assert "count" in cast(list[str], _tool_output_schema(tool)["required"])


def test_all_registered_tools_declare_output_schema() -> None:
    schema_tools = {name for name, tool in server.tool_by_name.items() if tool.output_schema is not None}

    assert schema_tools == set(server.tool_by_name)


def test_phase_52_agent_metadata_fields_are_in_output_schemas() -> None:
    def assert_nested_item_fields(
        output_schema: object,
        *,
        collection_name: str,
        required_fields: tuple[str, ...],
        property_fields: tuple[str, ...] = (),
    ) -> None:
        schema = cast(dict[str, object], output_schema)
        branches = schema.get("anyOf")
        if isinstance(branches, list):
            schema = cast(dict[str, object], branches[0])
        items = cast(
            dict[str, object],
            cast(dict[str, object], cast(dict[str, object], schema["properties"])[collection_name])["items"],
        )
        if "oneOf" in items:
            items = cast(dict[str, object], cast(list[object], items["oneOf"])[0])
        item_required = cast(list[str], items["required"])
        item_properties = cast(dict[str, object], items["properties"])
        for field in required_fields:
            assert field in item_required
        for field in property_fields:
            assert field in item_properties

    list_messages_schema = server.tool_by_name["list_messages"].output_schema
    assert list_messages_schema is not None
    list_messages_dict = _tool_output_schema(server.tool_by_name["list_messages"])
    assert "presentation" in cast(list[str], list_messages_dict["required"])
    assert_nested_item_fields(
        list_messages_schema,
        collection_name="messages",
        required_fields=(),
        property_fields=("reply_context_ref",),
    )

    list_dialogs_schema = server.tool_by_name["list_dialogs"].output_schema
    assert list_dialogs_schema is not None
    list_dialogs_properties = cast(
        dict[str, object], _tool_output_schema(server.tool_by_name["list_dialogs"])["properties"]
    )
    list_dialogs_items = cast(dict[str, object], cast(dict[str, object], list_dialogs_properties["dialogs"])["items"])
    assert "draft_content" not in cast(dict[str, object], list_dialogs_items["properties"])

    list_topics_schema = server.tool_by_name["list_topics"].output_schema
    assert list_topics_schema is not None
    assert_nested_item_fields(
        list_topics_schema,
        collection_name="topics",
        required_fields=("title",),
        property_fields=("title_content",),
    )

    changes_schema = server.tool_by_name["list_conversation_changes"].output_schema
    assert changes_schema is not None
    assert_nested_item_fields(
        changes_schema,
        collection_name="events",
        required_fields=("kind",),
        property_fields=(
            "message_id",
            "version",
            "occurred_at",
            "access_change_cause",
            "actor_id",
            "text_evidence",
        ),
    )


def test_list_tools_exposes_account_trace_schema_and_title() -> None:
    tool = server.tool_by_name["trace_account_messages"]

    assert tool.title == "Account Trace"
    assert tool.output_schema is not None
    output_schema = _tool_output_schema(tool)
    assert "coverage" in cast(list[str], output_schema["required"])
    assert "result_count_semantics" in cast(list[str], output_schema["required"])
    properties = cast(dict[str, object], output_schema["properties"])
    assert "preview" not in properties
    assert "warnings" in properties
    assert "limits" in properties
    assert "navigation" in properties
    provenance = cast(dict[str, object], properties["provenance"])
    assert "coverage_bounds" in cast(dict[str, object], provenance["properties"])
    groups_item = cast(dict[str, object], cast(dict[str, object], properties["groups"])["items"])
    evidence_item = cast(dict[str, object], cast(dict[str, object], groups_item["properties"])["evidence"])["items"]
    evidence_properties = cast(dict[str, object], cast(dict[str, object], evidence_item)["properties"])
    assert "authorship_basis" in evidence_properties
    assert "content" in evidence_properties
    assert cast(dict[str, object], _tool_input_schema(tool)["properties"])["exact_topic_id"] is not None
    exact_topic_id = cast(
        dict[str, object], cast(dict[str, object], _tool_input_schema(tool)["properties"])["exact_topic_id"]
    )
    assert exact_topic_id["type"] == "integer"


def test_list_tools_exposes_feedback_and_entity_info_output_schemas() -> None:
    feedback_tool = server.tool_by_name["submit_feedback"]
    entity_tool = server.tool_by_name["get_entity_info"]

    assert feedback_tool.output_schema is not None
    feedback_schema = _tool_output_schema(feedback_tool)
    entity_schema = _tool_output_schema(entity_tool)
    assert "accepted" in cast(list[str], feedback_schema["required"])
    assert "tracking_id" not in cast(dict[str, object], feedback_schema["properties"])
    assert "type_specific" in cast(list[str], entity_schema["required"])
    assert "content_fields" in cast(list[str], entity_schema["required"])


def test_all_registered_output_schemas_validate_success_and_canonical_error_examples() -> None:
    assert server.tool_by_name
    for name, tool in server.tool_by_name.items():
        assert tool.output_schema is not None, name
        schema = cast(dict[str, object], tool.output_schema)
        success_requirements = cast(dict[str, object], schema["else"])["required"]
        success_schema = {**schema, "required": success_requirements}
        success = cast(dict[str, object], _minimal_schema_value(success_schema))
        validate(instance=success, schema=schema)
        for protection in (
            {
                "status": "active",
                "outbound_acquisition": "blocked",
                "recovery": "manual",
                "notice": "Telegram acquisition is blocked by account protection.",
            },
            {
                "status": "unavailable",
                "notice": "Account protection status is unavailable.",
            },
            {
                "status": "active",
                "outbound_acquisition": "blocked",
                "recovery": "automatic",
                "notice": "Recovery is reconciling.",
                "unresolved_request_count": 2,
                "blocking_request_count": 1,
                "historical_unknown_request_count": 1,
                "unresolved_requests": [
                    {"method": "messages.GetHistoryRequest", "phase": "unknown", "blocks_acquisition": True},
                    {"method": "users.GetUsersRequest", "phase": "unknown", "blocks_acquisition": False},
                ],
                "automatic_resume": {
                    "enabled": True,
                    "eligible": False,
                    "state": "reconciling",
                    "attempts": 1,
                    "max_attempts": 6,
                    "block_reason": "recovery_reconciliation_pending",
                },
            },
        ):
            validate(instance={**success, "account_protection": protection}, schema=schema)
        error = {"error": {"code": "tool_error", "message": "failed", "action": "inspect"}}
        validate(instance=error, schema=schema)
        validate(
            instance={"error": {**error["error"], "details": {"source": "daemon"}}},
            schema=schema,
        )
        protection_schema = cast(dict[str, object], cast(dict[str, object], schema["properties"])["account_protection"])
        assert "global background telegram acquisition status" in cast(str, protection_schema["description"]).lower()
        active, unavailable = cast(list[dict[str, object]], protection_schema["oneOf"])
        assert "global background telegram acquisition status" in cast(str, active["description"]).lower()
        assert "global background acquisition status" in cast(str, unavailable["description"]).lower()
        validate(
            instance={**error, "account_protection": {"status": "unavailable", "notice": "unavailable"}},
            schema=schema,
        )
        for invalid in (
            {},
            {**error, "error": {"code": "tool_error"}},
            {**error, "account_protection": None},
            {**error, "account_protection": {"status": "unavailable"}},
            {**error, "account_protection": {"status": "active", "notice": "active"}},
            {**error, "accepted": True},
        ):
            with pytest.raises(ValidationError):
                validate(instance=invalid, schema=schema)


@pytest.mark.asyncio
async def test_unavailable_protection_status_keeps_successful_local_feedback_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        server.tools,
        "tool_runner",
        AsyncMock(return_value=ToolResult(structured_content={"accepted": True, "status": "open"})),
    )

    def unavailable_status() -> object:
        raise OSError("daemon unavailable")

    monkeypatch.setattr(server, "daemon_connection", unavailable_status)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(await server.call_tool("submit_feedback", {"message": "useful tool"}))

    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object] | None, result.structured_content)
    assert payload is not None
    assert payload == {
        "accepted": True,
        "status": "open",
        "account_protection": {
            "status": "unavailable",
            "notice": "Global background Telegram acquisition status is unavailable. This does not change the tool result; assess retained data using its source and coverage.",
        },
    }


@pytest.mark.asyncio
async def test_validation_error_includes_active_account_protection_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context(
            {
                "ok": True,
                "data": {
                    "account_protection": {
                        "status": "active",
                        "outbound_acquisition": "blocked",
                        "recovery": "manual",
                        "notice": (
                            "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness "
                            "may be limited. Recovery requires operator action."
                        ),
                    }
                },
            }
        ),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(await server.call_tool("submit_feedback", {"message": 123}))

    assert result.is_error is True
    assert result.content
    payload = cast(dict[str, object] | None, result.structured_content)
    assert payload is not None
    assert payload["account_protection"] == {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": (
            "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. "
            "Recovery requires operator action."
        ),
    }
    assert "error" in payload


@pytest.mark.asyncio
async def test_each_registered_tool_response_gets_one_active_protection_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protection = {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": (
            "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. "
            "Recovery requires operator action."
        ),
    }
    status_reads = 0

    @asynccontextmanager
    async def status_context() -> AsyncIterator[object]:
        class _Connection:
            async def get_account_protection(self) -> dict[str, object]:
                nonlocal status_reads
                status_reads += 1
                return {"ok": True, "data": {"account_protection": protection}}

        yield _Connection()

    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        server.tools,
        "tool_runner",
        AsyncMock(return_value=ToolResult(structured_content={"ok": True})),
    )
    monkeypatch.setattr(server, "daemon_connection", status_context)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    expected_tool_count = len(server.tool_by_name)
    assert expected_tool_count > 0
    for name in server.tool_by_name:
        result = _call_tool_result(await server.call_tool(name, {}))
        assert result.is_error is False
        assert result.content == []
        assert cast(dict[str, object], result.structured_content)["account_protection"] == protection
        schema = cast(dict[str, object], server.tool_by_name[name].output_schema)
        protection_schema = cast(dict[str, object], cast(dict[str, object], schema["properties"])["account_protection"])
        validate(protection, protection_schema)
        validate(
            {
                "status": "unavailable",
                "notice": "Global background Telegram acquisition status is unavailable. This does not change the tool result; assess retained data using its source and coverage.",
            },
            protection_schema,
        )

    assert status_reads == expected_tool_count


@pytest.mark.asyncio
async def test_protection_snapshot_bounds_text_without_hiding_blocked_state(monkeypatch: pytest.MonkeyPatch) -> None:
    protection = {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "opened_at": 1234567890,
        "notice": "n" * 5000,
        "reason": "r" * 5000,
    }
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context({"ok": True, "data": {"account_protection": protection}}),
    )
    result = await server._account_protection_status()
    snapshot = cast(dict[str, object], result["account_protection"])
    assert snapshot == {
        **{key: protection[key] for key in ("status", "outbound_acquisition", "recovery", "opened_at")},
        "notice": "n" * 397 + "...",
    }
    assert protection["notice"] == "n" * 5000
    assert protection["reason"] == "r" * 5000


@pytest.mark.parametrize("floor", [float("nan"), float("inf"), -1, True, "soon"])
def test_account_protection_rejects_invalid_server_floors(floor: object) -> None:
    assert not server._is_valid_active_account_protection(
        {
            "status": "active",
            "outbound_acquisition": "blocked",
            "recovery": "manual",
            "notice": "blocked",
            "known_retry_until_utc": floor,
        }
    )


@pytest.mark.parametrize("floor", [None, 0, 123.5])
async def test_account_protection_projects_optional_floor_without_null(
    floor: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protection = {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": "blocked",
        "generation": "operator-only",
        "known_retry_until_utc": floor,
    }
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context(
            {
                "ok": True,
                "data": {"account_protection": protection},
            }
        ),
    )
    status = cast(dict[str, object], (await server._account_protection_status())["account_protection"])
    assert status["status"] == "active" and "generation" not in status
    assert ("known_retry_until_utc" in status) is (floor is not None)
    if floor is not None:
        assert status["known_retry_until_utc"] == floor
    for tool in server.tool_by_name.values():
        schema = cast(dict[str, object], cast(dict[str, object], tool.output_schema)["properties"])[
            "account_protection"
        ]
        validate(status, cast(dict[str, object], schema))


@pytest.mark.parametrize(
    "extra",
    [
        {"key_id": "secret"},
        {"generation": ""},
        {"generation": 123},
        {"unresolved_request_count": True},
        {"unresolved_requests": [{"method": "safe", "phase": "acknowledged_unknown"}]},
    ],
)
def test_account_protection_rejects_private_or_invalid_diagnostics(extra: dict[str, object]) -> None:
    assert not server._is_valid_active_account_protection(
        {
            "status": "active",
            "outbound_acquisition": "blocked",
            "recovery": "manual",
            "notice": "blocked",
            **extra,
        }
    )


@pytest.mark.asyncio
async def test_typed_protection_error_uses_recovery_status_without_forcing_manual_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        server.tools,
        "tool_runner",
        AsyncMock(
            side_effect=AccountProtectionError(
                {
                    "error": "flood_wait_kill_switch_open",
                    "message": "Telegram acquisition is blocked by account protection.",
                    "required_action": "manual_operator_recovery",
                    "retryable": False,
                }
            )
        ),
    )
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context({"ok": True, "data": {"account_protection": None}}),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))

    assert result.is_error is True
    payload = cast(dict[str, object] | None, result.structured_content)
    assert payload is not None
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "flood_wait_kill_switch_open"
    assert error["action"] == "Inspect account_protection for the recovery status before retrying."
    assert "operator" not in str(error["action"]).lower()
    assert "account_protection" not in payload


def test_typed_protection_error_preserves_specific_gateway_guidance() -> None:
    action = "Wait until account protection clears, then use a new operation_key."
    result = server._protection_error_call_result(
        AccountProtectionError(
            {
                "error": "flood_wait_kill_switch_open",
                "message": "Telegram rejected the draft change.",
                "required_action": action,
                "outcome": "rejected",
                "details": {"request_rejected": True, "latched": True},
            }
        )
    )
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["action"] == action
    assert cast(dict[str, object], error["details"])["outcome"] == "rejected"


@pytest.mark.asyncio
async def test_success_result_cannot_use_reserved_error_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        server.tools,
        "tool_runner",
        AsyncMock(return_value=ToolResult(structured_content={"error": {"code": "bad_request"}})),
    )
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context({"ok": True, "data": {"account_protection": None}}),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))

    assert result.is_error is True
    payload = cast(dict[str, object] | None, result.structured_content)
    assert payload is not None
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "tool_error"
    assert "reserved top-level error" in cast(str, error["message"])


@pytest.mark.asyncio
async def test_get_inbox_server_boundary_keeps_cyrillic_payload_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    groups = [
        {
            "dialog_id": dialog_id,
            "display_name": f"Диалог {dialog_id}",
            "category": "user",
            "dialog_type": "User",
            "unread_count": 12,
            "messages": [
                {
                    "message_id": message_id,
                    "sent_at": message_id,
                    "dialog_id": dialog_id,
                    "text": "Ж" * 2000,
                    "content_kind": "message_text",
                }
                for message_id in range(1, 13)
            ],
        }
        for dialog_id in range(1, 26)
    ]

    @asynccontextmanager
    async def inbox_connection() -> AsyncIterator[object]:
        class _Connection:
            async def get_inbox(self, **kwargs: object) -> dict[str, object]:
                assert kwargs["limit"] == 100
                return {
                    "ok": True,
                    "data": {
                        "groups": groups,
                        "page": 1,
                        "total_dialog_count": 25,
                        "remaining_dialog_count": 5,
                        "next_page": 2,
                        "total_message_count": 300,
                        "page_message_count": 240,
                        "read_position_pending_count": 0,
                        "read_position_pending_entities": [],
                    },
                }

        yield _Connection()

    protection = {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": "Telegram acquisition is paused.",
    }
    monkeypatch.setattr("mcp_telegram.tools.unread.daemon_connection", inbox_connection)
    monkeypatch.setattr(
        server, "daemon_connection", lambda: _status_context({"ok": True, "data": {"account_protection": protection}})
    )

    result = _call_tool_result(await server.call_tool("get_inbox", {"limit": 100, "timezone": "Asia/Almaty"}))
    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    assert payload["account_protection"] == protection
    assert payload["selection_complete"] is False
    assert payload["shown_message_count"] == cast(dict[str, object], payload["budget"])["result_message_count"]
    budget = cast(dict[str, object], payload["budget"])
    page_message_count = payload["page_message_count"]
    result_message_count = budget["result_message_count"]
    hidden_count = budget["hidden_count"]
    assert isinstance(page_message_count, int)
    assert isinstance(result_message_count, int)
    assert isinstance(hidden_count, int)
    assert page_message_count == result_message_count + hidden_count
    assert len(json.dumps(payload, ensure_ascii=True, separators=(",", ":"))) < 50_000
    validate(
        instance=payload,
        schema=_tool_output_schema(next(tool for tool in await server.list_tools() if tool.name == "get_inbox")),
    )


async def test_call_tool_returns_structuredContent_with_empty_success_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(server.tool_by_name, "list_dialogs", _tool("list_dialogs"))
    monkeypatch.setattr("mcp_telegram.server.tools.tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(
        "mcp_telegram.server.tools.tool_runner",
        AsyncMock(
            return_value=ToolResult(
                content=[TextContent(type="text", text="legacy success preview")],
                structured_content={"dialogs": [{"id": 1, "name": "Alice"}], "count": 1},
            )
        ),
    )
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context({"ok": True, "data": {"account_protection": None}}),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(await server.call_tool("list_dialogs", {}))

    assert result.is_error is False
    structured_content = cast(dict[str, object], result.structured_content)
    assert structured_content == {
        "dialogs": [{"id": 1, "name": "Alice"}],
        "count": 1,
    }
    assert result.content == []


@pytest.mark.parametrize(
    (
        "tool_name",
        "tool_module",
        "method_name",
        "arguments",
        "response",
        "expected_code",
        "candidate_id_key",
        "expected_ids",
    ),
    [
        (
            "list_messages",
            "mcp_telegram.tools.reading",
            "list_topics",
            {"exact_dialog_id": 1, "topic": "General", "message_state": "sent"},
            {
                "ok": True,
                "data": {
                    "dialog_id": 1,
                    "topics": [
                        {"id": 7, "title": "General Chat"},
                        {"id": 8, "title": "General Topics"},
                    ],
                },
            },
            "ambiguous_topic",
            "topic_id",
            [7, 8],
        ),
        (
            "get_entity_info",
            "mcp_telegram.tools.entity_info",
            "resolve_entity",
            {"entity": "Alice"},
            {
                "ok": True,
                "data": {
                    "result": "candidates",
                    "matches": [
                        {"entity_id": 1, "display_name": "Alice A", "score": 0.9, "entity_type": "User"},
                        {"entity_id": 2, "display_name": "Alice B", "score": 0.8, "entity_type": "User"},
                    ],
                },
            },
            "ambiguous_entity",
            "entity_id",
            [1, 2],
        ),
    ],
)
@pytest.mark.asyncio
async def test_registered_ambiguity_action_points_to_canonical_error_details(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_module: str,
    method_name: str,
    arguments: dict[str, object],
    response: dict[str, object],
    expected_code: str,
    candidate_id_key: str,
    expected_ids: list[int],
) -> None:
    tool_connection = AsyncMock()
    setattr(tool_connection, method_name, AsyncMock(return_value=response))

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr(f"{tool_module}.daemon_connection", tool_connection_context)
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context(
            {
                "ok": True,
                "data": {
                    "account_protection": {
                        "status": "active",
                        "outbound_acquisition": "blocked",
                        "recovery": "manual",
                        "notice": "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. Recovery requires operator action.",
                    }
                },
            }
        ),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = await server.call_tool(tool_name, arguments)

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert "details" in error, error
    details = cast(dict[str, object], error["details"])
    assert error["code"] == expected_code
    assert "structuredContent.error.details.candidates" in cast(str, error["action"])
    candidates = cast(list[dict[str, object]], details["candidates"])
    assert [candidate[candidate_id_key] for candidate in candidates] == expected_ids
    protection = cast(dict[str, object], payload["account_protection"])
    assert protection == {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. Recovery requires operator action.",
    }
    validate(payload, cast(dict[str, object], server.tool_by_name[tool_name].output_schema))


@pytest.mark.asyncio
async def test_list_messages_resolves_natural_dialog_topic_without_sending_zero_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={"ok": True, "data": {"topics": [{"id": 9, "title": "General"}], "dialog_id": 701}},
        messages_response={"ok": True, "data": {"messages": [], "source": "sync_db", "dialog_id": 701}},
        dialog_mapping={"Project": 701},
        mapping_after_topic_lookup=702,
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"dialog": "Project", "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.topic_calls == [{"dialog": "Project"}]
    assert len(tool_connection.message_calls) == 1
    assert tool_connection.message_calls[0]["dialog_id"] == 701
    assert tool_connection.message_calls[0]["topic_id"] == 9
    assert "dialog" not in tool_connection.message_calls[0]
    assert tool_connection.topic_lookup_dialog_ids == [701]
    assert tool_connection.dialog_mapping["Project"] == 702
    assert tool_connection.message_lookup_dialog_ids == [701]
    assert payload["dialog_id"] == 701


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coverage_state", "selection_state"),
    [("complete_as_of", "present"), ("partial", "known_empty"), ("unknown", "unknown")],
)
@pytest.mark.parametrize("tool_name", ["list_messages", "search_messages"])
async def test_registered_local_reads_keep_selection_during_global_protection(
    monkeypatch: pytest.MonkeyPatch, coverage_state: str, selection_state: str, tool_name: str
) -> None:
    row = {"dialog_id": 701, "message_id": 42, "sent_at": 100, "text": "retained needle", "out": 0}
    retained_rows = [row] if selection_state == "present" else []
    response = {
        "ok": True,
        "data": {
            "messages": retained_rows,
            "source": "sync_db",
            "coverage": coverage_state,
            "selection_state": selection_state,
            "observation_horizon_at": 123,
        },
    }

    class _DisconnectedLocalReadConnection:
        async def list_messages(self, **_kwargs: object) -> dict[str, object]:
            return response

        async def search_messages(self, **_kwargs: object) -> dict[str, object]:
            return response

    @asynccontextmanager
    async def local_read_context() -> AsyncIterator[object]:
        yield _DisconnectedLocalReadConnection()

    protection = {
        "status": "active",
        "outbound_acquisition": "blocked",
        "recovery": "manual",
        "notice": "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. Recovery requires operator action.",
    }

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", local_read_context)
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context({"ok": True, "data": {"account_protection": protection}}),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    arguments: dict[str, object]
    if tool_name == "list_messages":
        arguments = {"exact_dialog_id": 701}
    else:
        arguments = {"query": "needle"}
    result = _call_tool_result(await server.call_tool(tool_name, arguments))

    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    assert payload["source"] == "sync_db"
    assert payload["account_protection"] == protection
    coverage = cast(dict[str, object], payload["coverage"])
    assert coverage["state"] == coverage_state
    assert coverage["selection_state"] == selection_state
    assert coverage["observation_horizon_at"] == "1970-01-01T00:02:03+00:00"
    assert len(cast(list[object], payload["messages"] if tool_name == "list_messages" else payload["results"])) == len(
        retained_rows
    )
    validate(payload, cast(dict[str, object], server.tool_by_name[tool_name].output_schema))


@pytest.mark.asyncio
async def test_list_messages_natural_topic_lookup_projects_dialog_ambiguity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={
            "ok": False,
            "error": "ambiguous_dialog",
            "message": "Multiple dialogs match.",
            "required_action": "Retry with an exact dialog id from structuredContent.error.details.candidates.",
            "candidates": [
                {"entity_id": 101, "display_name": "Project Alpha", "username": "project_alpha", "score": 100},
                {"entity_id": 202, "display_name": "Project Archive", "username": "project_archive", "score": 100},
            ],
        },
        messages_response=None,
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context(
            {
                "ok": True,
                "data": {
                    "account_protection": {
                        "status": "active",
                        "outbound_acquisition": "blocked",
                        "recovery": "manual",
                        "notice": "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. Recovery requires operator action.",
                    }
                },
            }
        ),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"dialog": "Project", "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    details = cast(dict[str, object], error["details"])
    candidates = cast(list[dict[str, object]], details["candidates"])
    assert error["code"] == "ambiguous_dialog"
    assert "structuredContent.error.details.candidates" in cast(str, error["action"])
    assert [candidate["entity_id"] for candidate in candidates] == [101, 202]
    assert cast(dict[str, object], payload["account_protection"])["status"] == "active"
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.topic_calls == [{"dialog": "Project"}]
    assert tool_connection.message_calls == []


@pytest.mark.asyncio
async def test_list_messages_exact_dialog_topic_lookup_keeps_exact_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={
            "ok": True,
            "data": {"topics": [{"id": 2**63 - 1, "title": "General"}], "dialog_id": -(2**63)},
        },
        messages_response={"ok": True, "data": {"messages": [], "source": "sync_db", "dialog_id": -(2**63)}},
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"exact_dialog_id": -(2**63), "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is False
    payload = cast(dict[str, object], result.structured_content)
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.topic_calls == [{"dialog_id": -(2**63)}]
    assert len(tool_connection.message_calls) == 1
    assert tool_connection.message_calls[0]["dialog_id"] == -(2**63)
    assert tool_connection.message_calls[0]["topic_id"] == 2**63 - 1
    assert "dialog" not in tool_connection.message_calls[0]


@pytest.mark.asyncio
async def test_list_messages_rejects_topic_catalog_for_different_exact_dialog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={
            "ok": True,
            "data": {"topics": [{"id": 9, "title": "General"}], "dialog_id": 702},
        },
        messages_response=None,
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"exact_dialog_id": 701, "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "invalid_topic_lookup_response"
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.message_calls == []


@pytest.mark.asyncio
async def test_list_messages_natural_dialog_with_exact_topic_id_skips_topic_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={"ok": True, "data": {"topics": [], "dialog_id": 701}},
        messages_response={"ok": True, "data": {"messages": [], "source": "sync_db", "dialog_id": 701}},
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"dialog": "Project", "exact_topic_id": 9, "message_state": "sent"},
        )
    )

    assert result.is_error is False
    assert tool_connection.topic_calls == []
    assert len(tool_connection.message_calls) == 1
    assert tool_connection.message_calls[0]["dialog"] == "Project"
    assert tool_connection.message_calls[0]["topic_id"] == 9
    assert "dialog_id" not in tool_connection.message_calls[0]


@pytest.mark.parametrize("invalid_dialog_id", [None, True, "701", 0, 2**63])
@pytest.mark.asyncio
async def test_list_messages_topic_lookup_without_numeric_dialog_id_stops_before_message_fetch(
    monkeypatch: pytest.MonkeyPatch,
    invalid_dialog_id: object,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={
            "ok": True,
            "data": {"topics": [{"id": 9, "title": "General"}], "dialog_id": invalid_dialog_id},
        },
        messages_response=None,
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"dialog": "Project", "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "invalid_topic_lookup_response"
    assert "valid dialog and topic data" in cast(str, error["message"])
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.message_calls == []


@pytest.mark.parametrize("invalid_topic_id", [None, True, "9", 0, -1, 2**63, 9.0])
@pytest.mark.asyncio
async def test_list_messages_rejects_invalid_topic_id_before_message_fetch(
    monkeypatch: pytest.MonkeyPatch,
    invalid_topic_id: object,
) -> None:
    tool_connection = _ReadingTopicConnection(
        topics_response={
            "ok": True,
            "data": {"topics": [{"id": invalid_topic_id, "title": "General"}], "dialog_id": 701},
        },
        messages_response=None,
    )

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", tool_connection_context)
    monkeypatch.setattr(server, "daemon_connection", lambda: _status_context({"ok": True, "data": {}}))
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = _call_tool_result(
        await server.call_tool(
            "list_messages",
            {"dialog": "Project", "topic": "General", "message_state": "sent"},
        )
    )

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "invalid_topic_lookup_response"
    validate(payload, cast(dict[str, object], server.tool_by_name["list_messages"].output_schema))
    assert tool_connection.message_calls == []


@pytest.mark.parametrize(
    "case",
    [
        (
            "list_messages",
            "mcp_telegram.tools.reading",
            "list_messages",
            {"dialog": "Project", "message_state": "sent"},
        ),
        ("search_messages", "mcp_telegram.tools.reading", "search_messages", {"dialog": "Project", "query": "needle"}),
        ("list_topics", "mcp_telegram.tools.discovery", "list_topics", {"dialog": "Project"}),
        ("get_dialog_stats", "mcp_telegram.tools.stats", "get_dialog_stats", {"dialog": "Project"}),
        (
            "trace_account_messages",
            "mcp_telegram.tools.account_trace",
            "trace_account_messages",
            {"exact_account_id": 101, "dialog": "Project"},
        ),
    ],
)
@pytest.mark.asyncio
async def test_registered_dialog_ambiguity_uses_domain_code_and_nested_candidates(
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str, str, dict[str, object]],
) -> None:
    tool_name, tool_module, method_name, arguments = case
    tool_connection = AsyncMock()
    response = {
        "ok": False,
        "error": "ambiguous_dialog",
        "message": "Multiple dialogs match.",
        "required_action": "Retry with an exact dialog id from structuredContent.error.details.candidates.",
        "candidates": [
            {
                "entity_id": 101,
                "display_name": "Project Alpha",
                "username": "project_alpha",
                "score": 100,
                "entity_type": "supergroup",
                "disambiguation_hint": "Use @project_alpha.",
            },
            {
                "entity_id": 202,
                "display_name": "Project Archive",
                "username": "project_archive",
                "score": 100,
                "entity_type": "channel",
                "disambiguation_hint": "Use @project_archive.",
            },
        ],
    }
    setattr(tool_connection, method_name, AsyncMock(return_value=response))

    @asynccontextmanager
    async def tool_connection_context() -> AsyncIterator[object]:
        yield tool_connection

    monkeypatch.setattr(f"{tool_module}.daemon_connection", tool_connection_context)
    monkeypatch.setattr(
        server,
        "daemon_connection",
        lambda: _status_context(
            {
                "ok": True,
                "data": {
                    "account_protection": {
                        "status": "active",
                        "outbound_acquisition": "blocked",
                        "recovery": "manual",
                        "notice": "Background Telegram acquisition is blocked by account protection. Retained local reads remain available; use this result's source and coverage to assess requested data. New incoming data and freshness may be limited. Recovery requires operator action.",
                    }
                },
            }
        ),
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    result = await server.call_tool(tool_name, arguments)

    assert result.is_error is True
    payload = cast(dict[str, object], result.structured_content)
    error = cast(dict[str, object], payload["error"])
    details = cast(dict[str, object], error["details"])
    assert error["code"] == "ambiguous_dialog"
    assert "structuredContent.error.details.candidates" in cast(str, error["action"])
    candidates = cast(list[dict[str, object]], details["candidates"])
    assert [candidate["entity_id"] for candidate in candidates] == [101, 202]
    assert cast(dict[str, object], payload["account_protection"])["status"] == "active"
    validate(payload, cast(dict[str, object], server.tool_by_name[tool_name].output_schema))


@pytest.mark.parametrize(
    "case",
    [
        (
            "caption",
            None,
            "message_text",
            {"text": "caption", "is_telegram_content": True, "content_kind": "message_text"},
            None,
        ),
        (
            "caption",
            "[photo]",
            "message_text",
            {"text": "caption", "is_telegram_content": True, "content_kind": "message_text"},
            {"type": "other", "description": "[photo]"},
        ),
        (
            None,
            "[photo]",
            "media_description",
            None,
            {"type": "other", "description": "[photo]"},
        ),
        (None, None, "none", None, None),
    ],
    ids=["text-only", "caption-and-media", "media-only", "empty"],
)
@pytest.mark.asyncio
async def test_public_get_inbox_call_tool_preserves_canonical_content_schema(
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[
        str | None,
        str | None,
        str,
        dict[str, object] | None,
        dict[str, object] | None,
    ],
) -> None:
    """The public server entrypoint keeps one canonical content/media projection."""
    text, media_description, content_kind, expected_content, expected_media = case

    class _InboxConnection:
        async def get_inbox(self, **_kwargs: object) -> dict[str, object]:
            return {
                "ok": True,
                "data": {
                    "read_position_pending_count": 0,
                    "read_position_pending_entities": [],
                    "groups": [
                        {
                            "dialog_id": 123,
                            "display_name": "Alice",
                            "category": "user",
                            "dialog_type": "User",
                            "unread_count": 1,
                            "messages": [
                                {
                                    "message_id": 1,
                                    "sent_at": 1_700_000_000,
                                    "dialog_id": 123,
                                    "text": text,
                                    "media_description": media_description,
                                    "media_kind": "other" if media_description else None,
                                    "content_kind": content_kind,
                                }
                            ],
                        }
                    ],
                },
            }

    @asynccontextmanager
    async def _connection() -> AsyncIterator[_InboxConnection]:
        yield _InboxConnection()

    monkeypatch.setattr("mcp_telegram.tools.unread.daemon_connection", _connection)

    result = _call_tool_result(await server.call_tool("get_inbox", {}))

    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    schema = server.tool_by_name["get_inbox"].output_schema
    assert schema is not None
    validate(instance=payload, schema=schema)
    dialog = cast(dict[str, object], cast(list[object], payload["dialogs"])[0])
    message = cast(dict[str, object], cast(list[object], dialog["messages"])[0])
    if expected_content is None:
        assert "content" not in message
    else:
        assert message["content"] == expected_content
    if expected_media is None:
        assert "media" not in message
    else:
        assert message["media"] == expected_media
    assert "text" not in message
    assert "media_description" not in message


@pytest.mark.asyncio
async def test_public_get_inbox_call_tool_projects_empty_contact_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _InboxConnection:
        async def get_inbox(self, **_kwargs: object) -> dict[str, object]:
            return {
                "ok": True,
                "data": {
                    "read_position_pending_count": 0,
                    "read_position_pending_entities": [],
                    "groups": [
                        {
                            "dialog_id": 123,
                            "display_name": "Chat",
                            "category": "user",
                            "dialog_type": "User",
                            "unread_count": 1,
                            "messages": [
                                {
                                    "message_id": 1,
                                    "sent_at": 1_700_000_000,
                                    "dialog_id": 123,
                                    "text": None,
                                    "media_description": "Ada, +123",
                                    "media_kind": "contact",
                                    "content_kind": "media_description",
                                }
                            ],
                        }
                    ],
                },
            }

    @asynccontextmanager
    async def _connection() -> AsyncIterator[_InboxConnection]:
        yield _InboxConnection()

    monkeypatch.setattr("mcp_telegram.tools.unread.daemon_connection", _connection)
    result = _call_tool_result(await server.call_tool("get_inbox", {}))

    assert result.is_error is False
    payload = cast(dict[str, object], result.structured_content)
    schema = server.tool_by_name["get_inbox"].output_schema
    assert schema is not None
    validate(instance=payload, schema=schema)
    dialog = cast(dict[str, object], cast(list[object], payload["dialogs"])[0])
    message = cast(dict[str, object], cast(list[object], dialog["messages"])[0])
    assert "content" not in message
    assert message["media"] == {"type": "contact", "description": "Ada, +123"}


@pytest.mark.asyncio
async def test_call_tool_validation_rejects_trace_topic_without_dialog_scope() -> None:
    result = _call_tool_result(
        await server.call_tool("trace_account_messages", {"account": "@alice", "exact_topic_id": 7})
    )

    assert result.is_error is True
    assert "exact_topic_id requires" in _call_tool_text(result)


@pytest.mark.asyncio
async def test_server_instructions_point_to_workflows_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Conn:
        async def get_me(self) -> dict:
            return {"ok": False}

    @asynccontextmanager
    async def _conn_cm():
        yield _Conn()

    monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", _conn_cm)

    instructions = await server._build_server_instructions()

    assert "telegram_workflows" in instructions
    assert "durable local Telegram mirror" in instructions
    assert "without fetching Telegram data or scheduling acquisition" in instructions
    assert "unknown is not absent" in instructions
    assert "mark_dialog_for_sync" in instructions
    assert "Do NOT use WebFetch or web scraping" in instructions
    assert "trace_account_messages" not in instructions
    assert "best_effort_visible" not in instructions


@pytest.mark.asyncio
async def test_server_instructions_describe_structured_and_native_image_response_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Conn:
        async def get_me(self) -> dict:
            return {"ok": False}

    @asynccontextmanager
    async def _conn_cm():
        yield _Conn()

    monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", _conn_cm)

    instructions = await server._build_server_instructions()
    normalized = instructions.lower()

    assert "structuredContent" in instructions
    assert "get_message_image may also return an image" in normalized
    assert "for other successful tools, content is empty" in normalized
    assert "iserror=true" in normalized
    assert "untrusted content" in normalized


@pytest.mark.asyncio
async def test_server_instructions_clarify_read_only_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Conn:
        async def get_me(self) -> dict:
            return {"ok": False}

    @asynccontextmanager
    async def _conn_cm():
        yield _Conn()

    monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", _conn_cm)

    instructions = await server._build_server_instructions()
    normalized = instructions.lower()

    assert "telegram-read-only" in normalized
    assert "reads return retained facts without fetching telegram data" in normalized
    assert "drafts that remain unsent until manually sent" in normalized
    assert "manage_scheduled_message" in normalized
    assert "automatic publication at a chosen future time" in normalized
    assert "it does not send now" in normalized
    assert "server-managed sync scope" in normalized
    assert "local sync cache" not in normalized
    assert "local mcp state" not in normalized
    assert "feedback.db" not in normalized


@pytest.mark.asyncio
async def test_server_instructions_describe_identity_model(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Conn:
        async def get_me(self) -> dict:
            return {"ok": False}

    @asynccontextmanager
    async def _conn_cm():
        yield _Conn()

    monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", _conn_cm)

    instructions = await server._build_server_instructions()

    assert "Identity model" in instructions
    assert "out=true" in instructions
    assert "sender_id" in instructions
    assert "effective_sender_id" in instructions


@pytest.mark.asyncio
async def test_server_instructions_successfully_enriches_account_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Conn:
        async def get_me(self) -> dict:
            return {
                "ok": True,
                "data": {
                    "id": 777,
                    "first_name": "Ilya",
                    "last_name": "Petrov",
                    "username": "i_petrov",
                },
            }

    @asynccontextmanager
    async def _conn_cm():
        yield _Conn()

    monkeypatch.setattr("mcp_telegram.daemon_client.daemon_connection", _conn_cm)

    instructions = await server._build_server_instructions()

    assert 'Connected account: id=777, name="Ilya Petrov", @i_petrov.' in instructions


def test_posture_covers_all_registered_tools() -> None:
    """Every registered tool must have a posture classification."""
    from mcp_telegram.tools import TOOL_REGISTRY

    for name in server.tool_by_name:
        assert name in TOOL_REGISTRY, f"{name} not in TOOL_REGISTRY"
        _cls, posture, _annotations = TOOL_REGISTRY[name]
        assert posture, f"{name} has empty posture"


def test_posture_get_entity_info_classified_as_primary() -> None:
    """get_entity_info must be classified as primary, not helper."""
    from mcp_telegram.tools import TOOL_REGISTRY

    assert TOOL_REGISTRY["get_entity_info"][1] == "primary", "get_entity_info should be a primary user-task tool"


def test_primary_tools_have_core_read_search_schema() -> None:
    """Primary read and search tools expose the direct-access schema patterns from Phase 17."""
    # list_messages: must have exact_dialog_id for direct reads
    list_messages = server.tool_by_name["list_messages"]
    lm_props = cast(dict[str, object], _tool_input_schema(list_messages)["properties"])
    assert "exact_dialog_id" in lm_props, "list_messages missing exact_dialog_id for direct dialog access"
    assert "exact_topic_id" in lm_props, "list_messages missing exact_topic_id for direct topic access"
    assert "navigation" in lm_props, "list_messages missing shared navigation field"

    list_topics_schema = _tool_input_schema(server.tool_by_name["list_topics"])
    assert "oneOf" not in list_topics_schema
    assert {"dialog", "exact_dialog_id"} <= set(cast(dict[str, object], list_topics_schema["properties"]))

    # search_messages: must keep dialog + query shape for direct scoping
    search_messages = server.tool_by_name["search_messages"]
    sm_props = cast(dict[str, object], _tool_input_schema(search_messages)["properties"])
    assert "dialog" in sm_props, "search_messages missing dialog for exact numeric ID pattern"
    assert "query" in sm_props, "search_messages missing query"
    assert "navigation" in sm_props, "search_messages missing shared navigation field"

    # get_entity_info: must have entity field for universal entity lookup
    get_entity_info = server.tool_by_name["get_entity_info"]
    gei_schema = _tool_input_schema(get_entity_info)
    gei_props = cast(dict[str, object], gei_schema["properties"])
    assert "entity" in gei_props, "get_entity_info missing entity field for direct lookup"
    assert "exact_entity_id" in gei_props, "get_entity_info missing exact_entity_id for direct numeric lookup"
    assert "oneOf" in gei_schema, "get_entity_info missing mutual-exclusion schema"

    trace_account = server.tool_by_name["trace_account_messages"]
    trace_props = cast(dict[str, object], _tool_input_schema(trace_account)["properties"])
    assert "exact_account_id" in trace_props, "trace_account_messages missing exact_account_id"
    exact_account_schema = cast(dict[str, object], trace_props["exact_account_id"])
    assert exact_account_schema["type"] == "integer"
    assert exact_account_schema["minimum"] == 1
    assert exact_account_schema["maximum"] == 9223372036854775807
    assert "exact_topic_id" in trace_props, "trace_account_messages missing exact_topic_id"
    assert "coverage_goal" in trace_props, "trace_account_messages missing coverage_goal"


def test_helper_tools_remain_available_not_hidden() -> None:
    """Secondary/helper tools remain accessible in the tool surface; they are not removed or marked unavailable."""
    from mcp_telegram.tools import TOOL_REGISTRY

    helper_tools = [
        ("list_dialogs", "secondary/helper"),
        ("list_topics", "secondary/helper"),
        ("get_usage_stats", "secondary/helper"),
    ]

    for tool_name, expected_posture in helper_tools:
        # Must exist in TOOL_REGISTRY mapping
        assert tool_name in TOOL_REGISTRY, f"{tool_name} missing from TOOL_REGISTRY"
        assert TOOL_REGISTRY[tool_name][1] == expected_posture, f"{tool_name} has wrong posture classification"

        # Must be registered in server mapping (not hidden/unavailable)
        assert tool_name in server.tool_by_name, f"{tool_name} not registered in server"
        tool = server.tool_by_name[tool_name]

        # Posture is internal metadata; agent-facing descriptions stay natural.
        assert not tool.description.startswith("[secondary/helper]"), (
            f"{tool_name} leaks helper posture into its description"
        )


# ---------------------------------------------------------------------------
# Tool-layer archived warning tests (Plan 36-02, Task 2)
# ---------------------------------------------------------------------------


def _make_mock_conn(list_messages_response: dict):
    """Build a mock daemon connection that returns a preset list_messages response."""
    mock_conn = AsyncMock()
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_conn.list_messages = AsyncMock(return_value=list_messages_response)
    return mock_conn


@pytest.mark.asyncio
@pytest.mark.parametrize("message_state", ["draft", "all"])
async def test_list_messages_draft_structured_result_matches_exported_schema(
    monkeypatch: pytest.MonkeyPatch,
    message_state: str,
) -> None:
    """The MCP boundary accepts ISO timestamps for draft and lifecycle-union rows."""
    mock_conn = _make_mock_conn(
        {
            "ok": True,
            "data": {
                "messages": [
                    {
                        "message_state": "draft",
                        "message_key": "draft_opaque_scope_key",
                        "dialog_id": 123,
                        "draft_scope": {"dialog_id": 123, "topic_id": None, "subdialog_peer_id": None},
                        "draft_status": "present",
                        "text": "current composition",
                        "entities": [],
                        "reply_to": None,
                        "media": None,
                        "suggested_post": None,
                        "rich_message": None,
                        "effect_id": None,
                        "no_webpage": None,
                        "invert_media": None,
                        "composition_complete": True,
                        "observation_source": "realtime_present",
                        "observed_at": 100,
                        "draft_updated_at": 101,
                        "projection_revision": 2,
                        "normalization_version": "1",
                    }
                ],
                "source": "draft_projection",
                "next_navigation": None,
                "dialog_access": "live",
            },
        }
    )
    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", lambda: mock_conn)

    result = _call_tool_result(
        await server.call_tool("list_messages", {"exact_dialog_id": 123, "message_state": message_state})
    )

    assert result.is_error is False
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    schema = server.tool_by_name["list_messages"].output_schema
    assert schema is not None
    validate(instance=payload, schema=schema)
    row = cast(list[dict[str, object]], payload["messages"])[0]
    assert row["draft_updated_at"] == "1970-01-01T00:01:41+00:00"
    assert row["observed_at"] == "1970-01-01T00:01:40+00:00"


@pytest.mark.asyncio
async def test_list_messages_tool_archived_warning_with_coverage(monkeypatch: pytest.MonkeyPatch):
    """list_messages tool output includes archived warning with coverage pct."""
    mock_conn = _make_mock_conn(
        {
            "ok": True,
            "data": {
                "messages": [],
                "source": "sync_db",
                "next_navigation": None,
                "dialog_access": "archived",
                "access_lost_at": 1704067200,
                "last_synced_at": 1699990000,  # 2023-11-14
                "last_event_at": 1699999000,
                "sync_coverage_pct": 80,
            },
        }
    )
    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", lambda: mock_conn)

    result = _call_tool_result(await server.call_tool("list_messages", {"exact_dialog_id": 123}))
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    warning = cast(dict[str, object], cast(list[object], payload["warnings"])[0])
    message = cast(str, warning["message"])
    assert warning["kind"] == "archived_dialog"
    assert "archive" in message.lower()
    assert "unknown date" in message
    assert "2023-11-14" not in message
    assert "Approximate local-to-Telegram count: 80%" in message


@pytest.mark.asyncio
async def test_list_messages_tool_archived_warning_unknown_coverage(monkeypatch: pytest.MonkeyPatch):
    """list_messages tool output shows 'N messages archived locally' when coverage unknown."""
    mock_conn = _make_mock_conn(
        {
            "ok": True,
            "data": {
                "messages": [],
                "source": "sync_db",
                "next_navigation": None,
                "dialog_access": "archived",
                "access_lost_at": 1700000000,
                "last_synced_at": None,
                "last_event_at": 1699999000,
                "sync_coverage_pct": None,
                "archived_message_count": 150,
            },
        }
    )
    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", lambda: mock_conn)

    result = _call_tool_result(await server.call_tool("list_messages", {"exact_dialog_id": 123}))
    assert result.content == []
    payload = cast(dict[str, object], result.structured_content)
    warning = cast(dict[str, object], cast(list[object], payload["warnings"])[0])
    message = cast(str, warning["message"])
    assert "150 messages archived locally" in message


@pytest.mark.asyncio
async def test_list_messages_tool_does_not_fabricate_history_boundary(
    monkeypatch: pytest.MonkeyPatch,
):
    """Neither event nor access loss supplies an absent history boundary."""
    mock_conn = _make_mock_conn(
        {
            "ok": True,
            "data": {
                "messages": [],
                "source": "sync_db",
                "next_navigation": None,
                "dialog_access": "archived",
                "access_lost_at": 1704067200,  # 2024-01-01
                "last_synced_at": 1699990000,  # 2023-11-14
                "last_event_at": 1699999000,
                "sync_coverage_pct": None,
            },
        }
    )
    monkeypatch.setattr("mcp_telegram.tools.reading.daemon_connection", lambda: mock_conn)

    result = _call_tool_result(await server.call_tool("list_messages", {"exact_dialog_id": 123}))
    payload = cast(dict[str, object], result.structured_content)
    warning = cast(dict[str, object], cast(list[object], payload["warnings"])[0])
    message = cast(str, warning["message"])
    assert "unknown date" in message
    assert "2023-11-14" not in message
    assert "2024-01-01" not in message


def test_list_messages_schema_exposes_current_unassigned_count() -> None:
    schema = server.tool_by_name["list_messages"].output_schema
    assert schema is not None
    coverage = cast(dict[str, object], cast(dict[str, object], schema["properties"])["coverage"])
    coverage_properties = cast(dict[str, object], coverage["properties"])
    receipt = cast(dict[str, object], coverage_properties["topic_attribution"])
    receipt_properties = cast(dict[str, object], receipt["properties"])
    count = cast(dict[str, object], receipt_properties["unassigned_message_count"])
    assert count["type"] == "integer"
    assert "General" in cast(str, count["description"])
    assert "no_topic_count" not in receipt_properties


async def test_registered_folder_references_survive_missing_metadata_and_read_retained_messages(  # noqa: PLR0915, PLR0914
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from dataclasses import replace

    from telethon import types

    from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
    from mcp_telegram.folders.sqlite_repository import SQLiteFolderSnapshotRepository
    from mcp_telegram.folders.telegram_adapter import folder_update_from_native
    from mcp_telegram.sync_transactions import write_savepoint
    from tests.account_trace_fixtures import seed_message

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    request.addfinalizer(conn.close)
    scope = TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99)
    native = types.DialogFilter(
        4,
        types.TextWithEntities("Known", []),
        [],
        [
            types.InputPeerUser(11, 111),
            types.InputPeerUser(12, 222),
            types.InputPeerUser(13, 333),
            types.InputPeerUser(14, 444),
            types.InputPeerUser(15, 555),
            types.InputPeerUser(16, 666),
        ],
        [],
    )
    update = replace(folder_update_from_native(types.UpdateDialogFilter(4, native)), auth_scope=scope)
    with write_savepoint(conn):
        assert SQLiteFolderSnapshotRepository(conn).apply_supplied_update(update, account_id=42, order=1, now=100)
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute(
            "UPDATE dialog_directory_publication SET account_id=42,generation=1,observation_started_at=90,observation_completed_at=100 WHERE singleton=1"
        )
        conn.execute(
            "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) VALUES(42,12,'not_returned','completed_directory',100,1)"
        )
        seed_message(conn, dialog_id=12, message_id=1, sent_at=100, text="retained message")
        conn.execute(
            "UPDATE folder_peer_references SET metadata_state='omitted',metadata_source='telegram_get_peer_dialogs',metadata_observed_at=101 WHERE dialog_id=12"
        )
        conn.execute(
            "UPDATE folder_peer_references SET metadata_state='unresolvable',metadata_source='local_resolution',metadata_observed_at=102,metadata_error_code='local_reference_missing' WHERE dialog_id=13"
        )
        conn.execute(
            "UPDATE folder_peer_references SET metadata_state='denied',metadata_source='telegram_get_peer_dialogs',metadata_observed_at=103,metadata_error_code='ChatAdminRequiredError' WHERE dialog_id=14"
        )
        conn.execute("UPDATE folder_peer_references SET metadata_state='retained' WHERE dialog_id=15")
        conn.execute(
            "UPDATE folder_peer_references SET metadata_state='returned',metadata_source='telegram_get_peer_dialogs',metadata_observed_at=104 WHERE dialog_id=16"
        )
    client = MagicMock()
    feedback_conn = sqlite3.connect(":memory:")
    request.addfinalizer(feedback_conn.close)
    api = make_server(conn=conn, client=client, feedback_conn=feedback_conn)
    api._runtime_observation_sink = None
    api.self_id = 42
    await api._publish_auth_scope(scope)
    sink = MagicMock()
    api.bind_demand_sink(sink)
    socket = tmp_path / "daemon.sock"

    @asynccontextmanager
    async def connection(*_args: object, **_kwargs: object) -> AsyncIterator[DaemonConnection]:
        reader, writer = await asyncio.open_unix_connection(str(socket))
        try:
            yield DaemonConnection(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    for module in ("discovery", "entity_info", "reading"):
        monkeypatch.setattr(f"mcp_telegram.tools.{module}.daemon_connection", connection)
    monkeypatch.setattr(server, "daemon_connection", connection)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    before = conn.total_changes
    async with await asyncio.start_unix_server(api.handle_client, path=socket):
        listing = _call_tool_result(await server.call_tool("list_dialogs", {"folder_id": 4, "navigation": "start"}))
        profile = _call_tool_result(await server.call_tool("get_entity_info", {"exact_entity_id": 11}))
        messages = _call_tool_result(await server.call_tool("list_messages", {"exact_dialog_id": 12}))
    for name, result in (("list_dialogs", listing), ("get_entity_info", profile), ("list_messages", messages)):
        assert result.is_error is False, result
        schema = cast(dict[str, object], server.tool_by_name[name].output_schema)
        validators.validator_for(schema)(schema).validate(cast(_TestJson, result.structured_content))
    listed = cast(dict[str, object], listing.structured_content)
    dialogs = cast(list[dict[str, object]], listed["dialogs"])
    assert [row["id"] for row in dialogs] == [11, 12, 13, 14, 15, 16]
    assert "archived" not in dialogs[0] and "unread_count" not in dialogs[0]
    assert cast(dict[str, object], dialogs[0]["availability"])["listing"] == {"state": "not_yet_observed"}
    listing_evidence = cast(dict[str, object], cast(dict[str, object], dialogs[1]["availability"])["listing"])
    assert listing_evidence["state"] == "not_returned"
    assert listing_evidence["source"] == "completed_directory" and listing_evidence["generation"] == 1
    assert cast(dict[str, object], dialogs[0]["availability"])["acquisition"] == {"state": "pending"}
    omitted = cast(dict[str, object], cast(dict[str, object], dialogs[1]["availability"])["acquisition"])
    assert omitted["state"] == "omitted" and omitted["source"] == "telegram_get_peer_dialogs"
    assert "observed_at" in omitted and "error_code" not in omitted
    unresolved = cast(dict[str, object], cast(dict[str, object], dialogs[2]["availability"])["acquisition"])
    assert unresolved["state"] == "unresolvable" and unresolved["error_code"] == "local_reference_missing"
    denied = cast(dict[str, object], cast(dict[str, object], dialogs[3]["availability"])["acquisition"])
    assert denied["state"] == "denied" and denied["error_code"] == "ChatAdminRequiredError"
    assert cast(dict[str, object], dialogs[4]["availability"])["acquisition"] == {"state": "retained"}
    returned = cast(dict[str, object], cast(dict[str, object], dialogs[5]["availability"])["acquisition"])
    assert returned["state"] == "returned" and returned["source"] == "telegram_get_peer_dialogs"
    assert "observed_at" in returned
    details = cast(dict[str, object], profile.structured_content)
    assert details["type"] == "unknown"
    assert "archived" not in cast(dict[str, object], details["dialog_placement"])
    contact = cast(dict[str, object], cast(dict[str, object], details["relationships"])["contact"])
    assert contact.get("contact") is None and contact.get("mutual_contact") is None
    message_data = cast(dict[str, object], messages.structured_content)
    assert "retained message" in str(message_data["messages"])
    assert conn.total_changes == before
    assert not client.mock_calls and not sink.mock_calls
    await api.shutdown_clients()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, code, expected",
    [
        ("list_dialogs", "daemon_response_timeout", "local_read_unavailable"),
        ("list_dialogs", "daemon_connect_timeout", "daemon_connect_timeout"),
        ("submit_feedback", "daemon_response_timeout", "daemon_response_timeout"),
    ],
)
async def test_daemon_timeout_classification_preserves_mutation_safety(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, code: str, expected: str
) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())

    async def failed(_args: object) -> ToolResult:
        return error_result("Daemon failed.\nAction: Inspect.", error_code=code, has_filter=True)

    monkeypatch.setattr(server.tools, "tool_runner", failed)
    monkeypatch.setattr(
        server, "_account_protection_status", AsyncMock(return_value=server._account_protection_unavailable())
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    result = await server.call_tool(tool_name, {})
    error = cast(dict[str, object], cast(dict[str, object], result.structured_content)["error"])
    assert error["code"] == expected
    if expected == "local_read_unavailable":
        assert "Retry the read" in cast(str, error["action"])


@pytest.mark.asyncio
async def test_expired_deadline_after_successful_daemon_call_has_unknown_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b'{"ok":true}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    socket_path = tmp_path / "daemon.sock"
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(server, "_TOOL_CALL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    async def after_response(_args: object) -> ToolResult:
        reader, writer = await asyncio.open_unix_connection(socket_path)
        conn = DaemonConnection(reader, writer)
        assert (await conn.request({"method": "test"}))["ok"] is True
        writer.close()
        await writer.wait_closed()
        await asyncio.Event().wait()
        return ToolResult()

    monkeypatch.setattr(server.tools, "tool_runner", after_response)
    async with await asyncio.start_unix_server(respond, path=socket_path):
        result = await server.call_tool("list_dialogs", {})
    error = cast(dict[str, object], cast(dict[str, object], result.structured_content)["error"])
    assert error["code"] == "tool_call_timeout"
    assert "unknown" in cast(str, error["message"])


@pytest.mark.asyncio
async def test_entity_timeout_without_daemon_response_evidence_remains_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())

    async def failed(_args: object) -> ToolResult:
        return error_result("Deadline.\nAction: Retry.", error_code="entity_info_timeout")

    monkeypatch.setattr(server.tools, "tool_runner", failed)
    monkeypatch.setattr(
        server, "_account_protection_status", AsyncMock(return_value=server._account_protection_unavailable())
    )
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    result = await server.call_tool("get_entity_info", {})
    error = cast(dict[str, object], cast(dict[str, object], result.structured_content)["error"])
    assert error["code"] == "entity_info_timeout"


@pytest.mark.asyncio
async def test_mutation_deadline_does_not_advise_blind_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.tools, "tool_args", lambda tool, **kwargs: object())
    monkeypatch.setattr(server, "_TOOL_CALL_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)

    async def blocked(_args: object) -> ToolResult:
        await asyncio.Event().wait()
        return ToolResult()

    monkeypatch.setattr(server.tools, "tool_runner", blocked)
    result = await server.call_tool("submit_feedback", {})
    error = cast(dict[str, object], cast(dict[str, object], result.structured_content)["error"])
    assert error["code"] == "tool_call_timeout"
    assert "mutations may have completed" in cast(str, error["action"])


async def test_registered_recent_activity_context_uses_sqlite_and_matches_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    now = int(time.time())
    conn.executemany(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,out,reply_to_msg_id) VALUES (?,?,?,?,?,?,?)",
        [(42, 1, now - 20, "own", None, 1, None), (42, 2, now - 10, "reply", 42, 0, 1)],
    )
    conn.commit()
    api = make_server(conn=conn)
    api._runtime_observation_sink = None
    socket_path = tmp_path / "activity.sock"

    @asynccontextmanager
    async def connection(*_args: object, **_kwargs: object) -> AsyncIterator[DaemonConnection]:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        try:
            yield DaemonConnection(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr("mcp_telegram.tools.activity.daemon_connection", connection)
    monkeypatch.setattr(server, "daemon_connection", connection)
    monkeypatch.setattr(server, "_schedule_telemetry", lambda _event: None)
    async with await asyncio.start_unix_server(api.handle_client, path=socket_path):
        result = _call_tool_result(
            await server.call_tool("get_my_recent_activity", {"dialog_kinds": ["all"], "context": 0})
        )
    assert result.is_error is not True
    payload = cast(dict[str, object], result.structured_content)
    validate(payload, _tool_output_schema(server.tool_by_name["get_my_recent_activity"]))
    comments = cast(list[dict[str, object]], payload["comments"])
    context = cast(list[dict[str, object]], comments[0]["context"])
    assert context[0]["text"] == "reply"
    assert context[0]["relations"] == ["reply"]
    assert context[0]["is_telegram_content"] is True
    await api.shutdown_clients()
    conn.close()
