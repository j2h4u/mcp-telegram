"""MCP surface for recorded mentions of the connected account."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, cast

from pydantic import Field, StrictInt, model_validator

from ..dialog_selector import (
    EXACT_DIALOG_ID_DESCRIPTION,
    NATURAL_DIALOG_SELECTOR_DESCRIPTION,
    optional_dialog_selector,
)
from ..temporal import read_time_bounds
from ._base import (
    DaemonNotRunningError,
    ToolAnnotations,
    ToolArgs,
    ToolResult,
    _check_daemon_response,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    structured_result,
)
from .message_view import MESSAGE_VIEW_SCHEMA, project_message_view
from .reading import read_messages_from_rows

LIST_MENTIONS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    **cast(dict[str, object], MESSAGE_VIEW_SCHEMA["properties"]),
                    "profiles": {
                        "type": "array",
                        "description": "The search profiles that found this message.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "kind": {"type": "string", "enum": ["exact", "possible"]},
                                "term": {
                                    "type": "string",
                                    "description": "What matched: a profile term, the account's username or its numeric id.",
                                },
                            },
                            "required": ["id", "kind", "term"],
                            "additionalProperties": False,
                        },
                    },
                    "dialog_name": {"type": ["string", "null"]},
                    "dialog_type": {"type": "string"},
                    "sender_is_bot": {"type": "boolean", "description": "Absent when the sender's kind is unknown."},
                },
                "required": [
                    *cast(list[str], MESSAGE_VIEW_SCHEMA["required"]),
                    "profiles",
                    "dialog_name",
                    "dialog_type",
                ],
                "additionalProperties": False,
            },
        },
        "profiles": {
            "type": "array",
            "description": "The configured search profiles; their search terms are not listed.",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        "count": {"type": "integer", "description": "Messages in this page."},
        "has_more": {"type": "boolean"},
        "next_navigation": {"type": ["string", "null"]},
        "coverage": {
            "type": "object",
            "properties": {
                "direct_chats_searched": {"type": "boolean", "const": False},
                "unchecked_messages": {
                    "type": "integer",
                    "description": "Stored messages still waiting for a check, in all chats and at any time.",
                },
                "history_queueing_unfinished": {
                    "type": "boolean",
                    "description": "Present while older messages are not yet counted in unchecked_messages.",
                },
            },
            "required": ["direct_chats_searched"],
            "additionalProperties": False,
        },
    },
    "required": ["mentions", "profiles", "count", "has_more", "next_navigation", "coverage"],
    "additionalProperties": False,
}


class ListMentions(ToolArgs):
    """Search the configured mention profiles, the connected account owner's among them: messages
    that others wrote in groups and channels, newest sent first, from the local store. Direct
    chats are not searched. The response lists the profiles; each message lists those that found
    it. kind "exact" is an unambiguous term (for the owner also the username and numeric id);
    "possible" is an ambiguous word used near a definite mention of the same profile (for the
    account owner's profile also near a conversation the account takes part in).
    Messages of chats the account is not a member of are kept for a limited time, except exact
    findings with their surroundings. To read the conversation around a result, call
    list_messages with exact_dialog_id=<dialog_id> and anchor_message_id=<msg_id>."""

    profile: str | None = Field(
        default=None, description="One profile id from the response's profiles. Default: every profile."
    )
    since_utc: str | None = Field(
        default=None,
        description="Inclusive RFC3339 UTC lower bound of the sent time. Default: 7 days before until_utc, or before now.",
    )
    until_utc: str | None = Field(default=None, description="Exclusive RFC3339 UTC upper bound of the sent time.")
    kind: Literal["exact", "possible", "all"] | None = Field(
        default=None, description='Default "exact". "all" returns exact and possible mentions.'
    )
    dialog: str | None = Field(
        default=None,
        description=f"{NATURAL_DIALOG_SELECTOR_DESCRIPTION} Mutually exclusive with exact_dialog_id.",
    )
    exact_dialog_id: StrictInt | None = Field(default=None, description=EXACT_DIALOG_ID_DESCRIPTION)
    limit: int = Field(default=50, ge=1, le=200, strict=True, description="Maximum mentions in one page.")
    navigation: str | None = Field(
        default=None,
        description="next_navigation of the preceding page. It keeps the filters: omit them or repeat them unchanged.",
    )

    @model_validator(mode="after")
    def validate_selectors(self) -> ListMentions:
        read_time_bounds(self.since_utc, self.until_utc)
        optional_dialog_selector(exact_id=self.exact_dialog_id, dialog=self.dialog)
        return self


def _mention(item: Mapping[str, object]) -> dict[str, object]:
    (message,) = read_messages_from_rows([cast("dict[str, object]", item["message"])])
    result = project_message_view(message)
    result.update({key: item[key] for key in ("profiles", "dialog_name", "dialog_type")})
    if item["sender_is_bot"] is not None:
        result["sender_is_bot"] = item["sender_is_bot"]
    return result


@mcp_tool(
    name="list_mentions",
    title="List Mentions",
    posture="primary",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=LIST_MENTIONS_OUTPUT_SCHEMA,
)
async def list_mentions(args: ListMentions) -> ToolResult:
    has_filter = any((args.kind, args.profile, args.dialog, args.exact_dialog_id, args.since_utc, args.until_utc))
    try:
        async with daemon_connection() as conn:
            response = await conn.list_mentions(
                since_utc=args.since_utc,
                until_utc=args.until_utc,
                kind=args.kind,
                profile=args.profile,
                dialog_id=args.exact_dialog_id,
                dialog=args.dialog,
                limit=args.limit,
                navigation=args.navigation,
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}", has_filter=has_filter)
    if err := _check_daemon_response(
        response,
        action="Use a listed profile id, or restart without navigation if the cursor is invalid.",
        has_filter=has_filter,
    ):
        return err
    data = cast(Mapping[str, object], response["data"])
    mentions = [_mention(item) for item in cast(list[Mapping[str, object]], data["mentions"])]
    return structured_result(
        {
            "mentions": mentions,
            "profiles": data["profiles"],
            "count": len(mentions),
            "has_more": data["next_navigation"] is not None,
            "next_navigation": data["next_navigation"],
            "coverage": data["coverage"],
        },
        result_count=len(mentions),
        has_cursor=args.navigation is not None or data["next_navigation"] is not None,
        has_filter=has_filter,
    )


__all__ = ["ListMentions", "list_mentions"]
