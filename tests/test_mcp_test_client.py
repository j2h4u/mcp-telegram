from __future__ import annotations

import json
import re
import socket
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
from devtools.mcp_client.cli import print_json, redact_script_output
from devtools.mcp_client.client import (
    DEFAULT_TIMEOUT_SECONDS,
    HttpMcpClient,
    McpClientError,
    McpTestClient,
    _assert_step_expectations,
    _validate_expectations,
    execute_script_steps,
    load_script_steps,
)

from mcp_telegram import server


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_mcp_test_client_timeout_covers_bounded_long_running_tools() -> None:
    assert DEFAULT_TIMEOUT_SECONDS == 30.0


async def test_http_client_reports_refused_connection() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = cast(int, sock.getsockname()[1])
        with pytest.raises(McpClientError, match="MCP connection failed"):
            await HttpMcpClient(f"http://127.0.0.1:{port}/mcp", timeout_seconds=60).start()


def test_mcp_test_client_prints_utf8_without_json_ascii_escapes(capsys: pytest.CaptureFixture[str]) -> None:
    print_json({"text": "Привет"}, compact=False)

    captured = capsys.readouterr()
    assert "Привет" in captured.out
    assert "\\u041f" not in captured.out


def test_mcp_test_client_script_asserts_structured_paths() -> None:
    result = {
        "content": [{"type": "text", "text": "1 dialog"}],
        "isError": False,
        "structuredContent": {
            "dialogs": [{"id": 123, "name": "Alice"}],
            "count": 1,
        },
    }

    _assert_step_expectations(
        index=1,
        action="call_tool",
        result=result,
        expect={
            "path_exists": ["structuredContent.dialogs.0.name"],
            "path_not_exists": ["structuredContent.dialogs.0.missing"],
            "path_nonempty": ["structuredContent.dialogs"],
        },
    )


@pytest.mark.parametrize("kind", ["tool", "prompt"])
def test_script_list_names_report_missing_in_requested_order(kind: str) -> None:
    with pytest.raises(McpClientError, match=rf"script step 2 is missing {kind}s: \['missing', 'other'\]"):
        _assert_step_expectations(
            index=2,
            action=f"list_{kind}s",
            result=[{"name": "present"}, {}],
            expect={f"{kind}_names_include": ["missing", "present", "other"]},
        )


@pytest.mark.parametrize(
    "expect",
    [
        {"is_eror": False},
        {"one_of": []},
        {"one_of": [{}]},
        {"one_of": [{"is_error": False}, {"unknown": True}]},
        {"one_of": [{"is_error": False}, {"path_exists": []}]},
        {"one_of": [{"is_error": False}, {"is_error": None}]},
        {"one_of": [{"is_error": False}, {"one_of": []}]},
        {"tool_names_include": ["x"]},
        {"is_error": None},
    ],
)
async def test_script_rejects_invalid_expectations_even_in_unselected_branch(expect: dict[str, object]) -> None:
    client = cast(McpTestClient, AsyncMock())
    cast(AsyncMock, client.call_tool).return_value = {"isError": False}
    with pytest.raises(ValueError):
        await execute_script_steps(client, [{"action": "call_tool", "name": "x", "expect": expect}])
    cast(AsyncMock, client.call_tool).assert_not_awaited()


@pytest.mark.parametrize("path", [".field", "field.", "structuredContent..count"])
@pytest.mark.parametrize("field", ["path_equals", "path_exists", "path_not_exists", "path_nonempty"])
async def test_script_rejects_empty_path_segments_before_call(field: str, path: str) -> None:
    client = cast(McpTestClient, AsyncMock())
    expected = {path: 1} if field == "path_equals" else [path]
    with pytest.raises(ValueError):
        await execute_script_steps(client, [{"action": "call_tool", "name": "x", "expect": {field: expected}}])
    cast(AsyncMock, client.call_tool).assert_not_awaited()


async def test_script_rejects_empty_tool_path_segment_before_call() -> None:
    client = cast(McpTestClient, AsyncMock())
    with pytest.raises(ValueError):
        await execute_script_steps(
            client,
            [{"action": "list_tools", "expect": {"tool_expectations": {"x": {"inputSchema..type": "object"}}}}],
        )
    cast(AsyncMock, client.list_tools).assert_not_awaited()


async def test_script_rejects_null_expectation_before_call() -> None:
    client = cast(McpTestClient, AsyncMock())
    with pytest.raises(ValueError):
        await execute_script_steps(client, [{"action": "call_tool", "name": "x", "expect": None}])
    cast(AsyncMock, client.call_tool).assert_not_awaited()


async def test_script_enforces_siblings_after_matching_alternative() -> None:
    client = cast(McpTestClient, AsyncMock())
    cast(AsyncMock, client.call_tool).return_value = {"isError": False, "structuredContent": {"count": 0}}
    with pytest.raises(McpClientError, match="expected path"):
        await execute_script_steps(
            client,
            [
                {
                    "action": "call_tool",
                    "name": "x",
                    "expect": {
                        "one_of": [{"is_error": False}, {"is_error": True}],
                        "path_equals": {"structuredContent.count": 1},
                    },
                }
            ],
        )


async def test_script_accepts_matching_alternative_and_siblings() -> None:
    client = cast(McpTestClient, AsyncMock())
    cast(AsyncMock, client.call_tool).return_value = {"isError": False, "structuredContent": {"count": 1}}
    results = await execute_script_steps(
        client,
        [
            {
                "action": "call_tool",
                "name": "x",
                "expect": {
                    "one_of": [{"is_error": True}, {"is_error": False}],
                    "path_equals": {"structuredContent.count": 1},
                },
            }
        ],
    )
    assert len(results) == 1


def test_shipped_smoke_expectation_grammar() -> None:
    for path in (_repo_root() / "devtools/mcp_client").glob("smoke-*.json"):
        script = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        for index, step in enumerate(cast(list[dict[str, object]], script["steps"]), 1):
            if "expect" in step:
                action = step["action"]
                assert isinstance(action, str)
                _validate_expectations(index, action, step["expect"])


def test_mcp_test_client_redacts_structured_content() -> None:
    payload = [
        {
            "action": "call_tool",
            "name": "get_inbox",
            "result": {
                "content": [{"type": "text", "text": "sensitive rendered text"}],
                "structuredContent": {
                    "dialogs": [
                        {
                            "name": "Sensitive Name",
                            "messages": [{"text": "Sensitive structured text"}],
                        }
                    ]
                },
                "isError": False,
            },
        }
    ]

    redacted = cast(list[dict[str, object]], redact_script_output(payload))

    rendered = json.dumps(redacted, ensure_ascii=False)
    assert "[REDACTED " in rendered
    assert "[REDACTED structuredContent]" in rendered
    assert "sensitive rendered text" not in rendered
    assert "Sensitive Name" not in rendered
    assert "Sensitive structured text" not in rendered


def test_mcp_test_client_expands_env_placeholders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script_path = tmp_path / "script.json"
    script_path.write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "action": "call_tool",
                        "name": "trace_account_messages",
                        "arguments": {"account": "${MCP_TG_SMOKE_ACCOUNT}"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MCP_TG_SMOKE_ACCOUNT", "12345")

    steps = load_script_steps(script_path)

    assert steps[0]["arguments"]["account"] == "12345"


def test_mcp_test_client_missing_env_placeholder_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script_path = tmp_path / "script.json"
    script_path.write_text(
        json.dumps({"steps": [{"action": "call_tool", "name": "x", "arguments": {"account": "${MISSING_VAR}"}}]}),
        encoding="utf-8",
    )
    monkeypatch.delenv("MISSING_VAR", raising=False)

    with pytest.raises(ValueError, match="MISSING_VAR"):
        load_script_steps(script_path)


def test_smoke_scripts_use_snake_case_tool_names() -> None:
    exposed_pascal_case = re.compile(r"\b(?:Get|List|Search|Submit|Mark)[A-Z]\w*")
    for relative_path in (
        "devtools/mcp_client/smoke-no-daemon.json",
        "devtools/mcp_client/smoke-integration.json",
        "devtools/mcp_client/smoke-account-trace.json",
    ):
        text = (_repo_root() / relative_path).read_text(encoding="utf-8")
        assert exposed_pascal_case.search(text) is None


def test_integration_smoke_calls_only_registered_read_only_tools() -> None:
    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-integration.json").read_text(encoding="utf-8")),
    )

    for step in cast(list[dict[str, object]], script["steps"]):
        if step.get("action") != "call_tool":
            continue
        tool_name = step.get("name")
        assert isinstance(tool_name, str)
        tool = server.tool_by_name.get(tool_name)
        assert tool is not None, tool_name
        assert tool.annotations is not None, tool_name
        assert tool.annotations.read_only_hint is True, tool_name


def test_no_daemon_smoke_expects_all_registered_tools_and_output_schemas() -> None:
    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-no-daemon.json").read_text(encoding="utf-8")),
    )
    steps = cast(list[dict[str, object]], script["steps"])
    list_tools_expect = cast(dict[str, object], steps[0]["expect"])
    registered_tools = set(server.tool_by_name)

    assert set(cast(list[str], list_tools_expect["tool_names_include"])) == registered_tools
    tool_expectations = cast(dict[str, dict[str, object]], list_tools_expect["tool_expectations"])
    assert set(tool_expectations) == registered_tools
    for tool_name, path_map in tool_expectations.items():
        assert path_map["outputSchema.type"] == "object", tool_name


def test_no_daemon_native_management_steps_use_valid_arguments() -> None:
    from mcp_telegram.tools.contact_notes import ManageContactNote
    from mcp_telegram.tools.contacts import ListContacts, ManageContact
    from mcp_telegram.tools.folders import GetFolder, ManageFolder

    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-no-daemon.json").read_text(encoding="utf-8")),
    )
    models = {
        "get_folder": GetFolder,
        "manage_folder": ManageFolder,
        "manage_contact_note": ManageContactNote,
        "list_contacts": ListContacts,
        "manage_contact": ManageContact,
    }
    steps = cast(list[dict[str, object]], script["steps"])
    for name, model in models.items():
        step = next(step for step in steps if step.get("name") == name)
        model.model_validate(step["arguments"])
        expect = cast(dict[str, object], step["expect"])
        assert expect["is_error"] is True
        assert "not running" in cast(list[str], expect["content_text_contains"])


def test_integration_smoke_reads_folder_without_requiring_fresh_catalog() -> None:
    from mcp_telegram.tools.folders import GetFolder

    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-integration.json").read_text(encoding="utf-8")),
    )
    steps = cast(list[dict[str, object]], script["steps"])
    step = next(step for step in steps if step.get("name") == "get_folder")
    GetFolder.model_validate(step["arguments"])
    expect = cast(dict[str, object], step["expect"])
    assert expect["is_error"] is False
    assert {"structuredContent.account_id", "structuredContent.presence"} <= set(cast(list[str], expect["path_exists"]))
    assert "structuredContent.presence" not in cast(dict[str, object], expect["path_equals"])


def _expectation_branches(expect: dict[str, object]) -> list[dict[str, object]]:
    one_of = expect.get("one_of")
    if one_of is None:
        return [expect]
    branches = cast(list[object], one_of)
    return [branch for branch in branches if isinstance(branch, dict)]


def test_successful_smoke_steps_assert_structured_content_paths_not_text_parsing() -> None:
    for relative_path in (
        "devtools/mcp_client/smoke-no-daemon.json",
        "devtools/mcp_client/smoke-integration.json",
        "devtools/mcp_client/smoke-account-trace.json",
    ):
        script = cast(dict[str, object], json.loads((_repo_root() / relative_path).read_text(encoding="utf-8")))
        for step in cast(list[dict[str, object]], script["steps"]):
            if step.get("action") != "call_tool":
                continue
            for expect in _expectation_branches(cast(dict[str, object], step.get("expect", {}))):
                if expect.get("is_error") is not False:
                    continue
                structured_paths = [
                    path
                    for key in ("path_exists", "path_nonempty")
                    for path in cast(list[object], expect.get(key, []))
                    if isinstance(path, str)
                ]
                assert any(path.startswith("structuredContent") for path in structured_paths), (
                    relative_path,
                    step.get("name"),
                )
                assert "content_text_contains" not in expect, (relative_path, step.get("name"))


def test_integration_smoke_dialog_errors_assert_canonical_error_codes() -> None:
    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-integration.json").read_text(encoding="utf-8")),
    )
    topic_step = next(
        step
        for step in cast(list[dict[str, object]], script["steps"])
        if step.get("name") == "list_topics" and "one_of" in cast(dict[str, object], step.get("expect", {}))
    )
    branches = _expectation_branches(cast(dict[str, object], topic_step["expect"]))
    expected_codes = {"dialog_not_found", "dialog_directory_incomplete", "stale_local_directory"}
    actual_codes = {
        cast(dict[str, object], branch["path_equals"]).get("structuredContent.error.code") for branch in branches
    }

    assert actual_codes == expected_codes
    assert all("structuredContent.error" not in cast(dict[str, object], branch["path_equals"]) for branch in branches)


def test_no_daemon_smoke_expects_backend_errors() -> None:
    script = cast(
        dict[str, object],
        json.loads((_repo_root() / "devtools/mcp_client/smoke-no-daemon.json").read_text(encoding="utf-8")),
    )
    backend_tools = set(server.tool_by_name)

    steps = cast(list[dict[str, object]], script["steps"])
    assert "get_dialog_stats" in cast(list[str], cast(dict[str, object], steps[0]["expect"])["tool_names_include"])
    for step in steps:
        if step.get("action") == "call_tool" and step.get("name") in backend_tools:
            assert cast(dict[str, object], step["expect"])["is_error"] is True
