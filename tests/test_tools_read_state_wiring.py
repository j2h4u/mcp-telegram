"""Tool-layer IPC wiring tests for Phase 39.3 read-state (Task 3).

These tests verify that tools/reading.py and tools/unread.py correctly extract
``read_state`` / ``dialog_type`` / ``read_state_per_dialog`` from daemon response
dicts and thread them into the formatters. Rendered-output assertions where
possible (HIGH-1 + HIGH-3 resolution).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TypedDict, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mcp_telegram.tools.reading import (
    ListMessages,
    SearchMessages,
    list_messages,
    search_messages,
)
from mcp_telegram.tools.unread import GetInbox, get_inbox

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_conn(method_name: str, response: dict) -> MagicMock:
    conn = MagicMock()
    setattr(conn, method_name, AsyncMock(return_value=response))
    return conn


@asynccontextmanager
async def _patched_connection(conn: MagicMock) -> AsyncIterator[MagicMock]:
    yield conn


def _patch_daemon(module_path: str, conn: MagicMock):
    return patch(module_path, return_value=_patched_connection(conn))


def _unix(h: int, m: int = 0) -> int:
    # 2026-04-21 fixed day anchor
    base = 1_776_000_000  # arbitrary stable unix ts
    return base + h * 3600 + m * 60


def _collapsed_rs() -> dict:
    return {
        "inbox_unread_count": 0,
        "inbox_cursor_state": "populated",
        "outbox_unread_count": 0,
        "outbox_cursor_state": "populated",
    }


def _split_rs_inbox_unread() -> dict:
    return {
        "inbox_unread_count": 2,
        "inbox_cursor_state": "populated",
        "inbox_oldest_unread_date": _unix(10, 0),
        "inbox_max_id_anchor": 5,
        "outbox_unread_count": 0,
        "outbox_cursor_state": "populated",
    }


@dataclass(frozen=True)
class _DMRowOptions:
    message_id: int = 1
    out: int = 0
    sent_at: int = 1_776_000_000
    text: str = "hello"
    dialog_id: int = 111
    dialog_name: str | None = None
    sender_id: int | None = 111
    sender_first_name: str | None = "Alice"


class _ReadStateHeader(TypedDict):
    header_lines: list[str]
    state: dict[str, object] | None
    dialog_type: str | None


def _dm_row(*, opts: _DMRowOptions | None = None, **kwargs: object) -> dict[str, object]:
    if opts is None:
        opts = _DMRowOptions()
    if kwargs:
        opts = replace(opts, **kwargs)
    r: dict[str, object] = {
        "message_id": opts.message_id,
        "out": opts.out,
        "sent_at": opts.sent_at,
        "text": opts.text,
        "sender_id": opts.sender_id,
        "sender_first_name": opts.sender_first_name,
        "is_service": 0,
        "dialog_id": opts.dialog_id,
        "effective_sender_id": opts.sender_id,
    }
    if opts.dialog_name is not None:
        r["dialog_name"] = opts.dialog_name
    return r


# ---------------------------------------------------------------------------
# list_messages MCP tool (end-to-end via mocked daemon)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_tool_renders_header_in_output() -> None:
    """Daemon response with read_state + dialog_type='User' → header appears in output."""
    response = {
        "ok": True,
        "data": {
            "messages": [_dm_row(message_id=1, text="hey")],
            "source": "sync",
            "read_state": _split_rs_inbox_unread(),
            "dialog_type": "User",
        },
    }
    conn = _make_conn("list_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await list_messages(ListMessages(exact_dialog_id=111))
    assert result.content == ()
    assert result.structured_content is not None
    structured = cast(dict[str, object], result.structured_content)
    read_state = cast(_ReadStateHeader, structured["read_state"])
    assert read_state["header_lines"][0].startswith("[inbox: 2 unread from peer")


@pytest.mark.asyncio
async def test_list_messages_tool_renders_inline_marker_in_output() -> None:
    """When read_state + page rows set up a boundary/tail, at least one marker appears."""
    # Two incoming messages: id=3 (seen, <=cursor 5) and id=10 (unseen, >cursor 5)
    rs = {
        "inbox_unread_count": 1,
        "inbox_cursor_state": "populated",
        "inbox_oldest_unread_date": _unix(11, 0),
        "inbox_max_id_anchor": 5,
        "outbox_unread_count": 0,
        "outbox_cursor_state": "populated",
    }
    response = {
        "ok": True,
        "data": {
            "messages": [
                _dm_row(message_id=3, out=0, text="seen"),
                _dm_row(message_id=10, out=0, text="unseen"),
            ],
            "source": "sync",
            "read_state": rs,
            "dialog_type": "User",
        },
    }
    conn = _make_conn("list_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await list_messages(ListMessages(exact_dialog_id=111))
    assert result.content == ()
    assert result.structured_content is not None
    structured = cast(dict[str, object], result.structured_content)
    markers = [
        cast(dict[str, object], marker)["label"]
        for message in cast(list[dict[str, object]], structured["messages"])
        for marker in cast(list[dict[str, object]], message.get("read_markers", []))
    ]
    assert any(
        marker in markers
        for marker in [
            "[I read up to here]",
            "[unread by me]",
            "[peer read up to here]",
            "[unread by peer]",
        ]
    )


@pytest.mark.asyncio
async def test_list_messages_tool_non_dm_omits_header() -> None:
    """dialog_type='Channel' → no read-state header lines in output."""
    response = {
        "ok": True,
        "data": {
            "messages": [_dm_row(message_id=1)],
            "source": "sync",
            "read_state": None,
            "dialog_type": "Channel",
        },
    }
    conn = _make_conn("list_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await list_messages(ListMessages(exact_dialog_id=-100500))
    assert result.content == ()
    assert result.structured_content is not None
    structured = cast(dict[str, object], result.structured_content)
    read_state = cast(_ReadStateHeader, structured["read_state"])
    assert read_state["header_lines"] == []


@pytest.mark.asyncio
async def test_list_messages_tool_backward_compat_no_read_state_in_response() -> None:
    """Pre-39.3 daemon response (no read_state/dialog_type) → renders without header."""
    response = {
        "ok": True,
        "data": {
            "messages": [_dm_row(message_id=1)],
            "source": "sync",
        },
    }
    conn = _make_conn("list_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await list_messages(ListMessages(exact_dialog_id=111))
    assert result.content == ()
    assert result.structured_content is not None
    structured = cast(dict[str, object], result.structured_content)
    assert structured["read_state"] is None


@pytest.mark.asyncio
async def test_list_messages_structures_dialog_type_read_state() -> None:
    """Daemon read_state and dialog_type are surfaced in structuredContent."""
    response = {
        "ok": True,
        "data": {
            "messages": [_dm_row(message_id=1)],
            "source": "sync",
            "read_state": _collapsed_rs(),
            "dialog_type": "User",
        },
    }
    conn = _make_conn("list_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await list_messages(ListMessages(exact_dialog_id=111))
    assert result.content == ()
    assert result.structured_content is not None
    structured = cast(dict[str, object], result.structured_content)
    read_state = cast(_ReadStateHeader, structured["read_state"])
    assert read_state["dialog_type"] == "User"
    assert read_state["state"] == _collapsed_rs()


# ---------------------------------------------------------------------------
# search_messages MCP tool (end-to-end)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_tool_renders_per_dialog_header_block() -> None:
    """Daemon response carries read_state_per_dialog → tool renders header block."""
    rows = [
        _dm_row(message_id=1, dialog_id=111, dialog_name="Alice", text="ping"),
        _dm_row(message_id=2, dialog_id=222, dialog_name="Bob", text="ping"),
    ]
    rs_map = {
        111: _split_rs_inbox_unread(),
        222: _collapsed_rs(),
    }
    response = {
        "ok": True,
        "data": {
            "messages": rows,
            "read_state_per_dialog": rs_map,
        },
    }
    conn = _make_conn("search_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await search_messages(SearchMessages(query="ping"))
    assert result.content == ()
    assert result.structured_content is not None
    read_state = cast(
        dict[str, _ReadStateHeader], cast(dict[str, object], result.structured_content)["read_state_per_dialog"]
    )
    assert read_state["111"]["header_lines"][0].startswith("[inbox: 2 unread from peer")
    assert read_state["222"]["header_lines"] == ["[read-state: all caught up]"]


@pytest.mark.asyncio
async def test_search_tool_backward_compat_no_read_state_per_dialog() -> None:
    """Daemon response without read_state_per_dialog → no header block."""
    rows = [_dm_row(message_id=1, dialog_id=111, dialog_name="Alice", text="ping")]
    response = {"ok": True, "data": {"messages": rows}}
    conn = _make_conn("search_messages", response)
    with _patch_daemon("mcp_telegram.tools.reading.daemon_connection", conn):
        result = await search_messages(SearchMessages(query="ping"))
    assert result.content == ()
    assert result.structured_content is not None
    assert cast(dict[str, object], result.structured_content)["read_state_per_dialog"] == {}


# ---------------------------------------------------------------------------
# get_inbox MCP tool (end-to-end)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _UnreadGroupOptions:
    dialog_id: int
    display_name: str
    read_state: dict | None
    dialog_type: str | None
    category: str = "human"
    msg_text: str = "hey"
    msg_id: int = 1


def _unread_group(*, opts: _UnreadGroupOptions | None = None, **kwargs: object) -> dict[str, object]:
    if opts is None:
        opts = _UnreadGroupOptions(dialog_id=0, display_name="", read_state=None, dialog_type=None)
    if kwargs:
        opts = replace(opts, **kwargs)
    g: dict[str, object] = {
        "dialog_id": opts.dialog_id,
        "display_name": opts.display_name,
        "unread_count": 1,
        "unread_mentions_count": 0,
        "category": opts.category,
        "messages": [
            {
                "message_id": opts.msg_id,
                "out": 0,
                "sent_at": 1_776_000_000,
                "text": opts.msg_text,
                "sender_id": opts.dialog_id,
                "sender_first_name": opts.display_name,
                "is_service": 0,
                "dialog_id": opts.dialog_id,
                "effective_sender_id": opts.dialog_id,
            }
        ],
    }
    if opts.read_state is not None:
        g["read_state"] = opts.read_state
    if opts.dialog_type is not None:
        g["dialog_type"] = opts.dialog_type
    return g


@pytest.mark.asyncio
async def test_unread_tool_renders_per_chat_header() -> None:
    """Each DM chat block in rendered output has exactly one header preceding its messages."""
    groups = [
        _unread_group(
            dialog_id=111,
            display_name="Alice",
            read_state=_split_rs_inbox_unread(),
            dialog_type="User",
            msg_text="hey A",
        ),
        _unread_group(
            dialog_id=222,
            display_name="Bob",
            read_state=_collapsed_rs(),
            dialog_type="User",
            msg_text="hey B",
            msg_id=2,
        ),
    ]
    response = {
        "ok": True,
        "data": {
            "groups": groups,
            "read_position_pending_count": 0,
            "read_position_pending_entities": [],
        },
    }
    conn = _make_conn("get_inbox", response)
    with _patch_daemon("mcp_telegram.tools.unread.daemon_connection", conn):
        result = await get_inbox(GetInbox())
    assert result.content == ()
    assert result.structured_content is not None
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    first_read_state = cast(_ReadStateHeader, dialogs[0]["read_state"])
    second_read_state = cast(_ReadStateHeader, dialogs[1]["read_state"])
    assert first_read_state["header_lines"][0].startswith("[inbox: 2 unread from peer")
    assert second_read_state["header_lines"] == ["[read-state: all caught up]"]


@pytest.mark.asyncio
async def test_unread_tool_renders_collapsed_header_when_chat_caught_up() -> None:
    """DM group with collapsed read_state → '[read-state: all caught up]'."""
    groups = [
        _unread_group(
            dialog_id=111,
            display_name="Alice",
            read_state=_collapsed_rs(),
            dialog_type="User",
        ),
    ]
    response = {
        "ok": True,
        "data": {
            "groups": groups,
            "read_position_pending_count": 0,
            "read_position_pending_entities": [],
        },
    }
    conn = _make_conn("get_inbox", response)
    with _patch_daemon("mcp_telegram.tools.unread.daemon_connection", conn):
        result = await get_inbox(GetInbox())
    assert result.content == ()
    structured = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    assert cast(_ReadStateHeader, structured[0]["read_state"])["header_lines"] == ["[read-state: all caught up]"]


@pytest.mark.asyncio
async def test_unread_tool_renders_split_header_when_inbox_unread() -> None:
    """Split form for DM with inbox unread."""
    groups = [
        _unread_group(
            dialog_id=111,
            display_name="Alice",
            read_state=_split_rs_inbox_unread(),
            dialog_type="User",
        ),
    ]
    response = {
        "ok": True,
        "data": {
            "groups": groups,
            "read_position_pending_count": 0,
            "read_position_pending_entities": [],
        },
    }
    conn = _make_conn("get_inbox", response)
    with _patch_daemon("mcp_telegram.tools.unread.daemon_connection", conn):
        result = await get_inbox(GetInbox())
    assert result.content == ()
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    header_lines = cast(_ReadStateHeader, dialogs[0]["read_state"])["header_lines"]
    assert header_lines[0].startswith("[inbox: 2 unread from peer")
    assert header_lines[1] == "[outbox: all read by peer]"


@pytest.mark.asyncio
async def test_unread_tool_no_header_for_non_dm_group() -> None:
    """Non-DM group (dialog_type != 'User') → no header for that block."""
    groups = [
        _unread_group(
            dialog_id=-100500,
            display_name="Some Channel",
            read_state=None,
            dialog_type="Channel",
            category="channel",
        ),
    ]
    response = {
        "ok": True,
        "data": {
            "groups": groups,
            "read_position_pending_count": 0,
            "read_position_pending_entities": [],
        },
    }
    conn = _make_conn("get_inbox", response)
    with _patch_daemon("mcp_telegram.tools.unread.daemon_connection", conn):
        result = await get_inbox(GetInbox())
    assert result.content == ()
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    assert cast(_ReadStateHeader, dialogs[0]["read_state"])["header_lines"] == []


@pytest.mark.asyncio
async def test_unread_tool_backward_compat_no_read_state() -> None:
    """Groups without read_state/dialog_type → no header lines (legacy daemon)."""
    groups = [
        _unread_group(
            dialog_id=111,
            display_name="Alice",
            read_state=None,
            dialog_type=None,
        ),
    ]
    response = {
        "ok": True,
        "data": {
            "groups": groups,
            "read_position_pending_count": 0,
            "read_position_pending_entities": [],
        },
    }
    conn = _make_conn("get_inbox", response)
    with _patch_daemon("mcp_telegram.tools.unread.daemon_connection", conn):
        result = await get_inbox(GetInbox())
    assert result.content == ()
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    assert dialogs[0]["read_state"] is None
