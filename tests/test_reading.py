"""Tests for tools/reading.py helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal, cast

import pytest
from jsonschema import validate
from pydantic import ValidationError

from mcp_telegram.models import ReadReactionEvent
from mcp_telegram.tools.message_view import DRAFT_MESSAGE_VIEW_SCHEMA
from mcp_telegram.tools.reading import (
    LIST_MESSAGES_OUTPUT_SCHEMA,
    SEARCH_MESSAGES_OUTPUT_SCHEMA,
    ListMessages,
    SearchMessages,
    _format_search_results,
    _list_messages_structured_content,
    _list_messages_structured_messages,
    _list_messages_warnings,
    _ListMessagesStructuredContentContext,
    _search_result_structured_rows,
    _search_structured_content,
    _SearchStructuredContentContext,
)
from mcp_telegram.tools.structured import MEDIA_OUTPUT_SCHEMA


@pytest.mark.parametrize("anchor_message_id", [1, 2_147_483_647])
def test_list_messages_accepts_telegram_signed_32_bit_anchor_boundaries(anchor_message_id: int) -> None:
    args = ListMessages(exact_dialog_id=1, anchor_message_id=anchor_message_id, message_state="sent")

    assert args.anchor_message_id == anchor_message_id


def test_list_messages_default_lifecycle_is_all_and_schema_exposes_it() -> None:
    args = ListMessages(exact_dialog_id=1)
    schema = cast(dict[str, object], ListMessages.model_json_schema())
    properties = cast(dict[str, object], schema["properties"])
    message_state_schema = cast(dict[str, object], properties["message_state"])

    assert args.message_state == "all"
    assert message_state_schema["default"] == "all"
    assert "default" not in LIST_MESSAGES_OUTPUT_SCHEMA["properties"]["filters"]["properties"]["message_state"]


def test_list_messages_contact_has_one_explicit_attachment() -> None:
    message = _list_messages_structured_messages(
        [
            {
                "message_id": 7,
                "sent_at": 1_700_000_000,
                "dialog_id": 1,
                "text": None,
                "media_description": "Ada, +123",
                "media_kind": "contact",
                "content_kind": "media_description",
            }
        ],
        dialog_type="User",
    )[0]

    assert "content" not in message
    assert message["media"] == {"type": "contact", "description": "Ada, +123"}
    validate(instance=message["media"], schema=MEDIA_OUTPUT_SCHEMA)


def test_list_messages_projects_draft_without_sent_identity() -> None:
    row = {
        "message_state": "draft",
        "message_key": "draft_opaque_scope_key",
        "dialog_id": 1,
        "draft_scope": {"dialog_id": 1, "topic_id": None, "subdialog_peer_id": None},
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

    projected = _list_messages_structured_messages([row])[0]
    content = cast(Mapping[str, object], projected["content"])
    composition = cast(Mapping[str, object], projected["composition"])

    assert projected["message_state"] == "draft"
    assert "msg_id" not in projected and "sent_at" not in projected
    assert composition["no_webpage"] is None
    assert composition["invert_media"] is None
    assert content["is_telegram_content"] is True
    validate(instance=projected, schema=DRAFT_MESSAGE_VIEW_SCHEMA)


def test_search_messages_contact_uses_same_attachment_projection() -> None:
    result = _search_result_structured_rows(
        [
            {
                "message_id": 7,
                "sent_at": 1_700_000_000,
                "dialog_id": 1,
                "dialog_name": "Chat",
                "text": "Call me",
                "media_description": "Ada, +123",
                "media_kind": "contact",
            }
        ],
        "Call",
    )[0]

    content = cast(dict[str, object], result["content"])
    assert content["text"] == "Call me"
    assert result["media"] == {"type": "contact", "description": "Ada, +123"}
    media = cast(dict[str, object], result["media"])
    validate(
        instance=media,
        schema=SEARCH_MESSAGES_OUTPUT_SCHEMA["properties"]["results"]["items"]["properties"]["media"],
    )


def test_search_messages_suppresses_only_exact_snippet_duplicate() -> None:
    equal = _search_result_structured_rows(
        [
            {
                "message_id": 7,
                "sent_at": 1_700_000_000,
                "dialog_id": 1,
                "text": "Ada, +123",
                "media_description": "Ada, +123",
                "media_kind": "contact",
            }
        ],
        "contact",
    )[0]
    distinct = _search_result_structured_rows(
        [
            {
                "message_id": 8,
                "sent_at": 1_700_000_001,
                "dialog_id": 1,
                "text": "caption",
                "media_description": "Ada, +123",
                "media_kind": "contact",
            }
        ],
        "caption",
    )[0]

    assert "content" not in equal
    assert equal["media"] == {"type": "contact", "description": "Ada, +123"}
    assert cast(dict[str, object], distinct["content"])["text"] == "caption"
    assert distinct["media"] == {"type": "contact", "description": "Ada, +123"}


@pytest.mark.parametrize("anchor_message_id", [0, -1, 2_147_483_648])
def test_list_messages_rejects_out_of_range_anchor_message_id(anchor_message_id: int) -> None:
    with pytest.raises(ValidationError):
        ListMessages(exact_dialog_id=1, anchor_message_id=anchor_message_id)


@pytest.mark.parametrize("exact_dialog_id", [True, False])
def test_list_messages_rejects_boolean_exact_dialog_id(exact_dialog_id: bool) -> None:
    with pytest.raises(ValidationError):
        ListMessages(exact_dialog_id=exact_dialog_id)


@dataclass(frozen=True)
class _RowOptions:
    message_id: int = 1
    sent_at: int = 1_700_000_000
    text: str = "hello world"
    dialog_name: str | None = None
    is_service: int = 0
    out: int = 0
    dialog_id: int = 0
    effective_sender_id: object = None


def _row(
    sender_id: int | None,
    sender_first_name: str | None,
    *,
    opts: _RowOptions | None = None,
    **kwargs: object,
) -> dict[str, object]:
    if opts is None:
        opts = _RowOptions()
    if kwargs:
        opts = replace(opts, **kwargs)
    r: dict[str, object] = {
        "message_id": opts.message_id,
        "sent_at": opts.sent_at,
        "text": opts.text,
        "sender_id": sender_id,
        "sender_first_name": sender_first_name,
        "is_service": opts.is_service,
        "out": opts.out,
        "dialog_id": opts.dialog_id,
        "effective_sender_id": opts.effective_sender_id,
    }
    if opts.dialog_name is not None:
        r["dialog_name"] = opts.dialog_name
    return r


def test_search_snippet_uses_sender_first_name_when_present():
    out = _format_search_results([_row(sender_id=42, sender_first_name="Alice")], "hello")
    assert " Alice (msg_id:1)" in out


def test_search_snippet_renders_unknown_user_with_id_when_name_missing():
    out = _format_search_results([_row(sender_id=42, sender_first_name=None)], "hello")
    assert " (unknown user 42) (msg_id:1)" in out


def test_search_snippet_renders_system_when_is_service():
    """Phase 39.1-02: 'System' requires is_service=1 (not just sender_id=None)."""
    out = _format_search_results([_row(sender_id=None, sender_first_name=None, is_service=1)], "hello")
    assert " System (msg_id:1)" in out


def test_search_snippet_dm_outgoing_renders_self_label():
    """DM outgoing (out=1, dialog_id>0, is_service=0) renders SELF_SENDER_LABEL."""
    from mcp_telegram.formatter import SELF_SENDER_LABEL

    out = _format_search_results(
        [
            _row(
                sender_id=None,
                sender_first_name=None,
                out=1,
                dialog_id=268071163,
                is_service=0,
                effective_sender_id=99999,
            )
        ],
        "hello",
    )
    assert f" {SELF_SENDER_LABEL} (msg_id:1)" in out


def test_search_snippet_dm_incoming_uses_first_name():
    out = _format_search_results(
        [
            _row(
                sender_id=None,
                sender_first_name="Alice",
                out=0,
                dialog_id=268071163,
                is_service=0,
                effective_sender_id=268071163,
            )
        ],
        "hello",
    )
    assert " Alice (msg_id:1)" in out


def test_search_snippet_dm_incoming_unknown_uses_effective_sender_id():
    out = _format_search_results(
        [
            _row(
                sender_id=None,
                sender_first_name=None,
                out=0,
                dialog_id=268071163,
                is_service=0,
                effective_sender_id=268071163,
            )
        ],
        "hello",
    )
    assert " (unknown user 268071163) (msg_id:1)" in out


def test_search_snippet_group_unknown_renders_unknown_user():
    """Group unknown sender (no id anywhere) → '(unknown user)' no trailing id."""
    out = _format_search_results(
        [
            _row(
                sender_id=None,
                sender_first_name=None,
                out=0,
                dialog_id=-100123,
                is_service=0,
                effective_sender_id=None,
            )
        ],
        "hello",
    )
    assert " (unknown user) (msg_id:1)" in out


def test_search_snippet_no_raw_question_mark_sender_fallback_in_source():
    import pathlib

    src = pathlib.Path("src/mcp_telegram/tools/reading.py").read_text()
    assert 'row.get("sender_first_name") or "?"' not in src


def test_search_messages_structured_payload_includes_dialog_anchor_read_state_warning_and_limits():
    payload = _search_structured_content(
        _SearchStructuredContentContext(
            args=SearchMessages(
                dialog="123",
                query="needle",
                limit=5,
                navigation="search-token",
            ),
            data={
                "messages": [
                    {
                        "dialog_id": 123,
                        "dialog_name": "Alice",
                        "message_id": 9,
                        "sent_at": 1_700_000_000,
                        "text": "needle in Telegram text",
                        "sender_first_name": "Alice",
                    }
                ],
                "dialog_access": "archived",
                "last_synced_at": 1_699_990_000,
                "last_event_at": 1_699_999_000,
                "sync_coverage_pct": 80,
                "read_state_per_dialog": {
                    123: {
                        "inbox_unread_count": 0,
                        "inbox_cursor_state": "populated",
                        "outbox_unread_count": 0,
                        "outbox_cursor_state": "populated",
                    }
                },
            },
            rows=[
                {
                    "dialog_id": 123,
                    "dialog_name": "Alice",
                    "message_id": 9,
                    "sent_at": 1_700_000_000,
                    "text": "needle in Telegram text",
                    "sender_first_name": "Alice",
                }
            ],
            dialog_id=123,
            dialog_label="123",
            global_mode=False,
            offset=20,
            next_navigation="next-search-token",
        )
    )

    payload = cast(dict[str, object], payload)
    coverage = cast(dict[str, object], payload["coverage"])
    warnings = cast(list[dict[str, object]], payload["warnings"])
    read_state_per_dialog = cast(dict[str, dict[str, object]], payload["read_state_per_dialog"])
    navigation = cast(dict[str, object], payload["navigation"])
    limits = cast(dict[str, object], payload["limits"])
    anchor_call = cast(dict[str, object], payload["anchor_call"])
    result = cast(dict[str, object], cast(list[dict[str, object]], payload["results"])[0])

    assert payload["dialog_name"] == "Alice"
    assert payload["source"] == "sync_db"
    assert coverage["kind"] == "local_history"
    assert coverage["state"] == "unknown"
    assert coverage["dialog_access"] == "archived"
    assert warnings[0]["kind"] == "archived_dialog"
    assert read_state_per_dialog["123"]["header_lines"] == ["[read-state: all caught up]"]
    assert navigation == {
        "next_navigation": "next-search-token",
        "has_more": True,
        "source_cursor": "search-token",
        "offset": 20,
    }
    assert limits == {"requested_limit": 5, "applied_limit": 5, "returned_count": 1, "offset": 20}
    assert cast(dict[str, object], anchor_call["arguments_template"])["anchor_message_id"] == "<result.msg_id>"
    assert cast(dict[str, object], anchor_call["arguments_template"])["message_state"] == "sent"
    assert result["dialog_name"] == "Alice"
    assert result["content"] == {
        "text": "needle in Telegram text",
        "is_telegram_content": True,
        "content_kind": "snippet",
    }
    assert result["anchor_call"] == {
        "tool": "list_messages",
        "arguments": {"exact_dialog_id": 123, "anchor_message_id": 9, "message_state": "sent"},
    }
    assert payload["result_count_semantics"] == "count is the number of search hits returned in this response page"


def test_empty_scoped_search_keeps_daemon_canonical_dialog_header() -> None:
    payload = _search_structured_content(
        _SearchStructuredContentContext(
            args=SearchMessages(dialog="123", query="needle"),
            data={
                "messages": [],
                "dialog_name": "Known peer",
                "dialog_name_source": "name",
            },
            rows=[],
            dialog_id=123,
            dialog_label="123",
            global_mode=False,
            offset=0,
            next_navigation=None,
        )
    )

    assert payload["dialog_name"] == "Known peer"
    assert payload["dialog_name_source"] == "name"


def test_list_messages_structured_page_metadata_preserves_navigation_warning_coverage_and_limits():
    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=ListMessages(
                exact_dialog_id=123,
                limit=10,
                navigation="start",
                anchor_message_id=50,
                message_state="sent",
            ),
            data={
                "messages": [],
                "source": "sync_db",
                "next_navigation": "history-token",
                "coverage": "partial",
                "history_sync_state": "fragment_only",
                "observation_horizon_at": None,
                "dialog_access": "archived",
                "last_synced_at": 1_699_990_000,
                "last_event_at": 1_699_999_000,
                "sync_coverage_pct": 80,
                "selection_state": "unknown",
                "topic_attribution": {
                    "version": 0,
                    "state": "unknown",
                    "observed_at": None,
                    "completed_at": None,
                    "unassigned_message_count": 0,
                },
                "dialog_type": "User",
                "read_state": {
                    "inbox_unread_count": 0,
                    "inbox_cursor_state": "populated",
                    "outbox_unread_count": 0,
                    "outbox_cursor_state": "populated",
                },
            },
            rows=[],
            dialog_id=123,
            sender_id=None,
            sender_name=None,
            topic_id=None,
            direction="oldest",
            next_navigation="history-token",
        )
    )

    coverage = cast(dict[str, object], payload["coverage"])
    warnings = cast(list[dict[str, object]], payload["warnings"])
    navigation = cast(dict[str, object], payload["navigation"])
    presentation = cast(dict[str, object], payload["presentation"])
    read_state = cast(dict[str, object], payload["read_state"])
    assert payload["dialog_id"] == 123
    assert coverage["kind"] == "local_history"
    assert coverage["state"] == "partial"
    assert coverage["observation_horizon_at"] is None
    assert coverage["fragment_coverage"] is True
    assert coverage["selection_state"] == "unknown"
    assert coverage["topic_attribution"] == {
        "version": 0,
        "state": "unknown",
        "observed_at": None,
        "completed_at": None,
        "unassigned_message_count": 0,
    }
    validate(instance=payload, schema=LIST_MESSAGES_OUTPUT_SCHEMA)
    assert warnings[0]["kind"] == "archived_dialog"
    assert "No current access" in cast(str, warnings[0]["message"])
    assert navigation["next_navigation"] == "history-token"
    assert navigation["anchor_message_id"] == 50
    assert navigation["direction"] == "around"
    assert presentation["messages_order"] == "chronological"
    assert presentation["is_chronological"] is True
    assert payload["limits"] == {
        "requested_limit": 10,
        "applied_limit": 10,
        "returned_count": 0,
        "requested_context_size": 10,
        "applied_context_size": 10,
    }
    assert payload["count"] == 0
    assert payload["result_count_semantics"] == "count is the number of message rows returned in this response page"
    assert cast(dict[str, object], read_state)["header_lines"] == ["[read-state: all caught up]"]


def test_list_messages_warns_honestly_when_exact_topic_selection_is_unknown() -> None:
    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=ListMessages(exact_dialog_id=591994976, exact_topic_id=306001, limit=10),
            data={
                "messages": [],
                "source": "sync_db",
                "dialog_access": "live",
                "selection_state": "unknown",
            },
            rows=[],
            dialog_id=591994976,
            sender_id=None,
            sender_name=None,
            topic_id=306001,
            direction="newest",
            next_navigation=None,
        )
    )
    warnings = cast(list[dict[str, object]], payload["warnings"])
    assert warnings[0]["kind"] == "topic_history_unverified"
    assert warnings[0]["severity"] == "warning"
    assert "mark_dialog_for_sync" in cast(str, warnings[0]["action"])
    assert "get_sync_status" in cast(str, warnings[0]["action"])
    assert payload["limits"] == {
        "requested_limit": 10,
        "applied_limit": 10,
        "returned_count": 0,
        "requested_context_size": 10,
        "applied_context_size": None,
    }


def test_list_messages_preserves_empty_topic_warning_for_explicit_sent_reads() -> None:
    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=ListMessages(exact_dialog_id=591994976, exact_topic_id=306001, message_state="sent"),
            data={"messages": [], "source": "sync_db", "dialog_access": "live", "selection_state": "unknown"},
            rows=[],
            dialog_id=591994976,
            sender_id=None,
            sender_name=None,
            topic_id=306001,
            direction="newest",
            next_navigation=None,
        )
    )

    assert cast(list[dict[str, object]], payload["warnings"])[0]["kind"] == "topic_history_unverified"


@pytest.mark.parametrize(
    ("state", "version", "message_state", "topic_id", "expected"),
    [
        ("unknown", 0, "sent", 5, True),
        ("partial", 2, "all", 5, True),
        ("complete", 1, "sent", 5, True),
        ("complete", 2, "sent", 5, False),
        ("unknown", 0, "sent", None, False),
        ("unknown", 0, "scheduled", 5, False),
        ("unknown", 0, "draft", 5, False),
    ],
)
def test_topic_traversal_warning_for_local_pages(
    state: str,
    version: int,
    message_state: Literal["sent", "scheduled", "draft", "all"],
    topic_id: int | None,
    expected: bool,
) -> None:
    args = ListMessages(exact_dialog_id=123, message_state=message_state, navigation="next")
    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=args,
            data={"topic_attribution": {"version": version, "state": state}},
            rows=[{"dialog_id": 123, "message_id": 1, "sent_at": 1, "text": "local"}],
            dialog_id=123,
            sender_id=None,
            sender_name=None,
            topic_id=topic_id,
            direction="newest",
            next_navigation=None,
        )
    )
    warnings = cast(list[dict[str, object]], payload["warnings"])
    assert any(w["kind"] == "topic_history_unverified" for w in warnings) is expected
    if expected:
        message = cast(str, warnings[0]["message"])
        assert (
            "partial" if state == "partial" else "older extractor" if state == "complete" else "no current traversal"
        ) in message


def test_list_messages_warns_when_default_all_has_no_local_published_history() -> None:
    warnings = _list_messages_warnings({"coverage": "local_only"})

    assert [warning["kind"] for warning in warnings] == ["local_history_incomplete"]
    assert warnings[0].get("action") == (
        "Use request_message_history to acquire a bounded fragment; reads return retained local facts."
    )


def test_list_messages_does_not_diagnose_dialog_id_when_another_filter_makes_topic_empty() -> None:
    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=ListMessages(exact_dialog_id=12, exact_topic_id=34, sender="Alice"),
            data={"messages": [], "source": "sync_db", "dialog_access": "live"},
            rows=[],
            dialog_id=12,
            sender_id=None,
            sender_name="Alice",
            topic_id=34,
            direction="newest",
            next_navigation=None,
        )
    )

    assert all(w["kind"] != "dialog_identifier_mismatch" for w in cast(list[dict[str, object]], payload["warnings"]))


def test_list_messages_always_presents_selected_page_chronologically_with_reply_refs():
    rows = [
        {
            "message_id": 3,
            "sent_at": 1_700_000_120,
            "dialog_id": 123,
            "text": "newest reply",
            "sender_first_name": "Bob",
            "sender_id": 22,
            "reply_to_msg_id": 2,
        },
        {
            "message_id": 2,
            "sent_at": 1_700_000_060,
            "dialog_id": 123,
            "text": "middle parent",
            "sender_first_name": "Alice",
            "sender_id": 11,
        },
        {
            "message_id": 1,
            "sent_at": 1_700_000_000,
            "dialog_id": 123,
            "text": "oldest in latest page",
            "sender_first_name": "Alice",
            "sender_id": 11,
        },
    ]

    payload = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=ListMessages(exact_dialog_id=123, navigation="latest"),
            data={"messages": rows, "source": "sync_db", "next_navigation": "history-token"},
            rows=rows,
            dialog_id=123,
            sender_id=None,
            sender_name=None,
            topic_id=None,
            direction="newest",
            next_navigation="history-token",
        )
    )

    messages = cast(list[dict[str, object]], payload["messages"])
    presentation = cast(dict[str, object], payload["presentation"])
    assert [message["msg_id"] for message in messages] == [1, 2, 3]
    assert presentation["messages_order"] == "chronological"
    assert presentation["is_chronological"] is True
    reply = messages[2]
    assert reply["reply_context_ref"] == {"msg_id": 2, "in_page": True, "context_included": False}
    assert "reply_context" not in reply
    assert "reply_to_msg_id" not in reply


def test_list_messages_structured_messages_include_content_metadata_and_all_read_markers():
    rows = [
        {
            "message_id": 1,
            "sent_at": 1_700_000_000,
            "dialog_id": 123,
            "text": "incoming seen",
            "sender_first_name": "Alice",
            "sender_id": 11,
            "effective_sender_id": 11,
            "out": 0,
            "content_kind": "message_text",
        },
        {
            "message_id": 2,
            "sent_at": 1_700_000_060,
            "dialog_id": 123,
            "text": "incoming unread",
            "sender_first_name": "Alice",
            "sender_id": 11,
            "effective_sender_id": 11,
            "out": 0,
            "content_kind": "message_text",
        },
        {
            "message_id": 10,
            "sent_at": 1_700_000_120,
            "dialog_id": 123,
            "text": "outgoing seen",
            "sender_first_name": None,
            "sender_id": None,
            "effective_sender_id": 999,
            "out": 1,
            "content_kind": "message_text",
        },
        {
            "message_id": 11,
            "sent_at": 1_700_000_180,
            "dialog_id": 123,
            "text": "outgoing unread",
            "sender_first_name": None,
            "sender_id": None,
            "effective_sender_id": 999,
            "out": 1,
            "content_kind": "message_text",
        },
    ]
    read_state = {
        "inbox_unread_count": 1,
        "inbox_cursor_state": "populated",
        "inbox_max_id_anchor": 1,
        "outbox_unread_count": 1,
        "outbox_cursor_state": "populated",
        "outbox_max_id_anchor": 10,
    }

    messages = _list_messages_structured_messages(rows, read_state=read_state, dialog_type="User")

    marker_by_id = {
        cast(int, message["msg_id"]): cast(list[dict[str, object]], message["read_markers"])[0] for message in messages
    }
    assert marker_by_id[1]["kind"] == "i_read_up_to_here"
    assert marker_by_id[2]["kind"] == "unread_by_me"
    assert marker_by_id[10]["kind"] == "peer_read_up_to_here"
    assert marker_by_id[11]["kind"] == "unread_by_peer"
    assert marker_by_id[11]["label"] == "[unread by peer]"
    assert messages[0]["content"] == {
        "text": "incoming seen",
        "is_telegram_content": True,
        "content_kind": "message_text",
    }
    assert "text" not in messages[0]
    assert messages[2]["sender"] == {"display_name": "999", "telegram_id": 999}
    assert messages[2]["out"] is True
    assert "effective_sender_id" not in messages[2]


def test_list_messages_structured_messages_cover_media_reply_forward_reaction_topic_and_edit_fields():
    rows = [
        {
            "message_id": 1,
            "sent_at": 1_700_000_000,
            "dialog_id": -100,
            "text": "original",
            "sender_first_name": "Alice",
            "sender_id": 11,
        },
        {
            "message_id": 2,
            "sent_at": 1_700_000_060,
            "dialog_id": -100,
            "text": "reply with all metadata",
            "sender_first_name": "Bob",
            "sender_id": 22,
            "media_description": "[фото]",
            "media_kind": "other",
            "reply_to_msg_id": 1,
            "forum_topic_id": 7,
            "topic_title": "General",
            "fwd_from_name": "Forward Source",
            "post_author": "Channel Author",
            "edit_date": 1_700_000_120,
            "reactions_display": "[👍×2]",
        },
    ]

    messages = _list_messages_structured_messages(rows, dialog_type="Forum")
    second = messages[1]

    assert second["topic"] == {"title": "General"}
    assert second["media"] == {"type": "other", "description": "[фото]"}
    assert second["reply_context_ref"] == {"msg_id": 1, "in_page": True, "context_included": False}
    assert "reply_context" not in second
    assert cast(dict[str, object], second["forward"])["from_name"] == "Forward Source"
    assert second["post_author"] == "Channel Author"
    assert second["edit_date"] == 1_700_000_120
    assert cast(dict[str, object], second["reactions"])["display"] == "[👍×2]"
    assert cast(dict[str, object], second["reactions"])["content"] == {
        "text": "[👍×2]",
        "is_telegram_content": True,
        "content_kind": "reaction",
    }
    assert "read_markers" not in second


def test_list_and_search_message_topics_share_title_id_fallback_contract() -> None:
    titled_row = {
        "message_id": 1,
        "sent_at": 1_700_000_000,
        "dialog_id": -100,
        "text": "topic message",
        "forum_topic_id": 7,
        "topic_title": "  Reports  ",
    }
    listed = _list_messages_structured_messages([titled_row], dialog_type="Forum")[0]
    searched = _search_result_structured_rows([titled_row], "topic")[0]
    assert listed["topic"] == searched["topic"] == {"title": "Reports"}

    fallback_row = {**titled_row, "message_id": 2, "forum_topic_id": 8, "topic_title": ""}
    listed_fallback = _list_messages_structured_messages([fallback_row], dialog_type="Forum")[0]
    searched_fallback = _search_result_structured_rows([fallback_row], "topic")[0]
    assert listed_fallback["topic"] == searched_fallback["topic"] == {"topic_id": 8}

    absent_row = {**titled_row, "message_id": 3, "forum_topic_id": None, "topic_title": None}
    assert "topic" not in _list_messages_structured_messages([absent_row], dialog_type="Forum")[0]
    assert "topic" not in _search_result_structured_rows([absent_row], "topic")[0]


def test_structured_read_surfaces_preserve_nullable_reaction_events_and_read_at():
    row = {
        "message_id": 10,
        "sent_at": 1_700_000_000,
        "dialog_id": 123,
        "text": "outgoing",
        "sender_id": 99,
        "out": 1,
        # Daemon responses are dataclass-asdict payloads at this boundary.
        "reaction_events": (
            {"reactor_id": 77, "emoji": "👍", "reacted_at": 1_700_000_100},
            {"reactor_id": None, "emoji": "🔥", "reacted_at": None},
        ),
        "reaction_events_status": "partial",
        "read_at": 1_700_000_200,
    }

    listed = _list_messages_structured_messages([row], dialog_type="User")
    assert listed[0]["reaction_events"] == [
        {"reactor_id": 77, "emoji": "👍", "reacted_at": 1_700_000_100},
        {"emoji": "🔥"},
    ]
    listed_events = cast(list[dict[str, object]], listed[0]["reaction_events"])
    assert "checked_at" not in listed_events[0]
    assert "fetched_at" not in listed_events[0]
    assert listed[0]["reaction_events_status"] == "partial"
    assert listed[0]["read_at"] == 1_700_000_200

    searched = _search_result_structured_rows([row], "outgoing")
    assert searched[0]["reaction_events"] == [
        {"reactor_id": 77, "emoji": "👍", "reacted_at": 1_700_000_100},
        {"reactor_id": None, "emoji": "🔥", "reacted_at": None},
    ]
    assert searched[0]["reaction_events_status"] == "partial"
    assert searched[0]["read_at"] == 1_700_000_200

    from mcp_telegram.tools.unread import _structured_messages

    inbox = _structured_messages([row], read_state=None, dialog_type="User")
    assert "reaction_events" not in inbox[0]
    assert "reaction_events_status" not in inbox[0]
    assert inbox[0]["read_at"] == 1_700_000_200

    object_event_row = {
        **row,
        "message_id": 11,
        "sent_at": None,
        "reaction_events": (ReadReactionEvent(reactor_id=88, emoji="🎯", reacted_at=1_700_000_300),),
    }
    object_event_result = _search_result_structured_rows([object_event_row], "outgoing")[0]
    assert object_event_result["date"] is None
    assert object_event_result["reaction_events"] == [{"reactor_id": 88, "emoji": "🎯", "reacted_at": 1_700_000_300}]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "Provide either dialog or exact_dialog_id"),
        ({"dialog": "alice", "exact_dialog_id": 17}, "dialog and exact_dialog_id are mutually exclusive"),
        (
            {"exact_dialog_id": 17, "topic": "general", "exact_topic_id": 3},
            "topic and exact_topic_id are mutually exclusive",
        ),
        (
            {"exact_dialog_id": 17, "message_state": "scheduled", "anchor_message_id": 10},
            'anchor_message_id requires message_state="sent"',
        ),
        (
            {"exact_dialog_id": 17, "topic": "general"},
            'natural topic resolution requires message_state="sent"',
        ),
        (
            {"exact_dialog_id": 17, "topic": "general", "message_state": "scheduled"},
            'natural topic resolution requires message_state="sent"',
        ),
        (
            {"exact_dialog_id": 17, "unread": True, "message_state": "scheduled"},
            'unread requires message_state="sent" or "all"',
        ),
        (
            {"exact_dialog_id": 17, "unread": True, "message_state": "draft"},
            'unread requires message_state="sent" or "all"',
        ),
        (
            {
                "exact_dialog_id": 17,
                "since_utc": "2026-01-02T00:00:00Z",
                "until_utc": "2026-01-01T00:00:00Z",
            },
            "since_utc must be earlier than until_utc",
        ),
    ],
)
def test_list_messages_rejects_invalid_selector_and_temporal_combinations(
    kwargs: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ListMessages.model_validate(kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"exact_dialog_id": 17},
        {"dialog": "alice"},
        {"exact_dialog_id": 17, "topic": "general", "message_state": "sent"},
        {"exact_dialog_id": 17, "exact_topic_id": 3},
        {"exact_dialog_id": 17, "since_utc": "2026-01-01T00:00:00Z"},
        {"exact_dialog_id": 17, "until_utc": "2026-01-02T00:00:00Z"},
    ],
)
def test_list_messages_accepts_non_conflicting_selector_and_boundary_combinations(
    kwargs: dict[str, object],
) -> None:
    assert ListMessages.model_validate(kwargs)


@pytest.mark.parametrize(
    "filters", ({"sender": "Alice"}, {"topic": "General"}, {"exact_topic_id": 5}, {"unread": True})
)
def test_list_messages_rejects_context_filters_at_tool_boundary(filters: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="anchor_message_id cannot be combined"):
        ListMessages.model_validate({"exact_dialog_id": 42, "message_state": "sent", "anchor_message_id": 7, **filters})


def test_search_messages_documents_sent_anchor_calls() -> None:
    assert 'message_state="sent"' in (SearchMessages.__doc__ or "")
