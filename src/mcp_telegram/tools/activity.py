"""GetMyRecentActivity MCP tool — Phase 999.1."""

from collections.abc import Mapping
from typing import TypedDict, cast

from mcp.types import ToolAnnotations
from pydantic import Field, field_validator

from ..activity_dialog_kinds import DEFAULT_ACTIVITY_DIALOG_KINDS, normalize_activity_dialog_kinds
from ..models import ContentKind
from ._base import (
    DaemonNotRunningError,
    ToolArgs,
    ToolResult,
    _check_daemon_response,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    structured_result,
)
from .message_view import FORWARD_OUTPUT_SCHEMA
from .structured import MEDIA_OUTPUT_SCHEMA, SerializedMessageContent, serialize_message_content

GET_MY_RECENT_ACTIVITY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "since_hours": {
            "type": ["integer", "null"],
            "description": "Effective relative look-back in hours; omitted when explicit sent-time bounds apply without a relative window.",
        },
        "limit": {"type": "integer"},
        "dialog_kinds": {"type": "array", "items": {"type": "string"}},
        "sent_after": {"type": ["string", "null"]},
        "sent_before": {"type": ["string", "null"]},
        "text_query": {"type": ["string", "null"]},
        "has_more_local_matches": {"type": "boolean"},
        "comments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "dialog_id": {"type": "integer"},
                    "dialog_name": {"type": ["string", "null"]},
                    "dialog_type": {"type": "string"},
                    "dialog_category": {"type": "string"},
                    "message_id": {"type": "integer"},
                    "sent_at": {"type": ["integer", "null"]},
                    "text": {"type": "string"},
                    "content": {"type": ["object", "null"]},
                    "media": MEDIA_OUTPUT_SCHEMA,
                    "forward": FORWARD_OUTPUT_SCHEMA,
                    "history_sync_state": {"type": "string"},
                    "reply_count": {"type": "integer"},
                    "reactions": {"type": "array", "items": {"type": "object"}},
                    "context": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "dialog_id": {"type": "integer"},
                                "message_id": {"type": "integer"},
                                "sent_at": {"type": ["integer", "null"]},
                                "text": {"type": ["string", "null"]},
                                "sender_id": {"type": ["integer", "null"]},
                                "sender_name": {"type": ["string", "null"]},
                                "out": {"type": ["boolean", "null"]},
                                "available": {"type": "boolean"},
                                "is_telegram_content": {"type": "boolean"},
                                "relations": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": [
                                "dialog_id",
                                "message_id",
                                "sent_at",
                                "text",
                                "sender_id",
                                "sender_name",
                                "out",
                                "available",
                                "relations",
                                "is_telegram_content",
                            ],
                            "additionalProperties": False,
                        },
                    },
                    "context_truncated": {"type": "boolean"},
                    "navigation": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "tool": {"type": "string"},
                            "arguments": {
                                "type": "object",
                                "properties": {
                                    "exact_dialog_id": {"type": "integer"},
                                    "anchor_message_id": {"type": "integer"},
                                    "message_state": {"type": "string", "enum": ["sent"]},
                                },
                                "required": ["exact_dialog_id", "anchor_message_id", "message_state"],
                                "additionalProperties": False,
                            },
                        },
                        "required": ["text", "tool", "arguments"],
                        "additionalProperties": False,
                    },
                },
                "required": [
                    "dialog_id",
                    "dialog_name",
                    "dialog_type",
                    "dialog_category",
                    "message_id",
                    "sent_at",
                    "text",
                    "content",
                    "history_sync_state",
                    "reply_count",
                    "reactions",
                    "navigation",
                ],
                "additionalProperties": False,
            },
        },
        "count": {"type": "integer"},
        "result_count_semantics": {"type": "string"},
    },
    "required": [
        "since_hours",
        "limit",
        "dialog_kinds",
        "sent_after",
        "sent_before",
        "text_query",
        "has_more_local_matches",
        "comments",
        "count",
        "result_count_semantics",
    ],
    "additionalProperties": False,
}


class _ContextOptions(TypedDict, total=False):
    context: int
    include_replies_outside_window: bool


class GetMyRecentActivity(ToolArgs):
    """Show messages the connected account sent in recent non-DM chats by default.

    Searches locally retained messages. Coverage of the full period is unknown.
    reply_count is the maximum of the Telegram counter and locally retained replies;
    zero means no replies were observed in available evidence, not that none exist.
    Returns one block per sent message with dialog kind/category, reply_count, reactions, and
    navigation arguments for list_messages. Default dialog_kinds=["group",
    "forum"] excludes DMs; pass ["user","bot"], ["channel"], or ["all"] when
    needed. has_more_local_matches is true when the limit omitted at least one matching local message.
    """

    since_hours: int = Field(
        default=168,
        ge=1,
        le=8760,
        description="Look-back window in hours. Defaults to 168 unless a sent-time bound is supplied; explicitly supplied values intersect those bounds.",
    )
    limit: int = Field(
        default=500,
        ge=1,
        le=2000,
        description="Maximum number of per-comment blocks to return.",
    )
    dialog_kinds: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ACTIVITY_DIALOG_KINDS),
        min_length=1,
        max_length=8,
        description=(
            "Dialog kinds to include. Default ['group','forum'] excludes DMs. "
            "Use ['user','bot'] for personal/bot DMs, ['channel'] for channels, or ['all'] for no filter."
        ),
    )
    sent_after: str | None = Field(
        default=None,
        description="Inclusive lower sent-time bound as ISO-8601; timestamps without an offset are UTC.",
    )
    sent_before: str | None = Field(
        default=None,
        description="Inclusive upper sent-time bound as ISO-8601; timestamps without an offset are UTC.",
    )
    text_query: str | None = Field(
        default=None,
        description="Optional case-insensitive substring filter applied to message text.",
    )
    context: int | None = Field(
        default=None,
        ge=0,
        le=20,
        description="Local chronological neighbors per side; 0 includes direct relations only. Up to 500 supplemental messages per response and 500 candidate neighbors per side; context_truncated marks incomplete or uninspected context.",
    )
    include_replies_outside_window: bool = Field(
        default=False,
        description="Include direct parent and incoming replies outside the time window; enables direct relations even without context.",
    )

    _normalize_dialog_kinds = field_validator("dialog_kinds", mode="before")(normalize_activity_dialog_kinds)


def _comment_int(comment: Mapping[str, object], key: str) -> int:
    value = comment.get(key)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return 0


def _add_media_if_present(result: dict[str, object], media: object | None) -> None:
    if media is not None:
        result["media"] = media


def _comment_content(comment: Mapping[str, object]) -> SerializedMessageContent:
    raw_text = comment.get("text")
    raw_media_description = comment.get("media_description")
    text_value = raw_text if isinstance(raw_text, str) and raw_text else None
    media_value = raw_media_description if isinstance(raw_media_description, str) and raw_media_description else None
    # The public activity envelope requires a content object even for an
    # empty-body message.  An empty message-text wrapper preserves that
    # long-standing compatibility shape through the canonical serializer.
    text_value = {True: "", False: text_value}[text_value is None and media_value is None]
    content_kind = cast(
        ContentKind,
        {
            (False, False): "message_text",
            (False, True): "media_description",
            (True, False): "message_text",
            (True, True): "message_text",
        }[(bool(text_value), bool(media_value))],
    )
    media_kind_value = cast(str | None, comment.get("media_kind"))
    media_payload = comment.get("media_payload")
    return serialize_message_content(
        text_value,
        media_value,
        content_kind,
        media_kind_value,
        media_payload if isinstance(media_payload, dict) else None,
    )


def _structured_comment(comment: Mapping[str, object]) -> dict[str, object]:
    dialog_id = _comment_int(comment, "dialog_id")
    message_id = _comment_int(comment, "message_id")
    serialized = _comment_content(comment)
    serialized_content = serialized["content"]
    text = cast(str, (serialized_content or cast(dict[str, object], {})).get("text", ""))
    result: dict[str, object] = {
        "dialog_id": dialog_id,
        "dialog_name": comment.get("dialog_name"),
        "dialog_type": str(comment.get("dialog_type") or "unknown"),
        "dialog_category": str(comment.get("dialog_category") or "unknown"),
        "message_id": message_id,
        "sent_at": comment.get("sent_at"),
        "text": text,
        "content": serialized_content,
        "history_sync_state": comment.get("history_sync_state"),
        "reply_count": _comment_int(comment, "reply_count"),
        "reactions": comment.get("reactions") or [],
        "navigation": {
            "text": f"nav: dialog_id={dialog_id} message_id={message_id}",
            "tool": "list_messages",
            "arguments": {
                "exact_dialog_id": dialog_id,
                "anchor_message_id": message_id,
                "message_state": "sent",
            },
        },
    }
    _add_media_if_present(result, serialized["media"])
    if "forward" in comment:
        result["forward"] = comment["forward"]
    if "context" in comment:
        result["context"] = [
            {**item, "is_telegram_content": True} for item in cast(list[dict[str, object]], comment["context"])
        ]
        result["context_truncated"] = comment["context_truncated"]
    return result


def _chronological_comments(comments: list[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return sorted(
        comments,
        key=lambda comment: (
            _comment_int(comment, "sent_at"),
            _comment_int(comment, "dialog_id"),
            _comment_int(comment, "message_id"),
        ),
    )


def _effective_since_hours(args: GetMyRecentActivity) -> int | None:
    if "since_hours" in args.model_fields_set or not (args.sent_after or args.sent_before):
        return args.since_hours
    return None


@mcp_tool(
    name="get_my_recent_activity",
    title="Recent Activity",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=GET_MY_RECENT_ACTIVITY_OUTPUT_SCHEMA,
)
async def get_my_recent_activity(args: GetMyRecentActivity) -> ToolResult:
    since_hours = _effective_since_hours(args)
    try:
        async with daemon_connection() as conn:
            context_options: _ContextOptions = {}
            if args.context is not None:
                context_options["context"] = args.context
            if args.include_replies_outside_window:
                context_options["include_replies_outside_window"] = True
            response = await conn.get_my_recent_activity(
                since_hours=since_hours,
                limit=args.limit,
                dialog_kinds=args.dialog_kinds,
                sent_after=args.sent_after,
                sent_before=args.sent_before,
                text_query=args.text_query,
                **context_options,
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if err := _check_daemon_response(response):
        return err

    data = response.get("data") or {}
    comments = data.get("comments") or []
    dialog_kinds = data.get("dialog_kinds") or args.dialog_kinds
    structured_comments = [_structured_comment(comment) for comment in _chronological_comments(comments)]
    structured_content = {
        "since_hours": since_hours,
        "limit": args.limit,
        "dialog_kinds": dialog_kinds,
        "sent_after": data.get("sent_after", args.sent_after),
        "sent_before": data.get("sent_before", args.sent_before),
        "text_query": data.get("text_query", args.text_query),
        "has_more_local_matches": data["has_more_local_matches"],
        "comments": structured_comments,
        "count": len(structured_comments),
        "result_count_semantics": "count is the number of own-message activity rows returned in this response",
    }

    return structured_result(
        structured_content,
        result_count=len(comments),
        has_filter=dialog_kinds != ["all"],
    )
