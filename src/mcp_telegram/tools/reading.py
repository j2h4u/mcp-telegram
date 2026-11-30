import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime
from typing import Literal, cast

from pydantic import Field, StrictInt, field_validator, model_validator

from ..dialog_selector import (
    EXACT_DIALOG_ID_DESCRIPTION,
    NATURAL_DIALOG_SELECTOR_DESCRIPTION,
    SQLITE_INT64_MAX,
    DialogSelectorError,
    optional_dialog_selector,
    required_dialog_selector,
)
from ..drafts.contracts import DraftCoverageFreshness, DraftCoveragePresence
from ..errors import dialog_not_found_text
from ..formatter import (
    _render_read_state_header,
    format_messages,
    frame_telegram_snippet,
    resolve_sender_label,
)
from ..message_contracts import TOPIC_ATTRIBUTION_EXTRACTOR_VERSION
from ..models import DialogType, ReadMessage
from ..search_contracts import SEARCHABLE_QUERY_TOKEN_PATTERN
from ..temporal import parse_utc_boundary
from ._base import (
    DaemonNotRunningError,
    ToolAnnotations,
    ToolArgs,
    ToolResult,
    _daemon_not_running_text,
    _text_response,
    daemon_connection,
    error_result,
    mcp_tool,
    safe_error_code,
    structured_result,
)
from .dialog_resolution import project_dialog_resolution_error
from .message_view import (
    DRAFT_MESSAGE_VIEW_SCHEMA,
    MESSAGE_VIEW_SCHEMA,
    ReadMarker,
    project_draft_message_view,
    project_message_view,
    project_read_markers,
)
from .search_hit import SEARCH_HIT_SCHEMA, extract_search_snippet, project_search_hit
from .structured import (
    StructuredWarning,
    structured_warning,
    telegram_content,
)

# Archive coverage values are expressed as percentages.
_ARCHIVE_COVERAGE_COMPLETE_PERCENT = 100
_DEFAULT_DIRECTORY_COVERAGE = {
    "status": "never",
    "publication_generation": 0,
    "observation_started_at": 0,
    "age_seconds": 0,
    "refresh_status": "never",
    "reason": None,
    "lookup_complete": False,
    "lookup_fresh": False,
}
_SEARCHABLE_QUERY_TOKEN_RE = re.compile(SEARCHABLE_QUERY_TOKEN_PATTERN)

# ---------------------------------------------------------------------------
# Shared archived-dialog warning formatter
# ---------------------------------------------------------------------------


def _format_archived_warning(data: dict) -> str:
    """Build the ⚠ archived-dialog warning string from a daemon response dict.

    Returns an empty string when dialog_access != "archived".
    Uses the recorded history boundary rather than an unrelated event time.
    """
    if data.get("dialog_access") != "archived":
        return ""
    sync_ts = data.get("observation_horizon_at")
    date_str = datetime.fromtimestamp(sync_ts, tz=UTC).strftime("%Y-%m-%d") if sync_ts else "unknown date"
    warning = f"\u26a0 No current access to this dialog. Messages are from the local archive (last sync: {date_str}).\n"
    sync_coverage_pct = data.get("sync_coverage_pct")
    archived_message_count = data.get("archived_message_count")
    if sync_coverage_pct is not None and sync_coverage_pct < _ARCHIVE_COVERAGE_COMPLETE_PERCENT:
        warning += f"Approximate local-to-Telegram count: {sync_coverage_pct}%.\n"
    elif sync_coverage_pct is None:
        if archived_message_count is not None:
            warning += f"Archive coverage: unknown ({archived_message_count} messages archived locally).\n"
        else:
            warning += "Archive coverage: unknown.\n"
    return warning


# ---------------------------------------------------------------------------
# Text renderers for future non-MCP surfaces
# ---------------------------------------------------------------------------


def _format_daemon_messages(
    rows: list[dict],
    *,
    global_mode: bool = False,
    read_state: dict | None = None,
    dialog_type: str | None = None,
) -> str:
    """Format daemon row dicts into human-readable message text."""
    if not rows:
        return ""

    messages = [ReadMessage(**r) for r in rows]
    reply_map: dict[int, ReadMessage] = {m.id: m for m in messages}

    has_topics = any(m.topic_title for m in messages)
    topic_name_getter = (lambda msg: msg.topic_title) if has_topics else None
    line_prefix_getter = (lambda msg: f"[{msg.dialog_name or '?'}]") if global_mode else None

    return format_messages(
        messages,
        reply_map=reply_map,
        topic_name_getter=topic_name_getter,
        line_prefix_getter=line_prefix_getter,
        read_state=read_state,
        dialog_type=dialog_type,
    )


@dataclass(frozen=True, slots=True)
class _ListMessagesStructuredContentContext:
    args: ListMessages
    data: dict
    rows: list[dict]
    dialog_id: int | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    direction: str
    next_navigation: str | None


@dataclass(frozen=True, slots=True)
class _SearchStructuredContentContext:
    args: SearchMessages
    data: dict
    rows: list[dict]
    dialog_id: int | None
    dialog_label: str | None
    global_mode: bool
    offset: int
    next_navigation: str | None


@dataclass(frozen=True, slots=True)
class _ListMessagesRequestContext:
    args: ListMessages
    dialog_id: int | None
    dialog_label: str
    has_filter: bool
    has_cursor: bool
    direction: str
    daemon_navigation: str | None
    sender_id: int | None
    sender_name: str | None
    unread_flag: bool | None


@dataclass(frozen=True, slots=True)
class _ListMessagesErrorContext:
    error: str
    error_detail: str
    dialog_label: str
    has_filter: bool
    has_cursor: bool
    structured_content: dict[str, object] | None = None
    rendered_text: str | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedTopic:
    dialog_id: int
    topic_id: int


@dataclass(frozen=True, slots=True)
class _SearchMessagesRequestContext:
    args: SearchMessages
    dialog_id: int | None
    dialog_label: str | None
    global_mode: bool
    offset: int


# ---------------------------------------------------------------------------
# Tool: ListMessages structured output
# ---------------------------------------------------------------------------

LIST_MESSAGES_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "dialog_id": {"type": ["integer", "null"]},
        "scope": {"type": "string", "enum": ["all", "own_only"]},
        "dialog": {
            "type": "object",
            "properties": {
                "id": {"type": ["integer", "null"]},
                "name": {"type": ["string", "null"]},
                "display_name_source": {"type": ["string", "null"], "enum": ["name", "username", "numeric", None]},
                "type": {"type": ["string", "null"]},
                "access": {"type": ["string", "null"]},
                "is_self": {"type": "boolean"},
            },
            "required": ["id", "name", "display_name_source", "type", "access", "is_self"],
            "additionalProperties": False,
        },
        "source": {"type": "string"},
        "coverage": {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "state": {"type": "string"},
                "fragment_coverage": {"type": "boolean"},
                "dialog_access": {"type": ["string", "null"]},
                "access_lost_at": {"type": ["integer", "null"]},
                "last_synced_at": {"type": ["integer", "null"]},
                "last_event_at": {"type": ["integer", "null"]},
                "last_delta_checked_at": {"type": ["integer", "null"]},
                "sync_coverage_pct": {"type": ["integer", "null"]},
                "archived_message_count": {"type": ["integer", "null"]},
                "selection_state": {"type": "string", "enum": ["present", "known_empty", "unknown"]},
                "interval_coverage": {
                    "type": "string",
                    "enum": ["covered_as_of_horizon", "beyond_horizon", "unknown"],
                    "description": "Sent-history interval coverage as of its observation horizon; independent of page, attribution, drafts and scheduled messages.",
                },
                "observation_horizon_at": {"type": ["integer", "null"]},
                "history_sync_state": {"type": "string"},
                "topic_attribution": {
                    "type": "object",
                    "description": "Receipt for the extraction traversal of the whole dialog, not proof that a selected topic is complete.",
                    "properties": {
                        "version": {"type": "integer"},
                        "state": {"type": "string", "enum": ["unknown", "partial", "complete"]},
                        "observed_at": {"type": ["integer", "null"]},
                        "completed_at": {"type": ["integer", "null"]},
                        "unassigned_message_count": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Current non-deleted local messages without a topic id, including General and unclassified messages; this is not a missing-message count.",
                        },
                    },
                    "required": ["version", "state", "observed_at", "completed_at", "unassigned_message_count"],
                    "additionalProperties": False,
                },
            },
            "required": [
                "kind",
                "state",
                "fragment_coverage",
                "dialog_access",
                "access_lost_at",
                "last_synced_at",
                "last_event_at",
                "last_delta_checked_at",
                "sync_coverage_pct",
                "archived_message_count",
            ],
            "additionalProperties": False,
        },
        "directory_coverage": {"type": "object"},
        "warnings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "severity": {"type": "string"},
                    "message": {"type": "string"},
                    "action": {"type": "string"},
                },
                "required": ["kind", "severity", "message"],
                "additionalProperties": False,
            },
        },
        "filters": {
            "type": "object",
            "properties": {
                "dialog": {"type": ["string", "null"]},
                "exact_dialog_id": {"type": ["integer", "null"]},
                "sender": {"type": ["string", "null"]},
                "sender_id": {"type": ["integer", "null"]},
                "sender_name": {"type": ["string", "null"]},
                "topic": {"type": ["string", "null"]},
                "exact_topic_id": {"type": ["integer", "null"]},
                "applied_topic_id": {"type": ["integer", "null"]},
                "unread": {"type": "boolean"},
                "anchor_message_id": {"type": ["integer", "null"]},
                "message_state": {
                    "type": "string",
                    "enum": ["sent", "scheduled", "draft", "all"],
                    "description": "Lifecycle selection used by the request: all local states by default, or published history, pending author-only state, or current draft composition.",
                },
                "read_scope": {"type": "string", "enum": ["dialog", "all_dialogs"]},
                "since_utc": {"type": ["string", "null"]},
                "until_utc": {"type": ["string", "null"]},
            },
            "required": [
                "dialog",
                "exact_dialog_id",
                "sender",
                "sender_id",
                "sender_name",
                "topic",
                "exact_topic_id",
                "applied_topic_id",
                "unread",
                "anchor_message_id",
                "message_state",
                "read_scope",
                "since_utc",
                "until_utc",
            ],
            "additionalProperties": False,
        },
        "limits": {
            "type": "object",
            "properties": {
                "requested_limit": {"type": "integer"},
                "applied_limit": {"type": "integer"},
                "returned_count": {"type": "integer"},
                "requested_context_size": {"type": "integer"},
                "applied_context_size": {"type": ["integer", "null"]},
            },
            "required": [
                "requested_limit",
                "applied_limit",
                "returned_count",
                "requested_context_size",
                "applied_context_size",
            ],
            "additionalProperties": False,
        },
        "navigation": {
            "type": "object",
            "properties": {
                "next_navigation": {"type": ["string", "null"]},
                "has_more": {
                    "type": "boolean",
                    "description": "Whether more matching local rows are available; false does not establish Telegram history completeness.",
                },
                "source_cursor": {"type": ["string", "null"]},
                "direction": {"type": "string"},
                "anchor_message_id": {"type": ["integer", "null"]},
            },
            "required": [
                "next_navigation",
                "has_more",
                "source_cursor",
                "direction",
                "anchor_message_id",
            ],
            "additionalProperties": False,
        },
        "truncation": {
            "type": "object",
            "properties": {
                "is_truncated": {"type": "boolean"},
                "shown_count": {"type": "integer", "minimum": 0},
                "hidden_count": {"type": "integer", "minimum": 0},
                "reason": {"type": ["string", "null"]},
            },
            "required": ["is_truncated", "shown_count", "hidden_count", "reason"],
            "additionalProperties": False,
        },
        "presentation": {
            "type": "object",
            "properties": {
                "messages_order": {"type": "string"},
                "is_chronological": {"type": "boolean"},
                "reply_context_policy": {"type": "string"},
            },
            "required": [
                "messages_order",
                "is_chronological",
                "reply_context_policy",
            ],
            "additionalProperties": False,
        },
        "read_state": {
            "type": ["object", "null"],
            "properties": {
                "dialog_type": {"type": ["string", "null"]},
                "state": {"type": ["object", "null"]},
                "header_lines": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["dialog_type", "state", "header_lines"],
            "additionalProperties": False,
        },
        "draft_coverage": {
            "type": ["object", "null"],
            "properties": {
                "presence": {"type": "string", "enum": [item.value for item in DraftCoveragePresence]},
                "freshness": {"type": "string", "enum": [item.value for item in DraftCoverageFreshness]},
                "observed_at": {"type": ["integer", "null"]},
                "observation_source": {"type": ["string", "null"]},
                "absence_basis": {"type": ["string", "null"]},
                "continuity_reason": {"type": ["string", "null"]},
                "composition_complete": {"type": ["boolean", "null"]},
            },
            "required": [
                "presence",
                "freshness",
                "observed_at",
                "observation_source",
                "absence_basis",
                "continuity_reason",
                "composition_complete",
            ],
            "additionalProperties": False,
        },
        "scheduled_coverage": {"type": ["object", "null"]},
        "dialog_scheduled_coverage": {"type": ["object", "null"]},
        "messages": {
            "type": "array",
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {
                            **cast(dict[str, object], MESSAGE_VIEW_SCHEMA["properties"]),
                            "message_state": {"type": "string", "enum": ["sent", "scheduled", "unknown_missing"]},
                            "visibility": {
                                "type": "string",
                                "description": "author_only before publication, chat_visible after publication.",
                            },
                            "unpublished": {"type": "boolean"},
                            "published": {
                                "type": "boolean",
                                "description": "Whether this message is visible in chat history.",
                            },
                            "unseen": {"type": "boolean"},
                            "scheduled_at": {"type": ["integer", "null"]},
                            "published_at": {"type": ["integer", "null"]},
                            "repeat_period": {"type": ["integer", "null"]},
                            "expected_version": {"type": ["string", "null"]},
                            "scheduled_coverage": {"type": ["object", "null"]},
                            "dialog_name": {"type": ["string", "null"]},
                            "dialog_name_source": {"type": ["string", "null"]},
                            "dialog_type": {"type": ["string", "null"]},
                            "inclusion_basis": {"type": ["array", "null"], "items": {"type": "string"}},
                        },
                        "required": [
                            "dialog_id",
                            "msg_id",
                            "sent_at",
                            "out",
                            "message_state",
                            "visibility",
                            "unpublished",
                            "published",
                            "unseen",
                            "scheduled_at",
                            "published_at",
                            "repeat_period",
                            "expected_version",
                            "scheduled_coverage",
                            "dialog_name",
                            "dialog_name_source",
                            "dialog_type",
                            "inclusion_basis",
                            "reaction_events",
                            "reaction_events_status",
                        ],
                        "additionalProperties": False,
                    },
                    DRAFT_MESSAGE_VIEW_SCHEMA,
                ]
            },
        },
        "count": {"type": "integer"},
        "result_count_semantics": {"type": "string"},
    },
    "required": [
        "dialog_id",
        "dialog",
        "source",
        "coverage",
        "directory_coverage",
        "warnings",
        "filters",
        "limits",
        "navigation",
        "truncation",
        "presentation",
        "read_state",
        "scope",
        "draft_coverage",
        "scheduled_coverage",
        "dialog_scheduled_coverage",
        "messages",
        "count",
        "result_count_semantics",
    ],
    "additionalProperties": False,
}


def _list_messages_resolved_dialog_id(data: dict, rows: list[dict], fallback_dialog_id: int | None) -> int | None:
    if fallback_dialog_id is not None:
        return fallback_dialog_id
    data_dialog_id = data.get("dialog_id")
    if isinstance(data_dialog_id, int):
        return data_dialog_id
    if rows:
        row_dialog_id = rows[0].get("dialog_id")
        if isinstance(row_dialog_id, int):
            return row_dialog_id
    return None


def _list_messages_dialog_name(data: dict, rows: list[dict], fallback_dialog: str | None) -> str | None:
    data_dialog_name = data.get("dialog_name")
    if isinstance(data_dialog_name, str):
        return data_dialog_name
    if rows:
        row_dialog_name = rows[0].get("dialog_name")
        if isinstance(row_dialog_name, str):
            return row_dialog_name
    return fallback_dialog


def _list_messages_coverage(data: dict) -> dict[str, object]:
    raw_coverage = data.get("coverage")
    dialog_access = data.get("dialog_access")
    coverage: dict[str, object] = {
        "kind": "local_history",
        "state": raw_coverage if raw_coverage in {"complete_as_of", "partial", "unknown"} else "unknown",
        "fragment_coverage": data.get("history_sync_state") == "fragment_only",
        "dialog_access": dialog_access,
        "access_lost_at": data.get("access_lost_at"),
        "last_synced_at": data.get("last_synced_at"),
        "last_event_at": data.get("last_event_at"),
        "last_delta_checked_at": data.get("last_delta_checked_at"),
        "sync_coverage_pct": data.get("sync_coverage_pct"),
        "archived_message_count": data.get("archived_message_count"),
        "observation_horizon_at": data.get("observation_horizon_at"),
    }
    history_sync_state = data.get("history_sync_state")
    if isinstance(history_sync_state, str):
        coverage["history_sync_state"] = history_sync_state
    selection_state = data.get("selection_state")
    if selection_state in {"present", "known_empty", "unknown"}:
        coverage["selection_state"] = selection_state
    interval_coverage = data.get("interval_coverage")
    if interval_coverage in {"covered_as_of_horizon", "beyond_horizon", "unknown"}:
        coverage["interval_coverage"] = interval_coverage
    topic_attribution = data.get("topic_attribution")
    if isinstance(topic_attribution, dict):
        coverage["topic_attribution"] = topic_attribution
    return coverage


def _list_messages_warnings(data: dict) -> list[StructuredWarning]:
    warnings: list[StructuredWarning] = []
    archived_warning = _format_archived_warning(data).strip()
    if archived_warning:
        warnings.append(
            structured_warning(
                "archived_dialog",
                archived_warning,
                severity="warning",
                action="Treat results as local archive content; sync cannot fetch current messages until access is restored.",
            )
        )
    if data.get("coverage") in {"local_only", "partial", "unknown"}:
        warnings.append(
            structured_warning(
                "local_history_incomplete",
                "This local read cannot establish complete published history; results contain only records available in this projection.",
                severity="warning",
                action=("Use mark_dialog_for_sync to request history acquisition; reads return retained local facts."),
            )
        )
    return warnings


def _empty_exact_topic_warning(
    args: ListMessages, rows: list[dict], selection_state: object
) -> StructuredWarning | None:
    if args.exact_topic_id is None or rows:
        return None
    has_other_filter = any(
        (
            args.sender is not None,
            args.unread,
            args.anchor_message_id is not None,
            args.message_state not in {"all", "sent"},
            args.since_utc is not None,
            args.until_utc is not None,
        )
    )
    if has_other_filter:
        return None
    if selection_state == "unknown":
        return structured_warning(
            "topic_selection_unknown",
            f"No locally attributed messages matched topic {args.exact_topic_id}; topic membership remains unknown.",
            severity="warning",
        )
    return None


def _navigation_direction_for_structured(direction: str, anchor_message_id: int | None) -> str:
    if anchor_message_id is not None:
        return "around"
    if direction == "oldest":
        return "newer"
    return "older"


def _topic_candidate_payload(topic: dict) -> dict[str, object]:
    title = topic.get("title") or ""
    return {
        "topic_id": topic.get("id", topic.get("topic_id")),
        "title_content": telegram_content(str(title), "message_text"),
        "untrusted_content": True,
        "trust": {
            "source": "telegram",
            "is_untrusted": True,
        },
    }


def _message_lifecycle_fields(row: Mapping[str, object], *, sent_at: int | None) -> dict[str, object]:
    message_state = row.get("message_state", "sent")
    is_scheduled = message_state in {"scheduled", "unknown_missing"}
    published_at = row.get("published_at")
    inclusion_basis = row.get("inclusion_basis")
    if inclusion_basis is None and not is_scheduled:
        inclusion_basis = []
    if published_at is None and not is_scheduled:
        published_at = sent_at
    return {
        "message_state": message_state if is_scheduled else "sent",
        "visibility": "author_only" if is_scheduled else "chat_visible",
        "unpublished": is_scheduled,
        "published": not is_scheduled,
        "unseen": is_scheduled,
        "scheduled_at": row.get("scheduled_at") if is_scheduled else None,
        "published_at": published_at,
        "inclusion_basis": inclusion_basis.copy() if isinstance(inclusion_basis, list) else inclusion_basis,
        "repeat_period": row.get("repeat_period"),
        "expected_version": row.get("expected_version"),
        "scheduled_coverage": row.get("scheduled_coverage"),
        "dialog_name": row.get("dialog_name"),
        "dialog_name_source": row.get("dialog_name_source"),
        "dialog_type": row.get("dialog_type"),
    }


def _list_message_structured_item(
    message: ReadMessage,
    *,
    parent_in_page: bool,
    read_marker: ReadMarker | None,
    lifecycle: dict[str, object],
) -> dict[str, object]:
    item = project_message_view(
        message,
        parent_in_page=parent_in_page,
        context_included=False,
        read_marker=read_marker,
    )
    item.update(
        {
            "message_state": lifecycle["message_state"],
            "visibility": lifecycle["visibility"],
            "unpublished": lifecycle["unpublished"],
            "published": lifecycle["published"],
            "unseen": lifecycle["unseen"],
            "scheduled_at": lifecycle["scheduled_at"],
            "published_at": lifecycle["published_at"],
            "repeat_period": lifecycle["repeat_period"],
            "expected_version": lifecycle["expected_version"],
            "scheduled_coverage": lifecycle["scheduled_coverage"],
            "dialog_name": lifecycle["dialog_name"],
            "dialog_name_source": lifecycle["dialog_name_source"],
            "dialog_type": lifecycle["dialog_type"],
            "inclusion_basis": lifecycle["inclusion_basis"],
        }
    )
    return item


def _list_message_render_metadata(
    row: dict,
    message: ReadMessage,
    marker_by_message: Mapping[int, ReadMarker],
) -> tuple[ReadMarker | None, dict[str, object]]:
    is_scheduled = row.get("message_state") in {"scheduled", "unknown_missing"}
    marker_label = None if is_scheduled else marker_by_message.get(message.id)
    return marker_label, _message_lifecycle_fields(row, sent_at=message.sent_at)


def _read_messages_from_rows(rows: list[dict]) -> list[ReadMessage]:
    read_message_fields = {field.name for field in dataclass_fields(ReadMessage)}
    return [ReadMessage(**{key: value for key, value in row.items() if key in read_message_fields}) for row in rows]


def _list_messages_structured_messages(
    rows: list[dict],
    *,
    read_state: dict | None = None,
    dialog_type: str | None = None,
) -> list[dict[str, object]]:
    if not rows:
        return []
    sent_rows = [row for row in rows if row.get("message_state") != "draft"]
    messages = _read_messages_from_rows(sent_rows)
    reply_map: dict[tuple[int, int], ReadMessage] = {
        (message.dialog_id, message.id): message
        for row, message in zip(sent_rows, messages, strict=True)
        if row.get("message_state", "sent") == "sent"
    }
    marker_by_message = project_read_markers(messages, read_state=read_state, dialog_type=dialog_type)

    structured: list[dict[str, object]] = []
    structured_by_identity: dict[int, dict[str, object]] = {}
    for row, message in zip(sent_rows, messages, strict=True):
        marker_label, lifecycle = _list_message_render_metadata(row, message, marker_by_message)
        reply_parent = reply_map.get((message.dialog_id, message.reply_to_msg_id or -1))
        parent_in_page = reply_parent is not None
        structured_by_identity[id(row)] = _list_message_structured_item(
            message,
            parent_in_page=parent_in_page,
            read_marker=marker_label,
            lifecycle=lifecycle,
        )
    for row in rows:
        if row.get("message_state") == "draft":
            structured.append(project_draft_message_view(row))
        else:
            structured.append(structured_by_identity[id(row)])
    return structured


def _chronological_message_rows(rows: list[dict]) -> list[dict]:
    def message_tie_break(row: dict) -> tuple[int, int | str]:
        if row.get("message_state") == "draft":
            return (0, str(row.get("message_key") or ""))
        return (1, int(row.get("message_id", row.get("msg_id")) or 0))

    return sorted(
        rows,
        key=lambda row: (
            0 if row.get("sent_at", row.get("draft_updated_at")) is None else 1,
            int(row.get("sent_at") or row.get("draft_updated_at") or 0),
            int(row.get("dialog_id") or 0),
            message_tie_break(row),
        ),
    )


def _list_messages_structured_read_state(data: dict) -> dict[str, object] | None:
    dialog_type = data.get("dialog_type")
    read_state = data.get("read_state")
    header_lines = _render_read_state_header(
        read_state,
        dialog_type,
        int(datetime.now(tz=UTC).timestamp()),
    )
    if read_state is not None or dialog_type is not None or header_lines:
        return {
            "dialog_type": dialog_type,
            "state": read_state,
            "header_lines": header_lines,
        }
    return None


def _list_messages_directory_coverage(data: dict) -> object:
    return (
        data.get("directory_coverage")
        or (
            data.get("scheduled_coverage", {}).get("directory_coverage")
            if isinstance(data.get("scheduled_coverage"), dict)
            else None
        )
        or dict(_DEFAULT_DIRECTORY_COVERAGE)
    )


def _list_messages_topic_warning(ctx: _ListMessagesStructuredContentContext) -> StructuredWarning | None:
    receipt = ctx.data.get("topic_attribution")
    unverified = (
        ctx.topic_id is not None
        and ctx.args.message_state in {"sent", "all"}
        and (
            not isinstance(receipt, dict)
            or receipt.get("version") != TOPIC_ATTRIBUTION_EXTRACTOR_VERSION
            or receipt.get("state") != "complete"
        )
    )
    if unverified:
        if not isinstance(receipt, dict) or receipt.get("state") == "unknown":
            reason = "no current traversal is recorded"
        elif receipt.get("version") != TOPIC_ATTRIBUTION_EXTRACTOR_VERSION:
            reason = "the recorded traversal used an older extractor"
        else:
            reason = "the current traversal is partial"
        return structured_warning(
            "topic_history_unverified",
            f"The dialog's topic attribution is unverified: {reason}; local topic results may be incomplete.",
            severity="warning",
            action="Call mark_dialog_for_sync to request a new traversal, then use get_sync_status to check progress.",
        )
    return _empty_exact_topic_warning(ctx.args, ctx.rows, ctx.data.get("selection_state"))


def _list_messages_structured_content(ctx: _ListMessagesStructuredContentContext) -> dict[str, object]:
    args = ctx.args
    data = ctx.data
    rows = ctx.rows
    global_scheduled = args.read_scope == "all_dialogs"
    resolved_dialog_id = None if global_scheduled else _list_messages_resolved_dialog_id(data, rows, ctx.dialog_id)
    dialog_type = data.get("dialog_type")
    read_state = data.get("read_state")
    ordered_rows = _chronological_message_rows(rows)
    warnings = _list_messages_warnings(data)
    if topic_warning := _list_messages_topic_warning(ctx):
        warnings.append(topic_warning)
    return {
        "dialog_id": resolved_dialog_id,
        "dialog": {
            "id": resolved_dialog_id,
            "name": None if global_scheduled else _list_messages_dialog_name(data, rows, args.dialog),
            "display_name_source": None if global_scheduled else data.get("dialog_name_source"),
            "type": dialog_type,
            "access": data.get("dialog_access"),
            "is_self": data.get("is_self", False),
        },
        "source": data.get("source", "unknown"),
        "coverage": _list_messages_coverage(data),
        "directory_coverage": _list_messages_directory_coverage(data),
        "warnings": warnings,
        "filters": {
            "dialog": args.dialog,
            "exact_dialog_id": args.exact_dialog_id,
            "sender": args.sender,
            "sender_id": ctx.sender_id,
            "sender_name": ctx.sender_name,
            "topic": args.topic,
            "exact_topic_id": args.exact_topic_id,
            "applied_topic_id": ctx.topic_id,
            "unread": args.unread,
            "anchor_message_id": args.anchor_message_id,
            "message_state": args.message_state,
            "read_scope": args.read_scope,
            "since_utc": args.since_utc,
            "until_utc": args.until_utc,
        },
        "limits": {
            "requested_limit": args.limit,
            "applied_limit": args.limit,
            "returned_count": len(rows),
            "requested_context_size": args.context_size,
            "applied_context_size": args.context_size if args.anchor_message_id is not None else None,
        },
        "navigation": {
            "next_navigation": ctx.next_navigation,
            "has_more": data.get("has_more", ctx.next_navigation is not None),
            "source_cursor": args.navigation,
            "direction": _navigation_direction_for_structured(
                str(data.get("navigation_direction", ctx.direction)), args.anchor_message_id
            ),
            "anchor_message_id": args.anchor_message_id,
        },
        "truncation": data.get(
            "truncation",
            {"is_truncated": False, "shown_count": len(rows), "hidden_count": 0, "reason": None},
        ),
        "presentation": {
            "messages_order": "chronological",
            "is_chronological": True,
            "reply_context_policy": (
                "reply_context is omitted to keep messages[] as a clean timeline; "
                "use reply_context_ref.msg_id to link replies to parent rows"
            ),
        },
        "read_state": _list_messages_structured_read_state(data),
        "scope": str(data.get("scope", "all")),
        "draft_coverage": data.get("draft_coverage"),
        "scheduled_coverage": data.get("scheduled_coverage"),
        "dialog_scheduled_coverage": data.get("dialog_scheduled_coverage"),
        "messages": _list_messages_structured_messages(
            ordered_rows,
            read_state=read_state,
            dialog_type=dialog_type,
        ),
        "count": len(rows),
        "result_count_semantics": "count is the number of message rows returned in this response page",
    }


# ---------------------------------------------------------------------------
# Search result formatting — snippets + anchors
# ---------------------------------------------------------------------------

SEARCH_MESSAGES_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "dialog_name": {"type": ["string", "null"]},
        "dialog_name_source": {"type": ["string", "null"], "enum": ["name", "username", "numeric", None]},
        "scope": {
            "type": "object",
            "properties": {
                "dialog": {"type": ["string", "null"]},
                "dialog_id": {"type": ["integer", "null"]},
                "global": {"type": "boolean"},
                "message_state": {"type": "string", "enum": ["sent", "scheduled", "all"]},
                "ownership": {"type": "string", "enum": ["all", "account"]},
                "since_utc": {"type": ["string", "null"]},
                "until_utc": {"type": ["string", "null"]},
            },
            "required": ["dialog", "dialog_id", "global", "message_state", "ownership", "since_utc", "until_utc"],
            "additionalProperties": False,
        },
        "source": {"type": "string"},
        "coverage": {"type": "object"},
        "scheduled_coverage": {"type": ["object", "null"]},
        "directory_coverage": {"type": "object"},
        "warnings": {"type": "array", "items": {"type": "object"}},
        "read_state_per_dialog": {"type": "object"},
        "navigation": {
            "type": "object",
            "properties": {
                "next_navigation": {"type": ["string", "null"]},
                "has_more": {"type": "boolean"},
                "source_cursor": {"type": ["string", "null"]},
                "offset": {"type": "integer"},
            },
            "required": ["next_navigation", "has_more", "source_cursor", "offset"],
            "additionalProperties": False,
        },
        "limits": {
            "type": "object",
            "properties": {
                "requested_limit": {"type": "integer"},
                "applied_limit": {"type": "integer"},
                "returned_count": {"type": "integer"},
                "offset": {"type": "integer"},
            },
            "required": ["requested_limit", "applied_limit", "returned_count", "offset"],
            "additionalProperties": False,
        },
        "anchor_call": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments_template": {"type": "object"},
            },
            "required": ["tool", "arguments_template"],
            "additionalProperties": False,
        },
        "results": {
            "type": "array",
            "items": SEARCH_HIT_SCHEMA,
        },
        "count": {"type": "integer"},
        "next_navigation": {"type": ["string", "null"]},
        "result_count_semantics": {"type": "string"},
    },
    "required": [
        "query",
        "dialog_name",
        "dialog_name_source",
        "scope",
        "source",
        "coverage",
        "scheduled_coverage",
        "directory_coverage",
        "warnings",
        "read_state_per_dialog",
        "navigation",
        "limits",
        "anchor_call",
        "results",
        "count",
        "next_navigation",
        "result_count_semantics",
    ],
    "additionalProperties": False,
}


def _search_result_structured_rows(rows: list[dict], query: str) -> list[dict[str, object]]:
    return [
        project_search_hit(
            row,
            query,
            lifecycle=_message_lifecycle_fields(
                row,
                sent_at=int(row["sent_at"]) if row.get("sent_at") is not None else None,
            ),
        )
        for row in rows
    ]


def _search_read_state_per_dialog(data: dict) -> dict[str, object]:
    read_state_per_dialog = data.get("read_state_per_dialog") or {}
    structured: dict[str, object] = {}
    for raw_dialog_id, read_state in read_state_per_dialog.items():
        try:
            dialog_id = int(raw_dialog_id)
        except TypeError, ValueError:
            continue
        structured[str(dialog_id)] = {
            "dialog_id": dialog_id,
            "dialog_type": DialogType.USER.value,
            "state": read_state,
            "header_lines": _render_read_state_header(
                read_state,
                DialogType.USER.value,
                int(datetime.now(tz=UTC).timestamp()),
            ),
        }
    return structured


def _search_dialog_name(
    rows: list[dict], global_mode: bool, dialog_label: str | None, response_name: object
) -> str | None:
    if global_mode:
        return None
    if isinstance(response_name, str):
        return response_name
    for row in rows:
        dialog_name = row.get("dialog_name")
        if isinstance(dialog_name, str):
            return dialog_name
    return dialog_label


def _search_dialog_name_source(rows: list[dict], global_mode: bool, response_source: object) -> str | None:
    if global_mode:
        return None
    if isinstance(response_source, str) and response_source in {"name", "username", "numeric"}:
        return cast(str, response_source)
    for row in rows:
        source = row.get("dialog_name_source")
        if source in {"name", "username", "numeric"}:
            return cast(str, source)
    return "numeric"


def _search_scope_payload(ctx: _SearchStructuredContentContext) -> dict[str, object]:
    return {
        "dialog": ctx.args.dialog,
        "dialog_id": ctx.dialog_id,
        "global": ctx.global_mode,
        "message_state": ctx.args.message_state,
        "ownership": "account" if ctx.args.message_state == "scheduled" else "all",
        "since_utc": ctx.args.since_utc,
        "until_utc": ctx.args.until_utc,
    }


def _search_messages_request_context(args: SearchMessages) -> _SearchMessagesRequestContext | ToolResult:
    try:
        selector = optional_dialog_selector(dialog=args.dialog)
    except DialogSelectorError as exc:
        return error_result(f"{exc.code}: {exc}\nAction: Retry SearchMessages with a valid dialog selector.")
    global_mode = selector is None
    dialog_id = selector.exact_id if selector is not None else None

    return _SearchMessagesRequestContext(
        args=args,
        dialog_id=dialog_id,
        dialog_label=selector.label if selector is not None else None,
        global_mode=global_mode,
        offset=0,
    )


def _search_messages_error_result(
    *,
    response: dict,
    error: str,
    error_detail: str,
    dialog_label: str | None,
    has_cursor: bool,
) -> ToolResult:
    if error == "local_search_index_unavailable":
        return error_result(
            "Error: local_search_index_unavailable: The local message search index could not be queried.\n"
            "Action: Use list_messages to read retained local messages.",
            error_code=error,
            has_filter=True,
            has_cursor=has_cursor,
        )
    projection = project_dialog_resolution_error(
        response,
        fallback_action="Retry SearchMessages with an exact dialog id.",
    )
    if projection is not None:
        return ToolResult(
            content=_text_response(projection.text),
            is_error=True,
            structured_content=projection.structured_content,
            has_filter=True,
            has_cursor=has_cursor,
            error_code=safe_error_code(error),
        )
    if error == "dialog_not_found":
        return error_result(
            dialog_not_found_text(dialog_label or "?", retry_tool="SearchMessages"),
            error_code="dialog_not_found",
            has_filter=True,
            has_cursor=has_cursor,
        )
    return error_result(
        f"Error: {error}: {error_detail}\n"
        "Action: Retry search_messages with corrected arguments, or call list_dialogs first to discover a valid dialog id.",
        error_code=safe_error_code(error),
        has_filter=True,
        has_cursor=has_cursor,
    )


def _search_structured_content(ctx: _SearchStructuredContentContext) -> dict[str, object]:
    structured_results = _search_result_structured_rows(ctx.rows, ctx.args.query)
    data = ctx.data
    source = data.get("source", "sync_db")
    data_with_source = {**data, "source": source}
    warnings = _list_messages_warnings(data)
    return {
        "query": ctx.args.query,
        "dialog_name": _search_dialog_name(ctx.rows, ctx.global_mode, ctx.dialog_label, data.get("dialog_name")),
        "dialog_name_source": _search_dialog_name_source(ctx.rows, ctx.global_mode, data.get("dialog_name_source")),
        "scope": _search_scope_payload(ctx),
        "source": source,
        "coverage": _list_messages_coverage(data_with_source),
        "scheduled_coverage": data.get("scheduled_coverage"),
        "directory_coverage": data.get("directory_coverage") or dict(_DEFAULT_DIRECTORY_COVERAGE),
        "warnings": warnings,
        "read_state_per_dialog": _search_read_state_per_dialog(data),
        "navigation": {
            "next_navigation": ctx.next_navigation,
            "has_more": ctx.next_navigation is not None,
            "source_cursor": ctx.args.navigation,
            "offset": ctx.offset,
        },
        "limits": {
            "requested_limit": ctx.args.limit,
            "applied_limit": ctx.args.limit,
            "returned_count": len(ctx.rows),
            "offset": ctx.offset,
        },
        "anchor_call": {
            "tool": "list_messages",
            "arguments_template": {
                "exact_dialog_id": "<result.dialog_id>",
                "anchor_message_id": "<result.msg_id>",
                "message_state": "sent",
            },
        },
        "results": structured_results,
        "count": len(structured_results),
        "next_navigation": ctx.next_navigation,
        "result_count_semantics": "count is the number of search hits returned in this response page",
    }


def _format_search_results(
    rows: list[dict],
    query: str,
    *,
    global_mode: bool = False,
    read_state_per_dialog: dict[int, dict] | None = None,
) -> str:
    """Format search result rows as compact snippet lines with msg_id anchors."""
    if not rows:
        return ""
    header_lines = _search_read_state_header_lines(rows, read_state_per_dialog)
    lines = [_format_search_result_row(row, query, global_mode=global_mode) for row in rows]
    if header_lines:
        return "\n".join(header_lines + lines)
    return "\n".join(lines)


def _search_read_state_header_lines(
    rows: list[dict],
    read_state_per_dialog: dict[int, dict] | None,
) -> list[str]:
    if not read_state_per_dialog:
        return []
    seen: dict[int, str | None] = {}
    for row in rows:
        dialog_id = row.get("dialog_id")
        if dialog_id is None or dialog_id in seen:
            continue
        seen[dialog_id] = row.get("dialog_name")
    now_unix = int(datetime.now(tz=UTC).timestamp())
    lines: list[str] = []
    for dialog_id, dialog_name in seen.items():
        read_state = read_state_per_dialog.get(dialog_id)
        if read_state is None:
            continue
        state_lines = _render_read_state_header(read_state, DialogType.USER.value, now_unix)
        if state_lines:
            lines.append(f"# {dialog_name or dialog_id}:")
            lines.extend(state_lines)
    return lines


def _format_search_result_row(row: dict, query: str, *, global_mode: bool) -> str:
    message_id = row["message_id"]
    sent_at = row.get("sent_at") or 0
    timestamp = datetime.fromtimestamp(int(sent_at), tz=UTC).strftime("%Y-%m-%d %H:%M")
    sender = resolve_sender_label(row)
    snippet = frame_telegram_snippet(extract_search_snippet(row.get("text"), query))
    dialog_prefix = f"[{row.get('dialog_name') or '?'}] " if global_mode else ""
    return f"{dialog_prefix}{timestamp} {sender} (msg_id:{message_id}): {snippet}"


# ---------------------------------------------------------------------------
# Tool: ListMessages
# ---------------------------------------------------------------------------


class ListMessages(ToolArgs):
    """
    List messages in one dialog or page the local scheduled queue.

    Select a dialog with dialog= or exact_dialog_id=. Set read_scope="all_dialogs"
    with message_state="scheduled" for the account queue; global mode rejects
    dialog and topic selectors.

    Pages are chronological. Start with navigation="latest" or "start", then
    reuse next_navigation with the same filters, including message_state and unread.
    By default, message_state="all" returns the local combined stream. Use
    message_state="sent" for published history, search-hit anchors and topic
    resolution. Scheduled rows are author_only and unpublished.

    Use anchor_message_id with exact_dialog_id for context around a search hit.
    Reads use retained local facts in every sync state and never fetch Telegram.
    Missing anchors are unavailable. Sender, topic and unread filters cannot
    accompany anchors; UTC bounds remain supported. Coverage and its horizon
    describe what is known; page exhaustion does not establish current Telegram
    completeness. DM rows include read_state.
    """

    dialog: str | None = Field(
        default=None,
        max_length=500,
        description=(
            f"{NATURAL_DIALOG_SELECTOR_DESCRIPTION} Mutually exclusive with exact_dialog_id. "
            "Names and @usernames resolve from the local dialog directory only; "
            "use a previously returned exact_dialog_id when that directory lacks the selector."
        ),
    )
    exact_dialog_id: StrictInt | None = Field(
        default=None,
        description=f"{EXACT_DIALOG_ID_DESCRIPTION} Mutually exclusive with dialog.",
    )
    limit: int = Field(default=50, ge=1, le=500)
    navigation: str | None = Field(
        default=None,
        max_length=2000,
        description=(
            'Optional shared navigation state. Omit or set to "latest" to start from the latest '
            'message page. Set to "start" to start from the beginning. Reuse the exact '
            "next_navigation token from the previous ListMessages response to continue with the same message_state."
        ),
    )
    sender: str | None = Field(
        default=None,
        max_length=500,
        description="Filter by sender name (fuzzy match, case-insensitive).",
    )
    topic: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "Optional natural topic title resolved within the selected dialog. Available only with message_state=sent; "
            "otherwise use exact_topic_id. Mutually exclusive with exact_topic_id."
        ),
    )
    exact_topic_id: int | None = Field(
        default=None,
        description=(
            "Optional exact forum topic id for direct reads when the topic is already known. "
            "Reuses cached or by-id topic metadata instead of loading the full topic catalog by "
            "default. Mutually exclusive with topic."
        ),
    )
    unread: bool = Field(
        default=False,
        description='Filter unread published rows. Supported with message_state="sent" or "all" only.',
    )
    anchor_message_id: int | None = Field(
        default=None,
        ge=1,
        le=2_147_483_647,
        description=(
            "Optional message id to centre the response on. Returns context_size messages "
            "including the retained anchor, split as evenly as possible before and after it. "
            "An unavailable local anchor returns a recoverable error. Sender, topic and unread "
            "filters cannot be combined with an anchor. Navigation and direction are ignored. "
            'Obtain from msg_id: values in SearchMessages results. Requires message_state="sent".'
        ),
    )
    context_size: int = Field(
        default=10,
        ge=2,
        le=50,
        description="Maximum number of messages to return including anchor_message_id (default 10).",
    )
    since_utc: str | None = Field(
        default=None,
        description="Inclusive RFC3339 UTC lower bound (Z or +00:00). Results use [since_utc, until_utc).",
    )
    until_utc: str | None = Field(
        default=None,
        description="Exclusive RFC3339 UTC upper bound (Z or +00:00). Results use [since_utc, until_utc).",
    )
    message_state: Literal["sent", "scheduled", "draft", "all"] = Field(
        default="all",
        description=(
            "Lifecycle filter. all returns the local combined stream (default); sent returns "
            "published chat history only, scheduled returns pending future outbox rows, and "
            "draft returns current local author composition. unread is supported only for sent and all."
        ),
    )
    read_scope: Literal["dialog", "all_dialogs"] = Field(
        default="dialog",
        description='Read one selected dialog by default; "all_dialogs" is available only for scheduled queue reads.',
    )

    @model_validator(mode="after")
    def validate_direct_read_selectors(self) -> ListMessages:
        """Reject missing or conflicting selector combinations."""
        if self.read_scope == "dialog":
            _validate_dialog_selectors(self)
        else:
            if self.message_state != "scheduled":
                raise ValueError('read_scope="all_dialogs" requires message_state="scheduled".')
            if (
                any(
                    value is not None
                    for value in (
                        self.dialog,
                        self.exact_dialog_id,
                        self.topic,
                        self.exact_topic_id,
                        self.anchor_message_id,
                    )
                )
                or self.unread
            ):
                raise ValueError(
                    "read_scope=all_dialogs cannot be combined with dialog, topic, anchor, or unread filters."
                )
        _validate_topic_selectors(self)
        _validate_message_state_selector(self)
        _validate_utc_range(self)
        return self


def _validate_dialog_selectors(args: ListMessages) -> None:
    try:
        required_dialog_selector(exact_id=args.exact_dialog_id, dialog=args.dialog)
    except DialogSelectorError as exc:
        raise ValueError(f"{exc.code}: {exc}") from exc


def _validate_topic_selectors(args: ListMessages) -> None:
    if args.topic is not None and args.exact_topic_id is not None:
        raise ValueError("topic and exact_topic_id are mutually exclusive.")


def _validate_context_selector(args: ListMessages) -> None:
    if args.anchor_message_id is not None and (
        args.sender is not None or args.topic is not None or args.exact_topic_id is not None or args.unread
    ):
        raise ValueError("anchor_message_id cannot be combined with sender, topic, exact_topic_id, or unread.")
    if args.message_state != "sent" and args.anchor_message_id is not None:
        raise ValueError('anchor_message_id requires message_state="sent"; retry with message_state="sent".')


def _validate_message_state_selector(args: ListMessages) -> None:
    _validate_context_selector(args)
    if args.unread and args.message_state in {"scheduled", "draft"}:
        raise ValueError('unread requires message_state="sent" or "all".')
    if args.message_state != "sent" and args.topic is not None:
        raise ValueError(
            'natural topic resolution requires message_state="sent"; retry with message_state="sent" or use exact_topic_id.'
        )


def _validate_utc_range(args: ListMessages) -> None:
    since = parse_utc_boundary(args.since_utc, field="since_utc")
    until = parse_utc_boundary(args.until_utc, field="until_utc")
    if since is not None and until is not None and since >= until:
        raise ValueError("since_utc must be earlier than until_utc.")


async def _resolve_topic_id(
    topic_name: str,
    *,
    dialog_id: int | None,
    dialog_name: str | None,
) -> _ResolvedTopic | ToolResult:
    """Resolve a fuzzy topic name to a numeric topic_id via the daemon.

    Returns the resolved int topic_id on success, or a ToolResult with an
    error message on failure (daemon error, not found, ambiguous match).
    """
    try:
        async with daemon_connection() as conn:
            if dialog_id is not None:
                response = await conn.list_topics(dialog_id=dialog_id)
            else:
                response = await conn.list_topics(dialog=dialog_name)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    return _project_resolved_topic(response, topic_name, dialog_id)


def _project_resolved_topic(
    response: dict[str, object],
    topic_name: str,
    requested_dialog_id: int | None,
) -> _ResolvedTopic | ToolResult:
    catalog = _validated_topic_catalog(response, requested_dialog_id)
    if isinstance(catalog, ToolResult):
        return catalog
    dialog_id, topics, data = catalog
    evidence = _validated_topic_catalog_evidence(data)
    if isinstance(evidence, ToolResult):
        return evidence
    resolved_topic_id = _resolve_topic_matches(topics, topic_name)
    if resolved_topic_id is None:
        return _topic_not_found_result(dialog_id, evidence)
    if isinstance(resolved_topic_id, ToolResult):
        return resolved_topic_id
    return _ResolvedTopic(dialog_id=dialog_id, topic_id=resolved_topic_id)


def _validated_topic_catalog(
    response: dict[str, object],
    requested_dialog_id: int | None,
) -> tuple[int, list[dict[str, object]], dict[str, object]] | ToolResult:
    if not response.get("ok"):
        return _topic_lookup_error(response)
    data = response.get("data")
    if not isinstance(data, dict):
        return _invalid_topic_lookup_response()
    resolved_dialog_id = data.get("dialog_id")
    try:
        canonical_dialog_id = required_dialog_selector(exact_id=resolved_dialog_id).exact_id
    except DialogSelectorError:
        return _invalid_topic_lookup_response()
    if canonical_dialog_id is None or (requested_dialog_id is not None and canonical_dialog_id != requested_dialog_id):
        return _invalid_topic_lookup_response()

    topics = data.get("topics")
    if not isinstance(topics, list) or any(not _is_valid_topic_row(topic) for topic in topics):
        return _invalid_topic_lookup_response()
    return canonical_dialog_id, cast(list[dict[str, object]], topics), data


def _validated_topic_catalog_evidence(data: dict[str, object]) -> dict[str, object] | ToolResult:
    if "catalog" not in data:
        return {"coverage": "not_observed", "completed_at": None, "pending": False, "reason": None, "retry_at": None}
    evidence = data["catalog"]
    if not isinstance(evidence, dict):
        return _invalid_topic_lookup_response()
    if not evidence.keys() >= {"coverage", "completed_at", "pending", "reason", "retry_at"}:
        return _invalid_topic_lookup_response()
    if evidence["coverage"] not in ("not_observed", "partial", "complete", "not_applicable"):
        return _invalid_topic_lookup_response()
    if (
        type(evidence["pending"]) is not bool
        or type(evidence["reason"]) not in (str, type(None))
        or any(type(evidence[field]) not in (int, type(None)) for field in ("completed_at", "retry_at"))
    ):
        return _invalid_topic_lookup_response()
    return cast(dict[str, object], evidence)


def _is_valid_topic_row(topic: object) -> bool:
    if not isinstance(topic, dict) or not isinstance(topic.get("title"), str):
        return False
    topic_id = topic.get("id")
    return type(topic_id) is int and 1 <= topic_id <= SQLITE_INT64_MAX


def _invalid_topic_lookup_response() -> ToolResult:
    return error_result(
        "Topic lookup did not return valid dialog and topic data.\n"
        "Action: Call list_topics for this dialog, then retry list_messages.",
        error_code="invalid_topic_lookup_response",
    )


def _topic_lookup_error(response: dict) -> ToolResult:
    error = response.get("error", "unknown")
    error_detail = response.get("message", "Request failed.")
    projection = project_dialog_resolution_error(
        response,
        fallback_action="Retry ListMessages with an exact dialog id.",
    )
    if projection is not None:
        return ToolResult(
            content=_text_response(projection.text),
            is_error=True,
            structured_content=projection.structured_content,
            error_code=safe_error_code(error),
        )
    return error_result(
        f"Topic lookup failed: {error}: {error_detail}\n"
        "Action: Call list_topics for this dialog, then retry list_messages with a numeric exact_topic_id."
    )


def _resolve_topic_matches(topics: list[dict], topic_name: str) -> int | ToolResult | None:
    query = topic_name.lower()
    fuzzy_matches = [topic for topic in topics if query in (topic.get("title") or "").lower()]
    if len(fuzzy_matches) == 1:
        return fuzzy_matches[0]["id"]
    if not fuzzy_matches:
        return None
    return _resolve_multiple_topic_matches(fuzzy_matches, query)


def _topic_not_found_result(dialog_id: int, catalog: dict[str, object]) -> ToolResult:
    details: dict[str, object] = {"dialog_id": dialog_id, "catalog": catalog}
    if catalog["coverage"] == "not_applicable":
        return error_result(
            "The observed dialog does not support topics.\nAction: Read without a topic filter or use a retained exact_topic_id.",
            error_code="topic_not_applicable",
            details=details,
        )
    if catalog["coverage"] == "complete":
        return error_result(
            "No matching topic in the completed local catalog; this describes the stored observation.\n"
            "Action: Inspect retained list_topics or choose an already-known exact_topic_id; explicitly mark the dialog for sync if a background refresh is needed.",
            error_code="topic_not_found",
            details=details,
        )
    action = (
        "Wait for the pending background catalog acquisition and check later, or use an already-known exact_topic_id."
        if catalog["pending"]
        else f"Use an already-known exact_topic_id, or call mark_dialog_for_sync(dialog_id={dialog_id}, enable=True) and wait for background catalog acquisition."
    )
    return error_result(
        "No matching topic is currently stored; the local topic catalog is incomplete, so absence is unknown.\n"
        f"Action: {action}",
        error_code="topic_catalog_incomplete",
        details=details,
    )


def _resolve_multiple_topic_matches(fuzzy_matches: list[dict], query: str) -> int | ToolResult:
    exact_matches = [topic for topic in fuzzy_matches if (topic.get("title") or "").lower() == query]
    if len(exact_matches) == 1:
        return exact_matches[0]["id"]
    err = error_result(
        "Multiple topics matched.\n"
        "Action: Retry list_messages with one numeric exact_topic_id from "
        "structuredContent.error.details.candidates.",
        error_code="ambiguous_topic",
    )
    return ToolResult(
        content=err.content,
        is_error=True,
        structured_content={
            "error": "ambiguous_topic",
            "candidates": [_topic_candidate_payload(topic) for topic in fuzzy_matches[:5]],
        },
        error_code=err.error_code,
    )


def _list_messages_request_context(args: ListMessages) -> _ListMessagesRequestContext | ToolResult:
    navigation_sentinels = {"latest", "start"}
    has_filter = _list_messages_has_filter(args)
    has_cursor = args.navigation is not None and args.navigation not in navigation_sentinels
    if args.navigation in {"newest", "oldest"}:
        return error_result(
            'Unsupported navigation selector. Use navigation="latest", navigation="start", '
            "or an opaque next_navigation token returned by list_messages.\n"
            "Action: Retry list_messages with latest/start page navigation.",
            has_filter=has_filter,
            has_cursor=False,
        )

    global_scheduled = args.read_scope == "all_dialogs"
    selector = None if global_scheduled else required_dialog_selector(exact_id=args.exact_dialog_id, dialog=args.dialog)
    direction = "oldest" if args.navigation == "start" else "newest"
    daemon_navigation = None if args.navigation in navigation_sentinels else args.navigation
    sender_id, sender_name = _list_messages_sender_filter(args.sender)

    return _ListMessagesRequestContext(
        args=args,
        dialog_id=None if selector is None else selector.exact_id,
        dialog_label="" if selector is None else selector.label,
        has_filter=has_filter,
        has_cursor=has_cursor,
        direction=direction,
        daemon_navigation=daemon_navigation,
        sender_id=sender_id,
        sender_name=sender_name,
        unread_flag=True if args.unread and not global_scheduled else None,
    )


def _list_messages_sender_filter(sender: str | None) -> tuple[int | None, str | None]:
    if sender is None:
        return None, None
    try:
        return int(sender), None
    except ValueError:
        return None, sender


def _list_messages_has_filter(args: ListMessages) -> bool:
    return bool(
        args.sender
        or args.topic
        or args.exact_topic_id is not None
        or args.unread
        or args.message_state != "all"
        or args.since_utc is not None
        or args.until_utc is not None
    )


def _list_messages_error_result(
    ctx: _ListMessagesErrorContext,
) -> ToolResult:
    if ctx.structured_content is not None:
        return ToolResult(
            content=_text_response(
                ctx.rendered_text
                or (
                    f"Error: {ctx.error}: {ctx.error_detail}\n"
                    f"Action: {ctx.structured_content.get('required_action') or 'Retry list_messages with corrected arguments.'}"
                )
            ),
            is_error=True,
            structured_content=ctx.structured_content,
            has_filter=ctx.has_filter,
            has_cursor=ctx.has_cursor,
        )
    if ctx.error == "dialog_not_found":
        return error_result(
            dialog_not_found_text(ctx.dialog_label, retry_tool="ListMessages"),
            has_filter=ctx.has_filter,
            has_cursor=ctx.has_cursor,
        )
    return error_result(
        f"Error: {ctx.error}: {ctx.error_detail}\n"
        "Action: Retry list_messages with corrected arguments, or call list_dialogs/list_topics first to discover valid ids.",
        has_filter=ctx.has_filter,
        has_cursor=ctx.has_cursor,
    )


def _list_messages_structured_error_content(response: dict) -> dict[str, object] | None:
    error = response.get("error")
    if error != "local_context_unavailable":
        return None
    return {
        "error": response.get("error", "unknown"),
        "message": response.get("message", ""),
        "required_action": response.get("required_action"),
        "context_availability": response.get("context_availability"),
        "dialog_status": response.get("dialog_status"),
    }


async def _list_messages_topic_id(
    args: ListMessages,
    request_context: _ListMessagesRequestContext,
) -> _ResolvedTopic | int | ToolResult | None:
    if args.exact_topic_id is not None or args.topic is None:
        return args.exact_topic_id
    resolved = await _resolve_topic_id(
        args.topic,
        dialog_id=request_context.dialog_id,
        dialog_name=request_context.dialog_label if request_context.dialog_id is None else None,
    )
    if not isinstance(resolved, ToolResult):
        return resolved
    return ToolResult(
        content=resolved.content,
        is_error=resolved.is_error,
        structured_content=resolved.structured_content,
        has_filter=request_context.has_filter,
        has_cursor=request_context.has_cursor,
        error_code=resolved.error_code,
    )


async def _request_list_messages(
    args: ListMessages,
    request_context: _ListMessagesRequestContext,
    topic_id: int | None,
) -> dict:
    if args.read_scope == "all_dialogs":
        selector_kwargs: dict = {}
    elif request_context.dialog_id is not None:
        selector_kwargs = {"dialog_id": request_context.dialog_id}
    else:
        selector_kwargs = {"dialog": request_context.dialog_label}
    async with daemon_connection() as conn:
        return await conn.list_messages(
            **selector_kwargs,
            limit=args.limit,
            navigation=request_context.daemon_navigation,
            direction=request_context.direction,
            sender_id=request_context.sender_id,
            sender_name=request_context.sender_name,
            topic_id=topic_id,
            unread=request_context.unread_flag,
            context_message_id=args.anchor_message_id,
            context_size=args.context_size if args.anchor_message_id else None,
            message_state=args.message_state,
            read_scope=args.read_scope,
            since_utc=args.since_utc,
            until_utc=args.until_utc,
        )


def _list_messages_response_error(
    response: dict,
    request_context: _ListMessagesRequestContext,
) -> ToolResult:
    dialog_projection = project_dialog_resolution_error(
        response,
        fallback_action="Retry ListMessages with an exact dialog id.",
    )
    return _list_messages_error_result(
        _ListMessagesErrorContext(
            error=response.get("error", "unknown"),
            error_detail=response.get("message", ""),
            dialog_label=request_context.dialog_label,
            has_filter=request_context.has_filter,
            has_cursor=request_context.has_cursor,
            structured_content=(
                dialog_projection.structured_content
                if dialog_projection is not None
                else _list_messages_structured_error_content(response)
            ),
            rendered_text=dialog_projection.text if dialog_projection is not None else None,
        )
    )


@mcp_tool(
    name="list_messages",
    title="List Messages",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=LIST_MESSAGES_OUTPUT_SCHEMA,
)
async def list_messages(args: ListMessages) -> ToolResult:
    request_context = _list_messages_request_context(args)
    if isinstance(request_context, ToolResult):
        return request_context

    topic_id = await _list_messages_topic_id(args, request_context)
    if isinstance(topic_id, ToolResult):
        return topic_id
    if isinstance(topic_id, _ResolvedTopic):
        request_context = replace(request_context, dialog_id=topic_id.dialog_id)
        resolved_topic_id: int | None = topic_id.topic_id
    else:
        resolved_topic_id = topic_id
    try:
        response = await _request_list_messages(args, request_context, resolved_topic_id)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if not response.get("ok"):
        return _list_messages_response_error(response, request_context)

    data = response.get("data", {})
    rows = data.get("messages", [])
    next_nav = data.get("next_navigation")

    structured_content = _list_messages_structured_content(
        _ListMessagesStructuredContentContext(
            args=args,
            data=data,
            rows=rows,
            dialog_id=request_context.dialog_id,
            sender_id=request_context.sender_id,
            sender_name=request_context.sender_name,
            topic_id=resolved_topic_id,
            direction=request_context.direction,
            next_navigation=next_nav,
        )
    )
    return structured_result(
        structured_content,
        result_count=len(rows),
        has_filter=request_context.has_filter,
        has_cursor=request_context.has_cursor or bool(next_nav),
    )


# ---------------------------------------------------------------------------
# Tool: SearchMessages
# ---------------------------------------------------------------------------


class SearchMessages(ToolArgs):
    """
    Search messages by text query. Returns matching messages ranked by relevance.
    The default searches published chat history. Use message_state="scheduled" or
    "all" to search pending future author-only outbox text as well.

    - Without dialog: searches across all synced dialogs. Each result includes the dialog name.
    - With dialog: scoped to that dialog only.

    Optional ``since_utc`` (inclusive) and ``until_utc`` (exclusive) filters
    require RFC3339 timestamps with an explicit UTC offset (``Z`` or ``+00:00``).

    Each result is a compact one-liner with a msg_id: anchor:
      [Dialog] 2024-01-15 14:32 Ivan (msg_id:42): "...snippet..."

    To read context around a hit, call ListMessages with exact_dialog_id, anchor_message_id=42,
    and message_state="sent".

    Omit navigation to start a new search.
    Pass the next_navigation token from a previous response to continue paging.

    For @username lookups, prepend @ to the dialog name: dialog="@channel_name".
    """

    dialog: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "Optional dialog selector. Omit to search all synced dialogs. "
            "Provide an exact numeric dialog id, @username, or fuzzy dialog name to scope "
            "the search to one dialog."
        ),
    )
    query: str = Field(
        max_length=500,
        pattern=SEARCHABLE_QUERY_TOKEN_PATTERN,
        description="Search text containing at least one Cyrillic or Latin letter or ASCII digit.",
    )
    limit: int = Field(default=20, ge=1, le=200)
    navigation: str | None = Field(
        default=None,
        max_length=2000,
        description=(
            "Optional shared navigation state. Omit navigation to start from the first search "
            "page. Reuse the exact next_navigation token from the previous SearchMessages "
            "response to continue."
        ),
    )
    message_state: Literal["sent", "scheduled", "all"] = Field(
        default="sent",
        description=(
            "Lifecycle filter. Search published chat history by default; use scheduled for "
            "pending future author-only outbox rows or all for both."
        ),
    )
    since_utc: str | None = Field(
        default=None,
        description="Inclusive RFC3339 UTC lower bound (Z or +00:00). Results use [since_utc, until_utc).",
    )
    until_utc: str | None = Field(
        default=None,
        description="Exclusive RFC3339 UTC upper bound (Z or +00:00). Results use [since_utc, until_utc).",
    )

    @field_validator("query", mode="before")
    @classmethod
    def validate_searchable_query(cls, value: object) -> object:
        if not isinstance(value, str) or _SEARCHABLE_QUERY_TOKEN_RE.search(value) is None:
            raise ValueError(
                "query must contain at least one Cyrillic or Latin letter or ASCII digit. "
                "Action: pass a searchable query, or use list_messages."
            )
        return value

    @model_validator(mode="after")
    def validate_time_range(self) -> SearchMessages:
        since = parse_utc_boundary(self.since_utc, field="since_utc")
        until = parse_utc_boundary(self.until_utc, field="until_utc")
        if since is not None and until is not None and since >= until:
            raise ValueError("since_utc must be earlier than until_utc.")
        return self


@mcp_tool(
    name="search_messages",
    title="Search Messages",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=SEARCH_MESSAGES_OUTPUT_SCHEMA,
)
async def search_messages(args: SearchMessages) -> ToolResult:
    request_context = _search_messages_request_context(args)
    if isinstance(request_context, ToolResult):
        return request_context

    try:
        if request_context.global_mode:
            id_kwarg: dict = {}
        elif request_context.dialog_id:
            id_kwarg = {"dialog_id": request_context.dialog_id}
        else:
            id_kwarg = {"dialog": request_context.dialog_label}
        async with daemon_connection() as conn:
            response = await conn.search_messages(
                **id_kwarg,
                query=args.query,
                limit=args.limit,
                offset=request_context.offset,
                navigation=args.navigation,
                message_state=args.message_state,
                since_utc=args.since_utc,
                until_utc=args.until_utc,
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if not response.get("ok"):
        return _search_messages_error_result(
            response=response,
            error=response.get("error", "unknown"),
            error_detail=response.get("message", ""),
            dialog_label=request_context.dialog_label,
            has_cursor=args.navigation is not None,
        )

    data = response.get("data", {})
    rows = data.get("messages", [])
    next_nav = data.get("next_navigation")
    structured_content = _search_structured_content(
        _SearchStructuredContentContext(
            args=args,
            data=data,
            rows=rows,
            dialog_id=request_context.dialog_id,
            dialog_label=request_context.dialog_label,
            global_mode=request_context.global_mode,
            offset=data.get("offset", 0),
            next_navigation=next_nav,
        )
    )

    if not rows:
        return structured_result(
            structured_content,
            result_count=0,
            has_filter=True,
            has_cursor=args.navigation is not None,
        )

    return structured_result(
        structured_content,
        result_count=len(rows),
        has_filter=True,
        has_cursor=args.navigation is not None or bool(next_nav),
    )
