"""MCP surface for recorded mentions of the connected account."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, cast

from pydantic import Field, StrictBool, StrictInt, model_validator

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
                                "signals": {
                                    "type": "array",
                                    "description": "How the message mentions the profile.",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "name": {"type": "string"},
                                            "term": {
                                                "type": "string",
                                                "description": "What matched: a profile term, @username or t.me/username of the account, its numeric id, or the id of the source the message was forwarded from.",
                                            },
                                        },
                                        "required": ["name", "term"],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["id", "kind", "signals"],
                            "additionalProperties": False,
                        },
                    },
                    "dialog_name": {"type": ["string", "null"]},
                    "dialog_type": {"type": "string"},
                    "sender_is_bot": {"type": "boolean", "description": "Absent when the sender's kind is unknown."},
                    "account_took_part_nearby": {
                        "type": "boolean",
                        "description": (
                            "True when the connected account wrote in the conversation around this message: "
                            "in its reply chain or a few messages before or after it."
                        ),
                    },
                },
                "required": [
                    *cast(list[str], MESSAGE_VIEW_SCHEMA["required"]),
                    "profiles",
                    "dialog_name",
                    "dialog_type",
                    "account_took_part_nearby",
                ],
                "additionalProperties": False,
            },
        },
        "profiles": {
            "type": "array",
            "description": "The configured search profiles; their search terms are not listed.",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "signals": {"type": "array", "items": {"type": "string"}, "description": "Signal names."},
                },
                "required": ["id", "signals"],
                "additionalProperties": False,
            },
        },
        "count": {"type": "integer", "description": "Messages in this page."},
        "has_more": {"type": "boolean"},
        "bots_left_out": {
            "type": "boolean",
            "description": "Present when messages of bots were left out of the range of this page.",
        },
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
    """Find who mentioned the connected account's owner or another configured profile (a product, a
    project) in messages of groups and channels, newest sent first, from the local store. Use it to
    find conversations worth joining, and where messages of a listed source were forwarded to. The
    account's own messages appear only when they forward from a listed source: they have out=true,
    and without_me=true leaves them out. Direct chats are not searched.
    Each message lists the profiles it mentions and, per profile, the signals: how it mentions them.
    By default the result holds everything except messages of senders known to be bots; set
    without_me=true to find discussions the account did not take part in.
    For a periodic check, let the time windows overlap: a channel message can be stored up to about
    half an hour after it was sent.
    kind "exact" is an unambiguous term (for the account also its numeric id, @username and
    t.me/username) or a forward from a listed source; "possible" is an ambiguous word used near a
    definite mention of the same profile
    (for the account owner's profile also near a conversation the account takes part in).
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
        default=None, description='Default "all": exact and possible mentions.'
    )
    signal: str | None = Field(
        default=None,
        description=(
            "One signal name from the response's profiles: only messages with it, and only its findings. "
            "Default: every signal."
        ),
    )
    include_bots: StrictBool | None = Field(
        default=None, description="true also returns messages of senders known to be bots. Default: false."
    )
    without_me: StrictBool | None = Field(
        default=None,
        description=("true returns only messages whose account_took_part_nearby is false. Default: false."),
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
    result.update({key: item[key] for key in ("profiles", "dialog_name", "dialog_type", "account_took_part_nearby")})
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
    has_filter = any(
        (
            args.kind,
            args.profile,
            args.signal,
            args.include_bots,
            args.without_me,
            args.dialog,
            args.exact_dialog_id,
            args.since_utc,
            args.until_utc,
        )
    )
    try:
        async with daemon_connection() as conn:
            response = await conn.list_mentions(
                since_utc=args.since_utc,
                until_utc=args.until_utc,
                kind=args.kind,
                profile=args.profile,
                signal=args.signal,
                include_bots=args.include_bots,
                without_me=args.without_me,
                dialog_id=args.exact_dialog_id,
                dialog=args.dialog,
                limit=args.limit,
                navigation=args.navigation,
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}", has_filter=has_filter)
    if err := _check_daemon_response(
        response,
        action="Use a listed profile id or signal name, or restart without navigation if the cursor is invalid.",
        has_filter=has_filter,
    ):
        return err
    data = cast(Mapping[str, object], response["data"])
    mentions = [_mention(item) for item in cast(list[Mapping[str, object]], data["mentions"])]
    return structured_result(
        {
            **({"bots_left_out": True} if "bots_left_out" in data else {}),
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
