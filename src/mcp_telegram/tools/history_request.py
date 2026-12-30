"""Explicit bounded acquisition of message history."""

from typing import cast

from pydantic import Field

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


class RequestMessageHistory(ToolArgs):
    """Acquire a bounded history fragment of any dialog without enabling ongoing sync.

    Select exactly one of latest_n, a UTC interval, or anchor_message_id.
    Interval requests return at most 100 messages per call. Read saved messages with
    list_messages. Repeat with refresh=true to fetch again.
    For latest or interval pages, pass next_before_message_id as before_message_id.
    """

    dialog_id: int = Field(description="Signed numeric dialog ID from list_dialogs")
    latest_n: int | None = Field(default=None, ge=1, le=100, description="Number of latest messages, at most 100")
    since_utc: int | None = Field(default=None, description="Inclusive interval start, Unix seconds UTC")
    until_utc: int | None = Field(default=None, description="Exclusive interval end, Unix seconds UTC")
    anchor_message_id: int | None = Field(default=None, gt=0, description="Message ID around which to acquire context")
    neighbors_per_side: int = Field(
        default=4,
        ge=0,
        le=40,
        description="For an anchor, number of neighboring messages on each side, excluding the anchor",
    )
    before_message_id: int | None = Field(
        default=None, gt=0, description="Exclusive continuation cursor for latest or interval"
    )
    refresh: bool = Field(default=False, description="Fetch again even if the fragment is already available")


def _invalid_history_selector(args: RequestMessageHistory) -> bool:
    interval = args.since_utc is not None or args.until_utc is not None
    selectors = sum((args.latest_n is not None, interval, args.anchor_message_id is not None))
    invalid_interval = interval and (
        args.since_utc is None or args.until_utc is None or args.since_utc >= args.until_utc
    )
    invalid_cursor = args.anchor_message_id is not None and args.before_message_id is not None
    return selectors != 1 or invalid_interval or invalid_cursor


@mcp_tool(
    name="request_message_history",
    title="Request Message History",
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    ),
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "dialog_id": {"type": "integer"},
            "status": {"enum": ["available", "fetched", "partial", "empty"]},
            "count": {"type": "integer"},
            "next_before_message_id": {"type": "integer"},
        },
        "required": ["ok", "dialog_id", "status", "count"],
        "additionalProperties": False,
    },
)
async def request_message_history(args: RequestMessageHistory) -> ToolResult:
    if _invalid_history_selector(args):
        return error_result(
            "Select exactly one of latest_n, since_utc and until_utc, or anchor_message_id. "
            "The interval must increase; before_message_id is only for latest or interval pages. "
            "Action: Correct the selector and retry."
        )
    try:
        async with daemon_connection() as conn:
            excluded = {"timezone", "neighbors_per_side"}
            payload = cast(dict[str, object], args.model_dump(exclude_none=True, exclude=excluded))
            if args.anchor_message_id is not None:
                payload["context_size"] = args.neighbors_per_side
            response = await conn.request_message_history(**payload)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")
    if err := _check_daemon_response(response):
        return err
    result = {key: response[key] for key in ("ok", "dialog_id", "status", "count")}
    if "next_before_message_id" in response:
        result["next_before_message_id"] = response["next_before_message_id"]
    return structured_result(result, result_count=1)
