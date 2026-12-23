"""Structured output tests for ListDialogs DIFF-04 fields + snapshot_age annotation.

Phase 44 Plan 02 — covers:
- DIFF-04: mentions/reactions/draft fields on dialog rows
- LISTDIALOGS-04: snapshot_age_h annotation when stale
- bootstrap_pending banner when dialogs snapshot is empty (Plan 01 contract)
- draft_text with embedded double quotes (cosmetic acceptance T-44-07)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import TextContent

from mcp_telegram.sync_read_model import build_sync_read_model
from mcp_telegram.tools._base import ToolResult
from mcp_telegram.tools.discovery import ListDialogs, ListTopics, list_dialogs, list_topics


@dataclass(frozen=True)
class _DialogDictOptions:
    dialog_id: int = 100
    name: str | None = "Alice"
    type_: str | None = "User"
    unread_mentions_count: int = 0
    unread_reactions_count: int = 0
    draft_text: str | None = None
    is_self: bool = False


def _make_dialog_dict(*, opts: _DialogDictOptions | None = None, **kwargs: object) -> dict[str, object]:
    if opts is None:
        opts = _DialogDictOptions()
    if kwargs:
        opts = replace(opts, **kwargs)
    return {
        "id": opts.dialog_id,
        "name": opts.name,
        "type": opts.type_,
        "topic_capability": "unknown",
        "last_message_at": 1700000000,
        "first_message_at": None,
        "unread_count": 0,
        "members": None,
        "joined_at": None,
        "created_at": None,
        "access_lost_at": None,
        "unread_in": None,
        "unread_out": None,
        "unread_mentions_count": opts.unread_mentions_count,
        "unread_reactions_count": opts.unread_reactions_count,
        "draft_text": opts.draft_text,
        "scheduled_count": 0,
        "next_scheduled_at": None,
        "unresolved_scheduled_count": 0,
        "scheduled_coverage": {"state": "unknown"},
        "inclusion_basis": None,
        "folder_ids": [],
        "folders": [],
        "archived": False,
        "is_self": opts.is_self,
        **build_sync_read_model(
            persisted_status="synced",
            history_depth_complete=True,
            enrollment_enabled=True,
            last_synced_at=1700000000,
            last_event_at=None,
            last_delta_checked_at=None,
            saved_message_count=0,
            total_messages=None,
            now=1700000000,
        ).to_wire(),
    }


def _patched_daemon(response: dict[str, object]):
    conn = MagicMock()
    conn.list_dialogs = AsyncMock(return_value=response)
    conn.upsert_entities = AsyncMock(return_value={"ok": True, "upserted": 0})

    @asynccontextmanager
    async def _cm():
        yield conn

    return patch("mcp_telegram.tools.discovery.daemon_connection", side_effect=_cm)


def _canonical_catalog(*, dialogs: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "ok": True,
        "data": {
            "dialogs": [] if dialogs is None else dialogs,
            "snapshot_age_h": None,
            "directory_coverage": {
                "status": "never",
                "publication_generation": None,
                "observation_started_at": None,
                "age_seconds": None,
                "refresh_status": "pending",
                "reason": None,
                "lookup_complete": False,
                "lookup_fresh": False,
            },
            "scheduled_coverage": {"state": "unknown", "account_id": None},
            "draft_coverage": {"state": "unknown", "account_id": None, "reason": "draft_sync_not_observed"},
            "bootstrap_pending": False,
            "scope": "all",
            "folder_snapshot": {
                "generation": None,
                "status": "unavailable",
                "completed_at": None,
                "age_seconds": None,
                "complete": False,
            },
        },
    }


def _error_text(result: ToolResult) -> str:
    assert result.content
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


@pytest.mark.asyncio
async def test_list_dialogs_accepts_canonical_empty_catalog() -> None:
    with _patched_daemon(_canonical_catalog()):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is False
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    assert structured["dialogs"] == []
    assert structured["count"] == 0
    assert structured["bootstrap_pending"] is False
    assert structured["scope"] == "all"


@pytest.mark.asyncio
async def test_list_dialogs_surfaces_self_marker() -> None:
    dialog = _make_dialog_dict(is_self=True)
    with _patched_daemon(_canonical_catalog(dialogs=[dialog])):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is False
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    assert dialogs[0]["is_self"] is True


@pytest.mark.parametrize(
    "joined,created", [(None, None), (1700000000, None), (None, 1600000000), (1700000000, 1600000000)]
)
async def test_list_dialogs_exposes_only_known_dates(joined: int | None, created: int | None) -> None:
    dialog = _make_dialog_dict()
    dialog.update(joined_at=joined, created_at=created)
    with _patched_daemon(_canonical_catalog(dialogs=[dialog])):
        result = await list_dialogs(ListDialogs())
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], result.structured_content)["dialogs"])
    assert "created" not in dialogs[0]
    assert dialogs[0].get("joined_at") == ("2023-11-14T22:13:20+00:00" if joined else None)
    assert dialogs[0].get("created_at") == ("2020-09-13T12:26:40+00:00" if created else None)
    assert ("joined_at" in dialogs[0]) is (joined is not None)
    assert ("created_at" in dialogs[0]) is (created is not None)


@pytest.mark.asyncio
async def test_list_topics_saved_messages_action_is_specific() -> None:
    conn = MagicMock()
    conn.list_topics = AsyncMock(
        return_value={
            "ok": False,
            "error": "saved_messages_not_supported",
            "message": "Saved Messages is a personal self-dialog and does not contain forum topics.",
            "required_action": "Use ListMessages to read Saved Messages, or ListDialogs to find the intended bot or forum.",
        }
    )

    @asynccontextmanager
    async def connection():
        yield conn

    with patch("mcp_telegram.tools.discovery.daemon_connection", side_effect=connection):
        result = await list_topics(ListTopics(exact_dialog_id=12345))

    assert result.is_error is True
    assert "Use ListMessages" in _error_text(result)
    assert "Retry ListTopics" not in _error_text(result)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bootstrap_pending", 0),
        ("directory_coverage", "unknown"),
        ("scheduled_coverage", []),
        ("draft_coverage", None),
    ],
)
@pytest.mark.asyncio
async def test_list_dialogs_rejects_malformed_top_level_catalog(field: str, value: object) -> None:
    response = _canonical_catalog()
    cast(dict[str, object], response["data"])[field] = value

    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is True
    assert result.structured_content is None
    assert "daemon_protocol_error" in _error_text(result)


@pytest.mark.parametrize("missing", ["scope", "directory_coverage", "scheduled_coverage", "draft_coverage"])
@pytest.mark.asyncio
async def test_list_dialogs_rejects_missing_top_level_catalog_field(missing: str) -> None:
    """The daemon ships with this worker, so an absent receipt is a broken contract, never a default."""
    response = _canonical_catalog()
    data = cast(dict[str, object], response["data"])
    del data[missing]

    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is True
    assert result.structured_content is None
    assert "daemon_protocol_error" in _error_text(result)


@pytest.mark.asyncio
async def test_list_dialogs_reports_draft_summary_as_the_daemon_sent_it() -> None:
    from jsonschema import validate

    from mcp_telegram.tools import TOOL_REGISTRY
    from mcp_telegram.tools._base import omit_none_mapping_values

    drafted, read, unobserved = _make_dialog_dict(), _make_dialog_dict(), _make_dialog_dict()
    drafted.update(has_draft=True, draft_count=2, draft_updated_at=1798040259)
    read.update(has_draft=False, draft_count=0)
    response = _canonical_catalog(dialogs=[drafted, read, unobserved])
    data = cast(dict[str, object], response["data"])
    data["draft_coverage"] = {
        "state": "complete",
        "account_id": 42,
        "status": "ready",
        "reason": None,
        "observation_completed_at": 500,
    }
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is False
    payload = cast(dict[str, object], result.structured_content)
    rows = cast(list[dict[str, object]], payload["dialogs"])
    draft_keys = {"has_draft", "draft_count", "draft_updated_at"}
    assert {key: rows[0][key] for key in draft_keys} == {
        "has_draft": True,
        "draft_count": 2,
        "draft_updated_at": "2026-12-23T15:37:39+00:00",
    }
    assert (rows[1]["has_draft"], rows[1]["draft_count"]) == (False, 0)
    assert not draft_keys & rows[2].keys()
    # The shared temporal contract renders *_at values in the response timezone.
    assert payload["draft_coverage"] == {
        "state": "complete",
        "account_id": 42,
        "status": "ready",
        "reason": None,
        "observation_completed_at": "1970-01-01T00:08:20+00:00",
    }
    schema = TOOL_REGISTRY["list_dialogs"].output_schema
    assert schema is not None
    validate(omit_none_mapping_values(payload), schema)


@pytest.mark.asyncio
async def test_list_dialogs_rejects_malformed_row_field() -> None:
    dialog = _make_dialog_dict()
    dialog["unread_mentions_count"] = "oops"

    with _patched_daemon(_canonical_catalog(dialogs=[dialog])):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is True
    assert result.structured_content is None
    assert "daemon_protocol_error" in _error_text(result)


@pytest.mark.asyncio
async def test_list_dialogs_rejects_missing_required_row_field() -> None:
    dialog = _make_dialog_dict()
    del dialog["name"]

    with _patched_daemon(_canonical_catalog(dialogs=[dialog])):
        result = await list_dialogs(ListDialogs())

    assert result.is_error is True
    assert result.structured_content is None
    assert "daemon_protocol_error" in _error_text(result)


@pytest.mark.asyncio
async def test_list_dialogs_renders_mentions_token() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict(unread_mentions_count=3)])
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialogs = cast(list[dict[str, object]], structured["dialogs"])
    assert dialogs[0]["unread_mentions_count"] == 3
    assert dialogs[0]["unread_reactions_count"] == 0


@pytest.mark.asyncio
async def test_list_dialogs_renders_reactions_token() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict(unread_reactions_count=2)])
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialogs = cast(list[dict[str, object]], structured["dialogs"])
    assert dialogs[0]["unread_reactions_count"] == 2
    assert dialogs[0]["unread_mentions_count"] == 0


@pytest.mark.asyncio
async def test_list_dialogs_omits_legacy_draft_preview() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict(draft_text="Hi all")])
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialog = cast(dict[str, object], cast(list[dict[str, object]], structured["dialogs"])[0])
    assert "draft_text" not in dialog
    assert "draft_content" not in dialog


@pytest.mark.asyncio
async def test_list_dialogs_omits_zero_diff_tokens() -> None:
    response = _canonical_catalog(
        dialogs=[
            _make_dialog_dict(
                unread_mentions_count=0,
                unread_reactions_count=0,
                draft_text=None,
            )
        ]
    )
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialogs = cast(list[dict[str, object]], structured["dialogs"])
    assert "draft_text" not in dialogs[0]
    assert "draft_content" not in dialogs[0]
    assert dialogs[0]["unread_mentions_count"] == 0
    assert dialogs[0]["unread_reactions_count"] == 0


@pytest.mark.asyncio
async def test_list_dialogs_keeps_unread_tokens_without_draft_preview() -> None:
    response = _canonical_catalog(
        dialogs=[
            _make_dialog_dict(
                unread_mentions_count=1,
                unread_reactions_count=2,
                draft_text="WIP",
            )
        ]
    )
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialog = cast(dict[str, object], cast(list[dict[str, object]], structured["dialogs"])[0])
    assert dialog["unread_mentions_count"] == 1
    assert dialog["unread_reactions_count"] == 2
    assert "draft_text" not in dialog


@pytest.mark.asyncio
async def test_list_dialogs_renders_snapshot_age_trailing_line_when_stale() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict()])
    cast(dict[str, object], response["data"])["snapshot_age_h"] = 18
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    assert structured["snapshot_age_h"] == 18


@pytest.mark.asyncio
async def test_list_dialogs_omits_snapshot_age_line_when_fresh() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict()])
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    assert structured["snapshot_age_h"] is None


@pytest.mark.asyncio
async def test_list_dialogs_renders_bootstrap_pending_line_when_true() -> None:
    response = _canonical_catalog()
    cast(dict[str, object], response["data"])["bootstrap_pending"] = True
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    assert structured["bootstrap_pending"] is True
    # result_count=0 is set on the ToolResult internally; the MCP wrapper
    # returns .content (a list), so result_count is not accessible here.
    # The implementation passes result_count=0 explicitly — verified by code review.


@pytest.mark.asyncio
async def test_list_dialogs_renders_no_dialogs_when_empty_and_not_bootstrap() -> None:
    """bootstrap_pending=False + empty dialogs returns an empty structured list.

    This is the 'table populated but caller's filter excluded everything' case
    per Plan 01's bootstrap_pending semantics.
    """
    response = _canonical_catalog()
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    assert structured["dialogs"] == []
    assert structured["count"] == 0
    assert structured["bootstrap_pending"] is False


@pytest.mark.asyncio
async def test_list_dialogs_never_returns_draft_text_with_quotes() -> None:
    response = _canonical_catalog(dialogs=[_make_dialog_dict(draft_text='Say "hi" to Bob')])
    with _patched_daemon(response):
        result = await list_dialogs(ListDialogs())
    assert result.content == ()
    structured = cast(dict[str, object], result.structured_content)
    dialog = cast(dict[str, object], cast(list[dict[str, object]], structured["dialogs"])[0])
    assert "draft_text" not in dialog
    assert "draft_content" not in dialog


@pytest.mark.asyncio
async def test_audit_cursor_and_utc_bounds_pass_unchanged_to_daemon() -> None:
    from jsonschema import validate

    from mcp_telegram.tools import TOOL_REGISTRY
    from mcp_telegram.tools._base import omit_none_mapping_values

    response = _canonical_catalog(dialogs=[_make_dialog_dict()])
    data = cast(dict[str, object], response["data"])
    data["navigation"] = {
        "has_more": True,
        "order": "dialog_id_asc",
        "consistency": "live",
        "next_navigation": "opaque.token",
    }
    conn = MagicMock()
    mock_list = AsyncMock(return_value=response)
    conn.list_dialogs = mock_list

    @asynccontextmanager
    async def cm():
        yield conn

    args = ListDialogs(
        dialog_type="user", exclude_self=True, last_message_since_utc="2026-01-01T00:00:00Z", navigation="opaque.token"
    )
    with patch("mcp_telegram.tools.discovery.daemon_connection", side_effect=cm):
        result = await list_dialogs(args)
    mock_list.assert_awaited_once_with(
        exclude_archived=False,
        ignore_pinned=False,
        filter=None,
        message_state="all",
        scope="all",
        folder_id=None,
        limit=None,
        dialog_type="user",
        exclude_self=True,
        unread_only=False,
        last_message_since_utc=1767225600,
        last_message_until_utc=None,
        first_message_since_utc=None,
        first_message_until_utc=None,
        last_message_direction=None,
        navigation="opaque.token",
        order=None,
    )
    payload = cast(dict[str, object], result.structured_content)
    assert cast(dict[str, object], payload["navigation"])["next_navigation"] == "opaque.token"
    schema = TOOL_REGISTRY["list_dialogs"].output_schema
    assert schema is not None
    validate(omit_none_mapping_values(payload), schema)


@pytest.mark.asyncio
async def test_unread_only_and_draft_state_reach_the_daemon_unchanged() -> None:
    response = _canonical_catalog()
    cast(dict[str, object], response["data"])["navigation"] = {
        "has_more": False,
        "order": "dialog_id_asc",
        "consistency": "live",
        "next_navigation": None,
    }
    conn = MagicMock()
    mock_list = AsyncMock(return_value=response)
    conn.list_dialogs = mock_list

    @asynccontextmanager
    async def cm():
        yield conn

    with patch("mcp_telegram.tools.discovery.daemon_connection", side_effect=cm):
        result = await list_dialogs(ListDialogs(unread_only=True, message_state="draft"))

    assert result.is_error is False
    assert mock_list.await_args is not None
    assert mock_list.await_args.kwargs["unread_only"] is True
    assert mock_list.await_args.kwargs["message_state"] == "draft"
    filters = cast(dict[str, object], cast(dict[str, object], result.structured_content)["filters"])
    assert (filters["unread_only"], filters["message_state"]) == (True, "draft")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"view": "folders", "navigation": "start"},
        {"view": "folders", "dialog_type": "user"},
        {"last_message_since_utc": "2026-01-01T00:00:00+01:00"},
        {"last_message_since_utc": "2026-01-02T00:00:00Z", "last_message_until_utc": "2026-01-01T00:00:00Z"},
        {"view": "folders", "first_message_since_utc": "2026-01-01T00:00:00Z"},
        {"view": "folders", "last_message_direction": "incoming"},
        {"first_message_since_utc": "2026-01-02T00:00:00Z", "first_message_until_utc": "2026-01-01T00:00:00Z"},
        {"last_message_direction": "inbound"},
        {"view": "folders", "unread_only": True},
        {"view": "folders", "message_state": "draft"},
        {"dialog_type": "User"},
    ],
)
def test_directory_audit_rejects_invalid_filters(kwargs: dict[str, object]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ListDialogs.model_validate(kwargs)


def test_directory_fractional_bounds_normalize_exactly_before_epoch() -> None:
    from mcp_telegram.tools.discovery import _directory_boundary_seconds

    assert _directory_boundary_seconds("1969-12-31T23:59:59.5Z", "time") == 0
    assert _directory_boundary_seconds("1969-12-31T23:59:59Z", "time") == -1
    with pytest.raises(ValueError):
        ListDialogs(last_message_since_utc="1970-01-01T00:00:00.9Z", last_message_until_utc="1970-01-01T00:00:00.1Z")


@pytest.mark.asyncio
async def test_audit_requires_valid_navigation_receipt() -> None:
    with _patched_daemon(_canonical_catalog()):
        result = await list_dialogs(ListDialogs(navigation="start"))
    assert result.is_error is True
    assert "navigation is missing" in _error_text(result)


def test_message_state_symmetry_across_dialog_and_message_tools() -> None:
    from typing import get_args

    from mcp_telegram.tools.reading import ListMessages, SearchMessages

    dialog_states = set(get_args(ListDialogs.model_fields["message_state"].annotation))
    message_states = set(get_args(ListMessages.model_fields["message_state"].annotation))
    search_states = set(get_args(SearchMessages.model_fields["message_state"].annotation))

    assert dialog_states == {"sent", "scheduled", "draft", "all"}
    assert message_states == {"sent", "scheduled", "draft", "all"}
    assert search_states == {"sent", "scheduled", "all"}
