import logging

from pydantic import Field, model_validator

from ..dialog_selector import DialogSelectorError, required_dialog_selector
from ..errors import (
    no_usage_data_text,
    usage_stats_query_error_text,
)
from ._base import (
    TOOL_REGISTRY,
    DaemonNotRunningError,
    ToolAnnotations,
    ToolArgs,
    ToolResult,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    structured_result,
)
from .dialog_resolution import project_dialog_resolution_error

logger = logging.getLogger(__name__)
_DEEP_PAGE_DEPTH_THRESHOLD = 5
_USAGE_SUMMARY_TOKEN_LIMIT = 100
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

GET_USAGE_STATS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "empty": {"type": "boolean"},
        "total_calls": {"type": "integer"},
        "tool_distribution": {"type": "object"},
        "capability_distribution": {"type": "object"},
        "contract_distribution": {"type": "object"},
        "error_distribution": {"type": "object"},
        "max_page_depth": {"type": "integer"},
        "filter_count": {"type": "integer"},
        "latency_median_ms": {"type": ["number", "null"]},
        "latency_p95_ms": {"type": ["number", "null"]},
        "unobserved_tools": {"type": "array", "items": {"type": "string"}},
        "history_started_at_ms": {"type": ["integer", "null"]},
        "last_cap_truncation_ms": {"type": ["integer", "null"]},
        "history_segments": {"type": "array", "items": {"type": "object"}},
    },
    "required": [
        "summary",
        "empty",
        "total_calls",
        "tool_distribution",
        "capability_distribution",
        "contract_distribution",
        "error_distribution",
        "max_page_depth",
        "filter_count",
        "latency_median_ms",
        "latency_p95_ms",
        "unobserved_tools",
        "history_started_at_ms",
        "last_cap_truncation_ms",
        "history_segments",
    ],
    "additionalProperties": False,
}


GET_DIALOG_STATS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "dialog": {"type": "string"},
        "dialog_id": {"type": ["integer", "null"]},
        "directory_coverage": {"type": "object"},
        "history_sync_state": {"type": "string"},
        "coverage": {
            "type": "string",
            "enum": ["unknown", "partial", "complete_as_of"],
            "description": "Message history coverage only; does not establish completeness of reactions or other fields.",
        },
        "observation_horizon_at": {"type": ["integer", "null"]},
        "top_n": {"type": "integer"},
        "top_reactions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "emoji": {"type": ["string", "null"]},
                    "count": {"type": "integer"},
                },
                "required": ["emoji", "count"],
                "additionalProperties": False,
            },
        },
        "top_mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "value": {"type": ["string", "null"]},
                    "count": {"type": "integer"},
                },
                "required": ["value", "count"],
                "additionalProperties": False,
            },
        },
        "top_hashtags": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "value": {"type": ["string", "null"]},
                    "count": {"type": "integer"},
                },
                "required": ["value", "count"],
                "additionalProperties": False,
            },
        },
        "top_forwards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "peer_id": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "count": {"type": "integer"},
                },
                "required": ["peer_id", "name", "count"],
                "additionalProperties": False,
            },
        },
        "section_counts": {
            "type": "object",
            "properties": {
                "top_reactions": {"type": "integer"},
                "top_mentions": {"type": "integer"},
                "top_hashtags": {"type": "integer"},
                "top_forwards": {"type": "integer"},
            },
            "required": ["top_reactions", "top_mentions", "top_hashtags", "top_forwards"],
            "additionalProperties": False,
        },
        "count": {"type": "integer"},
        "result_count_semantics": {"type": "string"},
    },
    "required": [
        "dialog",
        "dialog_id",
        "directory_coverage",
        "history_sync_state",
        "coverage",
        "observation_horizon_at",
        "top_n",
        "top_reactions",
        "top_mentions",
        "top_hashtags",
        "top_forwards",
        "section_counts",
        "count",
        "result_count_semantics",
    ],
    "additionalProperties": False,
}


def format_usage_summary(stats: dict) -> str:
    """Generate <100 token natural-language summary of usage patterns.

    Input dict keys:
    - tool_distribution: dict[str, int] — {tool_name: count}
    - error_distribution: dict[str, int] — {error_type: count}
    - max_page_depth: int
    - total_calls: int
    - filter_count: int
    - latency_median_ms: float
    - latency_p95_ms: float

    Output: natural-language string, target 60-80 tokens, < 100 hard limit.
    """
    parts = [
        summary
        for summary in (
            _usage_tool_summary(stats),
            _usage_depth_summary(stats),
            _usage_error_summary(stats),
            _usage_filter_summary(stats),
            _usage_latency_summary(stats),
        )
        if summary
    ]
    return _truncate_usage_summary(" ".join(parts))


def _usage_tool_summary(stats: dict) -> str:
    distribution = stats.get("tool_distribution")
    if not distribution:
        return ""
    most_used = sorted(distribution.items(), key=lambda item: item[1], reverse=True)[:2]
    if not most_used:
        return ""
    name, count = most_used[0]
    total_calls = stats["total_calls"]
    percentage = int(count * 100 / total_calls) if total_calls > 0 else 0
    return f"Most active: {name} ({percentage}% of calls)"


def _usage_depth_summary(stats: dict) -> str:
    depth = stats.get("max_page_depth", 0)
    return f"Deep scrolling detected: max page depth {depth}" if depth >= _DEEP_PAGE_DEPTH_THRESHOLD else ""


def _usage_error_summary(stats: dict) -> str:
    distribution = stats.get("error_distribution")
    if not distribution:
        return ""
    errors = ", ".join(
        f"{error} ({count})"
        for error, count in sorted(distribution.items(), key=lambda item: item[1], reverse=True)[:3]
    )
    return f"Errors: {errors}"


def _usage_filter_summary(stats: dict) -> str:
    total_calls = stats.get("total_calls", 0)
    filter_count = stats.get("filter_count", 0)
    if total_calls <= 0 or filter_count <= 0:
        return ""
    return f"Filtered queries: {int(filter_count * 100 / total_calls)}%"


def _usage_latency_summary(stats: dict) -> str:
    median = stats.get("latency_median_ms", 0)
    p95 = stats.get("latency_p95_ms", 0)
    return f"Response time: {median:.0f}ms median, {p95:.0f}ms p95" if median or p95 else ""


def _truncate_usage_summary(summary: str) -> str:
    tokens = summary.split()
    if len(tokens) > _USAGE_SUMMARY_TOKEN_LIMIT:
        return " ".join(tokens[:_USAGE_SUMMARY_TOKEN_LIMIT]) + "..."
    return summary


class GetUsageStats(ToolArgs):
    """Get actionable usage statistics from telemetry (last 30 days)."""


def _usage_structured_content(stats: dict, *, summary: str, empty: bool) -> dict[str, object]:
    observed = set((stats.get("tool_distribution") or {}).keys())
    return {
        "summary": summary,
        "empty": empty,
        "total_calls": int(stats.get("total_calls", 0) or 0),
        "tool_distribution": stats.get("tool_distribution") or {},
        "capability_distribution": stats.get("capability_distribution") or {},
        "contract_distribution": stats.get("contract_distribution") or {},
        "error_distribution": stats.get("error_distribution") or {},
        "max_page_depth": int(stats.get("max_page_depth", 0) or 0),
        "filter_count": int(stats.get("filter_count", 0) or 0),
        "latency_median_ms": stats.get("latency_median_ms"),
        "latency_p95_ms": stats.get("latency_p95_ms"),
        "unobserved_tools": sorted(set(TOOL_REGISTRY) - observed),
        "history_started_at_ms": stats.get("history_started_at_ms"),
        "last_cap_truncation_ms": stats.get("last_cap_truncation_ms"),
        "history_segments": stats.get("history_segments", []),
    }


@mcp_tool(
    name="get_usage_stats",
    title="Usage Stats",
    posture="secondary/helper",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=GET_USAGE_STATS_OUTPUT_SCHEMA,
)
async def get_usage_stats(args: GetUsageStats) -> ToolResult:
    try:
        async with daemon_connection() as conn:
            response = await conn.get_usage_stats()
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if not response.get("ok"):
        error_msg = response.get("error", "Unknown error")
        return error_result(usage_stats_query_error_text(error_msg))

    stats = response.get("data", {})
    if not stats or stats.get("total_calls", 0) == 0:
        summary = no_usage_data_text()
        return structured_result(_usage_structured_content(stats, summary=summary, empty=True))

    summary = format_usage_summary(stats)
    summary_text = summary or no_usage_data_text()
    return structured_result(_usage_structured_content(stats, summary=summary_text, empty=False))


class GetDialogStats(ToolArgs):
    """Return retained local analytics for one dialog: top reactions (emoji+count),
    top @mentions, top #hashtags, and top forward sources. Pass a dialog name, @username,
    or numeric dialog_id. Sync enrollment is not required. Empty aggregates mean no
    retained observations, not that Telegram has none. Coverage describes message history
    only; it does not establish completeness of reactions or other fields.

    top_n controls how many entries are returned in each category independently —
    e.g. top_n=5 returns up to 5 reactions, 5 mentions, 5 hashtags, and 5 forward sources."""

    dialog: str = Field(max_length=500, description="Dialog name, @username, or numeric id")
    top_n: int = Field(
        default=5,
        ge=1,
        le=20,
        description="How many top entries to return per category (reactions, mentions, hashtags, forward sources)",
    )

    @model_validator(mode="after")
    def validate_dialog_selector(self) -> GetDialogStats:
        try:
            required_dialog_selector(dialog=self.dialog)
        except DialogSelectorError as exc:
            raise ValueError(f"{exc.code}: {exc}") from exc
        return self


@mcp_tool(
    name="get_dialog_stats",
    title="Dialog Stats",
    posture="secondary/helper",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
    output_schema=GET_DIALOG_STATS_OUTPUT_SCHEMA,
)
async def get_dialog_stats(args: GetDialogStats) -> ToolResult:
    selector = required_dialog_selector(dialog=args.dialog)
    dialog_id = selector.exact_id
    try:
        async with daemon_connection() as conn:
            if dialog_id is not None:
                response = await conn.get_dialog_stats(dialog_id=dialog_id, limit=args.top_n)
            else:
                response = await conn.get_dialog_stats(dialog=selector.query, limit=args.top_n)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if not response.get("ok"):
        error = response.get("error", "")
        msg = response.get("message", "Request failed.")
        projection = project_dialog_resolution_error(
            response,
            fallback_action="Retry GetDialogStats with an exact dialog id.",
        )
        if projection is not None:
            err = error_result(projection.text)
            return ToolResult(
                content=err.content,
                is_error=True,
                structured_content=projection.structured_content,
            )
        if error == "dialog_not_found":
            from ..errors import dialog_not_found_text

            return error_result(dialog_not_found_text(args.dialog, retry_tool="GetDialogStats"))
        return error_result(
            f"Error: {error}: {msg}\n"
            "Action: Retry GetDialogStats with a corrected dialog id/name, or call ListDialogs first."
        )

    data = response.get("data", {})
    reactions = data.get("top_reactions", [])
    mentions = data.get("top_mentions", [])
    hashtags = data.get("top_hashtags", [])
    forwards = data.get("top_forwards", [])

    total = len(reactions) + len(mentions) + len(hashtags) + len(forwards)
    structured_content = {
        "dialog": args.dialog,
        "dialog_id": data.get("dialog_id", dialog_id),
        "directory_coverage": data.get("directory_coverage") or dict(_DEFAULT_DIRECTORY_COVERAGE),
        "history_sync_state": data.get("history_sync_state", "not_synced"),
        "coverage": data.get("coverage", "unknown"),
        "observation_horizon_at": data.get("observation_horizon_at"),
        "top_n": args.top_n,
        "top_reactions": reactions,
        "top_mentions": mentions,
        "top_hashtags": hashtags,
        "top_forwards": forwards,
        "section_counts": {
            "top_reactions": len(reactions),
            "top_mentions": len(mentions),
            "top_hashtags": len(hashtags),
            "top_forwards": len(forwards),
        },
        "count": total,
        "result_count_semantics": "count is the total number of aggregate rows across reactions, mentions, hashtags, and forward sources",
    }
    return structured_result(structured_content, result_count=total)
