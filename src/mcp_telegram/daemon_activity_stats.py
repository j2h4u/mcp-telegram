"""Activity and stats service extracted from daemon_api."""

import asyncio
import json
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from .activity_dialog_kinds import normalize_activity_dialog_kinds
from .daemon_message import (
    fetch_forward_sources_by_message,
    fetch_reaction_counts_by_message,
    fetch_text_links_by_message,
)
from .dialog_directory_coverage import DialogDirectoryCoverage
from .dialog_identity import read_dialog_identities
from .dialog_identity_contracts import DialogIdentity
from .dialog_selector import DialogSelector, DialogSelectorError, required_dialog_selector
from .media_fact import decode_media_fact
from .message_content import MessageSnapshot, project_message_content
from .models import DialogType
from .sync_db import open_sync_db_reader
from .sync_read_model import history_sync_state, local_history_coverage


class _LoggerLike(Protocol):
    def debug(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def info(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def warning(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def error(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def exception(self, msg: str, *_args: object, **_kwargs: object) -> None: ...


_SELECT_SYNC_COVERAGE_SQL = (
    "SELECT status, last_synced_at, history_depth_complete FROM synced_dialogs WHERE dialog_id = ?"
)
_GET_DIALOG_TOP_REACTIONS_SQL = (
    "SELECT emoji, SUM(count) AS cnt "
    "FROM message_reactions WHERE dialog_id = ? "
    "GROUP BY emoji ORDER BY cnt DESC, emoji ASC LIMIT ?"
)
_GET_DIALOG_TOP_MENTIONS_SQL = (
    "SELECT value, COUNT(*) AS cnt "
    "FROM message_entities WHERE dialog_id = ? AND type = 'mention' "
    "GROUP BY value ORDER BY cnt DESC, value ASC LIMIT ?"
)
_GET_DIALOG_TOP_HASHTAGS_SQL = (
    "SELECT value, COUNT(*) AS cnt "
    "FROM message_entities WHERE dialog_id = ? AND type = 'hashtag' "
    "GROUP BY value ORDER BY cnt DESC, value ASC LIMIT ?"
)
_GET_DIALOG_TOP_FORWARDS_SQL = (
    "SELECT fwd_from_peer_id, fwd_from_name, COUNT(*) AS cnt "
    "FROM message_forwards WHERE dialog_id = ? "
    "GROUP BY fwd_from_peer_id, fwd_from_name "
    "ORDER BY cnt DESC, fwd_from_name ASC LIMIT ?"
)


@dataclass(frozen=True)
class DaemonActivityStatsDeps:
    """Dependency container for activity/statistics orchestration."""

    conn: sqlite3.Connection
    resolve_dialog_id: Callable[[DialogSelector], Awaitable[int | dict]]
    logger: _LoggerLike
    sync_db_path: Path | None = None


@dataclass(frozen=True, slots=True)
class _DialogStatsRequest:
    selector: DialogSelector
    limit: int


@dataclass(frozen=True, slots=True)
class _RecentActivityRequest:
    since_hours: int
    limit: int
    dialog_kinds: list[str]
    sent_after: str | None
    sent_before: str | None
    text_query: str | None
    sent_after_ts: int | None
    sent_before_ts: int | None
    since_ts: int
    query_params: list[object]
    typed_activity_filter_sql: str
    kinded_activity_filter_sql: str
    context: int | None
    include_replies_outside_window: bool


@dataclass(frozen=True, slots=True)
class _RecentActivityQueryParts:
    since_ts: int
    sent_after_ts: int | None
    sent_before_ts: int | None
    normalized_text_query: str | None
    dialog_kinds: list[str]
    limit: int


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(cast(int | str, value))
    except TypeError, ValueError:
        return default


def _runtime_history_segments(cursor: sqlite3.Cursor, live_start: int | None) -> list[dict[str, object]]:
    rows = cast(
        list[tuple[str, str]],
        cursor.execute(
            "SELECT key,value FROM daemon_state WHERE key IN "
            "('runtime_observations_legacy_started_at_ms','runtime_observations_legacy_ended_at_ms')"
        ).fetchall(),
    )
    values: dict[str, str] = dict(rows)
    segments: list[dict[str, object]] = []
    if values.get("runtime_observations_legacy_started_at_ms") and values.get(
        "runtime_observations_legacy_ended_at_ms"
    ):
        segments.append(
            {
                "kind": "legacy",
                "started_at_ms": int(values["runtime_observations_legacy_started_at_ms"]),
                "ended_at_ms": int(values["runtime_observations_legacy_ended_at_ms"]),
            }
        )
    if live_start is not None:
        segments.append({"kind": "live", "started_at_ms": live_start, "ended_at_ms": None})
    return segments


def _query_usage_stats(cursor: sqlite3.Cursor, since: int) -> dict[str, object]:
    tool_dist = dict(
        cursor.execute(
            "SELECT tool_name, COUNT(*) FROM runtime_observations "
            "WHERE kind = 'mcp.call' AND observed_at_ms >= ? GROUP BY tool_name ORDER BY COUNT(*) DESC",
            (since * 1000,),
        ).fetchall()
    )
    capability_dist = dict(
        cursor.execute(
            "SELECT COALESCE(tool_capability,tool_name),COUNT(*) FROM runtime_observations "
            "WHERE kind='mcp.call' AND observed_at_ms>=? "
            "GROUP BY COALESCE(tool_capability,tool_name) ORDER BY COUNT(*) DESC",
            (since * 1000,),
        ).fetchall()
    )
    contract_dist = dict(
        cursor.execute(
            "SELECT COALESCE(tool_capability,tool_name)||':v'||COALESCE(contract_version,0),COUNT(*) "
            "FROM runtime_observations WHERE kind='mcp.call' AND observed_at_ms>=? "
            "GROUP BY COALESCE(tool_capability,tool_name),COALESCE(contract_version,0) ORDER BY COUNT(*) DESC",
            (since * 1000,),
        ).fetchall()
    )
    error_dist = dict(
        cursor.execute(
            "SELECT COALESCE(NULLIF(reason_code, ''), error_type), COUNT(*) FROM runtime_observations "
            "WHERE kind = 'mcp.call' AND observed_at_ms >= ? "
            "AND (NULLIF(reason_code, '') IS NOT NULL OR error_type IS NOT NULL) "
            "GROUP BY COALESCE(NULLIF(reason_code, ''), error_type) ORDER BY COUNT(*) DESC",
            (since * 1000,),
        ).fetchall()
    )

    def _scalar(sql: str, params: tuple[object, ...] = (since,), default: int = 0) -> int:
        row = cast(tuple[object] | None, cursor.execute(sql, params).fetchone())
        return default if row is None or row[0] is None else int(cast(int | str, row[0]))

    max_depth = _scalar(
        "SELECT MAX(page_depth) FROM runtime_observations WHERE kind = 'mcp.call' AND observed_at_ms >= ?",
        (since * 1000,),
    )
    filter_count = _scalar(
        "SELECT COUNT(*) FROM runtime_observations WHERE kind = 'mcp.call' AND observed_at_ms >= ? AND has_filter = 1",
        (since * 1000,),
    )
    total_calls = _scalar(
        "SELECT COUNT(*) FROM runtime_observations WHERE kind = 'mcp.call' AND observed_at_ms >= ?",
        (since * 1000,),
    )

    latencies = cast(
        list[tuple[int]],
        cursor.execute(
            "SELECT duration_ms FROM runtime_observations WHERE kind = 'mcp.call' AND observed_at_ms >= ? ORDER BY duration_ms",
            (since * 1000,),
        ).fetchall(),
    )

    latency_median_ms = 0
    latency_p95_ms = 0
    if latencies:
        latency_values_ms = [lat[0] for lat in latencies]
        latency_median_ms = latency_values_ms[len(latency_values_ms) // 2]
        p95_idx = int(len(latency_values_ms) * 0.95)
        latency_p95_ms = latency_values_ms[p95_idx] if p95_idx < len(latency_values_ms) else latency_values_ms[-1]

    boundary_row = cast(
        tuple[str | None] | None,
        cursor.execute(
            "SELECT value FROM daemon_state WHERE key = 'runtime_observations_history_started_at_ms'"
        ).fetchone(),
    )
    truncation_row = cast(
        tuple[str | None] | None,
        cursor.execute(
            "SELECT value FROM daemon_state WHERE key = 'runtime_observations_last_cap_truncation_ms'"
        ).fetchone(),
    )
    live_start = int(boundary_row[0]) if boundary_row and boundary_row[0] is not None else None
    return {
        "tool_distribution": tool_dist,
        "capability_distribution": capability_dist,
        "contract_distribution": contract_dist,
        "error_distribution": error_dist,
        "max_page_depth": max_depth,
        "total_calls": total_calls,
        "filter_count": filter_count,
        "latency_median_ms": latency_median_ms,
        "latency_p95_ms": latency_p95_ms,
        "history_started_at_ms": int(boundary_row[0]) if boundary_row and boundary_row[0] is not None else None,
        "last_cap_truncation_ms": int(truncation_row[0]) if truncation_row and truncation_row[0] is not None else None,
        "history_segments": _runtime_history_segments(cursor, live_start),
    }


def _parse_recent_activity_time_bound(value: object) -> float | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    try:
        if value.endswith("Z"):
            parsed = datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
        else:
            parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _recent_activity_time_error(field: str) -> dict[str, object]:
    return {"ok": False, "error": "invalid_time_bound", "message": f"{field} is invalid"}


def _recent_activity_text_query(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized or None


def _activity_time_bounds(
    sent_after: object, sent_before: object
) -> tuple[int | None, int | None, dict[str, object] | None]:
    sent_after_ts = _parse_recent_activity_time_bound(sent_after)
    if sent_after is not None and sent_after_ts is None:
        return None, None, _recent_activity_time_error("sent_after")
    sent_before_ts = _parse_recent_activity_time_bound(sent_before)
    if sent_before is not None and sent_before_ts is None:
        return None, None, _recent_activity_time_error("sent_before")
    if sent_after_ts is not None and sent_before_ts is not None and sent_after_ts > sent_before_ts:
        return (
            None,
            None,
            {"ok": False, "error": "invalid_time_bound", "message": "sent_after must be no later than sent_before"},
        )
    return (
        math.ceil(sent_after_ts) if sent_after_ts is not None else None,
        math.floor(sent_before_ts) if sent_before_ts is not None else None,
        None,
    )


def _parse_recent_activity_bounds(
    req: Mapping[str, object],
) -> tuple[int | None, int | None, str | None, dict[str, object] | None]:
    sent_after_ts, sent_before_ts, error = _activity_time_bounds(req.get("sent_after"), req.get("sent_before"))
    if error is not None:
        return None, None, None, error
    text_query = req.get("text_query")
    if text_query is not None and not isinstance(text_query, str):
        return None, None, None, {"ok": False, "error": "invalid_text_query", "message": "text_query must be a string"}
    return (
        sent_after_ts,
        sent_before_ts,
        _recent_activity_text_query(text_query),
        None,
    )


def _parse_recent_activity_limits(
    req: Mapping[str, object],
) -> tuple[int | None, int | None, list[str] | None, dict[str, object] | None]:
    since_hours = _clamp(_coerce_int(req.get("since_hours", 168), 168), 1, 8760)
    limit = _clamp(_coerce_int(req.get("limit", 500), 500), 1, 2000)

    try:
        dialog_kinds = normalize_activity_dialog_kinds(req.get("dialog_kinds"))
    except ValueError as error:
        return (
            None,
            None,
            None,
            {
                "ok": False,
                "error": "invalid_dialog_kinds",
                "message": str(error),
            },
        )
    return since_hours, limit, dialog_kinds, None


def _recent_activity_query_parts(request: _RecentActivityQueryParts) -> tuple[str, str, list[object]]:
    typed_activity_filters = ["m.out = 1", "m.is_service = 0", "m.is_deleted = 0", "m.sent_at >= ?"]
    kinded_activity_filters: list[str] = []
    query_params: list[object] = [request.since_ts]
    if request.sent_after_ts is not None:
        typed_activity_filters.append("m.sent_at >= ?")
        query_params.append(request.sent_after_ts)
    if request.sent_before_ts is not None:
        typed_activity_filters.append("m.sent_at <= ?")
        query_params.append(request.sent_before_ts)
    if request.normalized_text_query is not None:
        typed_activity_filters.append("instr(activity_lower(COALESCE(m.text, '')), ?) > 0")
        query_params.append(request.normalized_text_query)
    if request.dialog_kinds != ["all"]:
        dialog_kind_placeholders = ",".join("?" for _ in request.dialog_kinds)
        kinded_activity_filters.append(f"dialog_kind IN ({dialog_kind_placeholders})")
    return " AND ".join(typed_activity_filters), " AND ".join(kinded_activity_filters), query_params


_MAX_ACTIVITY_CONTEXT = 20
_ACTIVITY_CONTEXT_LIMIT = 500
_ACTIVITY_CONTEXT_COLUMNS = (
    "dialog_id, message_id, sent_at, text, "
    "COALESCE(sender_id, CASE WHEN dialog_id > 0 AND out = 0 THEN dialog_id END), sender_first_name, out"
)


def _parse_activity_context(req: Mapping[str, object]) -> tuple[int | None, bool, dict | None]:
    context = req.get("context")
    outside = req.get("include_replies_outside_window", False)
    if context is not None and (type(context) is not int or not 0 <= context <= _MAX_ACTIVITY_CONTEXT):
        return (
            None,
            False,
            {"ok": False, "error": "invalid_context", "message": "context must be an integer from 0 to 20"},
        )
    if type(outside) is not bool:
        return (
            None,
            False,
            {
                "ok": False,
                "error": "invalid_context",
                "message": "include_replies_outside_window must be a boolean",
            },
        )
    return cast(int | None, context), cast(bool, outside), None


def _activity_since_timestamp(req: Mapping[str, object], since_hours: int) -> int:
    if "since_hours" not in req and (req.get("sent_after") is not None or req.get("sent_before") is not None):
        return -(2**63)
    return int(time.time()) - since_hours * 3600


def _build_recent_activity_request(req: Mapping[str, object]) -> tuple[_RecentActivityRequest | None, dict | None]:
    context, outside, error = _parse_activity_context(req)
    if error is not None:
        return None, error
    since_hours, limit, dialog_kinds, error = _parse_recent_activity_limits(req)
    if error is not None:
        return None, error
    assert since_hours is not None
    assert limit is not None
    assert dialog_kinds is not None
    sent_after_ts, sent_before_ts, normalized_text_query, error = _parse_recent_activity_bounds(req)
    if error is not None:
        return None, error
    sent_after_raw = req.get("sent_after")
    sent_before_raw = req.get("sent_before")

    since_ts = _activity_since_timestamp(req, since_hours)
    typed_activity_filter_sql, kinded_activity_filter_sql, query_params = _recent_activity_query_parts(
        _RecentActivityQueryParts(
            since_ts=since_ts,
            sent_after_ts=sent_after_ts,
            sent_before_ts=sent_before_ts,
            normalized_text_query=normalized_text_query,
            dialog_kinds=dialog_kinds,
            limit=limit,
        )
    )

    return (
        _RecentActivityRequest(
            since_hours=since_hours,
            limit=limit,
            dialog_kinds=dialog_kinds,
            sent_after=sent_after_raw if isinstance(sent_after_raw, str) else None,
            sent_before=sent_before_raw if isinstance(sent_before_raw, str) else None,
            text_query=normalized_text_query,
            sent_after_ts=sent_after_ts,
            sent_before_ts=sent_before_ts,
            since_ts=since_ts,
            query_params=query_params,
            typed_activity_filter_sql=typed_activity_filter_sql,
            kinded_activity_filter_sql=kinded_activity_filter_sql,
            context=cast(int | None, context),
            include_replies_outside_window=cast(bool, outside),
        ),
        None,
    )


def _parse_recent_activity_request(req: Mapping[str, object]) -> tuple[_RecentActivityRequest | None, dict | None]:
    return _build_recent_activity_request(req)


def _where_clause(filters: str) -> str:
    return f"WHERE {filters}" if filters else ""


def _build_recent_activity_rows_query(
    typed_activity_filter_sql: str,
    kinded_activity_filter_sql: str,
    limit: int | None = None,
) -> str:
    limit_clause = "LIMIT ?" if limit is not None else ""
    return (
        "WITH typed_activity AS ("
        "SELECT m.dialog_id AS dialog_id, m.message_id AS message_id, "
        "       m.sent_at AS sent_at, m.text AS text, m.media_kind AS media_kind, m.media_payload AS media_payload, "
        "       CAST(m.dialog_id AS TEXT) AS dialog_name, 'unknown' AS dialog_type, "
        "       MAX(COALESCE(m.reply_count, 0), ("
        "         SELECT COUNT(*) FROM messages replies INDEXED BY idx_messages_reply "
        "         WHERE replies.dialog_id = m.dialog_id "
        "           AND replies.reply_to_msg_id = m.message_id "
        "           AND replies.reply_to_peer_id IS NULL "
        "           AND replies.is_service = 0 AND replies.is_deleted = 0"
        "       )) AS reply_count, "
        "       sd.status AS sync_status "
        "FROM messages m "
        "LEFT JOIN synced_dialogs sd ON sd.dialog_id = m.dialog_id "
        # out=1: authored by the account owner.
        # is_service=0: exclude join/leave/group-created system events
        #   — activity_comments never held these rows, so the read
        #   path must not start surfacing them after unification.
        # is_deleted=0: exclude tombstones for messages the user
        #   deleted — same pre-v15 behavior preservation rationale.
        f"{_where_clause(typed_activity_filter_sql)} "
        "), kinded_activity AS ("
        "SELECT ta.*, "
        "       'unknown' AS dialog_kind "
        "FROM typed_activity ta"
        ") "
        "SELECT * FROM ("
        "SELECT * FROM kinded_activity "
        f"{_where_clause(kinded_activity_filter_sql)} "
        f"ORDER BY sent_at DESC, dialog_id DESC, message_id DESC {limit_clause}) "
        "ORDER BY sent_at ASC, dialog_id ASC, message_id ASC"
    )


def _activity_dialog_kind(dialog_id: int, dialog_type: DialogType, has_topics: bool) -> str:
    if dialog_type in {DialogType.BOT, DialogType.USER, DialogType.FORUM}:
        return dialog_type.value
    if has_topics:
        return DialogType.FORUM.value
    if dialog_type in {DialogType.GROUP, DialogType.SUPERGROUP}:
        return "group"
    if dialog_type is DialogType.CHANNEL:
        return DialogType.CHANNEL.value
    if dialog_type is DialogType.UNKNOWN:
        return "user" if dialog_id > 0 else "group" if dialog_id < 0 else "unknown"
    return "unknown"


def _project_activity_rows(
    rows: Sequence[tuple[object, ...]],
    identities: Mapping[int, DialogIdentity],
    topic_dialogs: set[int],
) -> list[tuple[object, ...]]:
    selected: list[tuple[object, ...]] = []
    for raw_row in rows:
        dialog_id = int(cast(int | str, raw_row[0]))
        identity = identities[dialog_id]
        dialog_type = identity.dialog_type.value
        dialog_kind = _activity_dialog_kind(dialog_id, identity.dialog_type, dialog_id in topic_dialogs)
        row = list(raw_row)
        row[6], row[7], row[10] = identity.display_name, dialog_type, dialog_kind
        selected.append(tuple(row))
    return selected


def _matching_activity_dialog_ids(
    conn: sqlite3.Connection,
    filters: str,
    params: Sequence[object],
) -> list[int]:
    rows = cast(
        list[tuple[object, ...]],
        conn.execute(
            # Discovery order lets SQLite use the recent own-message range index.
            f"SELECT DISTINCT m.dialog_id FROM messages m {_where_clause(filters)} ORDER BY m.sent_at DESC",
            params,
        ).fetchall(),
    )
    return [int(cast(int | str, row[0])) for row in rows]


def _query_activity_rows(
    conn: sqlite3.Connection, request: _RecentActivityRequest
) -> tuple[list[tuple[object, ...]], bool]:
    if request.text_query is not None:
        conn.create_function("activity_lower", 1, str.lower, deterministic=True)
    topic_rows = cast(
        list[tuple[object, ...]],
        conn.execute("SELECT DISTINCT dialog_id FROM topic_metadata").fetchall(),
    )
    topic_dialogs = {int(cast(int | str, row[0])) for row in topic_rows}
    identities: dict[int, DialogIdentity] = {}
    filters = request.typed_activity_filter_sql
    params = list(request.query_params)
    if request.dialog_kinds != ["all"]:
        # Identity selection scales with distinct peers; message rows remain limited in SQL.
        peer_ids = _matching_activity_dialog_ids(conn, filters, request.query_params)
        identities = read_dialog_identities(conn, peer_ids)
        allowed_ids = [
            dialog_id
            for dialog_id in peer_ids
            if _activity_dialog_kind(
                dialog_id,
                identities[dialog_id].dialog_type,
                dialog_id in topic_dialogs,
            )
            in request.dialog_kinds
        ]
        if not allowed_ids:
            return [], False
        filters += " AND m.dialog_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))"
        params.append(json.dumps(allowed_ids))

    params.append(request.limit + 1)
    rows = cast(
        list[tuple[object, ...]],
        conn.execute(
            _build_recent_activity_rows_query(filters, "", request.limit),
            params,
        ).fetchall(),
    )
    has_more = len(rows) > request.limit
    if has_more:
        rows = rows[1:]
    if request.dialog_kinds == ["all"]:
        identities = read_dialog_identities(conn, (int(cast(int | str, row[0])) for row in rows))
    return _project_activity_rows(rows, identities, topic_dialogs), has_more


def _activity_text_links(
    conn: sqlite3.Connection,
    rows: Sequence[tuple[object, ...]],
) -> dict[tuple[int, int], list[tuple[int, int, str]]]:
    keys = [(int(cast(int | str, row[0])), int(cast(int | str, row[1]))) for row in rows]
    return fetch_text_links_by_message(conn, keys)


def _activity_reactions_by_message(
    conn: sqlite3.Connection,
    rows: Sequence[tuple[object, ...]],
) -> dict[tuple[int, int], list[dict]]:
    keys = [(int(cast(int | str, row[0])), int(cast(int | str, row[1]))) for row in rows]
    return {
        key: [{"emoji": emoji, "count": count} for emoji, count in counts]
        for key, counts in fetch_reaction_counts_by_message(conn, keys).items()
    }


_ActivityContextRow = tuple[int, int, int | None, str | None, int | None, str | None, int]
_ActivityNeighborRow = tuple[int, int, int, str | None, int | None, str | None, int, int | None]


def _activity_neighbors(  # noqa: PLR0913, PLR0917
    conn: sqlite3.Connection,
    dialog_id: int,
    sent_at: int,
    message_id: int,
    topic: int | None,
    lower: int,
    upper: int,
    count: int,
) -> tuple[list[tuple[_ActivityContextRow, str]], bool]:
    candidates: list[tuple[_ActivityContextRow, str]] = []
    truncated = False
    columns = _ACTIVITY_CONTEXT_COLUMNS
    for relation, operator, order in (("before", "<", "DESC"), ("after", ">", "ASC")):
        neighbors = cast(
            list[_ActivityNeighborRow],
            conn.execute(
                f"SELECT {columns}, forum_topic_id FROM messages WHERE dialog_id = ? AND is_deleted = 0 "
                f"AND is_service = 0 AND sent_at >= ? AND sent_at <= ? AND (sent_at, message_id) {operator} (?, ?) "
                f"ORDER BY sent_at {order}, message_id {order} LIMIT {_ACTIVITY_CONTEXT_LIMIT + 1}",
                (dialog_id, lower, upper, sent_at, message_id),
            ).fetchall(),
        )
        matching = [row[:-1] for row in neighbors[:_ACTIVITY_CONTEXT_LIMIT] if row[-1] == topic]
        candidates.extend((row, relation) for row in matching[:count])
        if len(neighbors) > _ACTIVITY_CONTEXT_LIMIT and len(matching) < count:
            truncated = True
    return candidates, truncated


def _activity_direct_context(  # noqa: PLR0913, PLR0917
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    parent: int | None,
    parent_peer: int | None,
    request: _RecentActivityRequest,
    lower: int,
    upper: int,
    remaining: int,
) -> list[tuple[_ActivityContextRow, str]]:
    common = "dialog_id = ? AND is_deleted = 0 AND is_service = 0"
    direct_time = "" if request.include_replies_outside_window else " AND sent_at >= ? AND sent_at <= ?"
    bounds: tuple[object, ...] = () if request.include_replies_outside_window else (lower, upper)
    columns = _ACTIVITY_CONTEXT_COLUMNS
    candidates: list[tuple[_ActivityContextRow, str]] = []
    if parent is not None and parent_peer is None:
        parent_rows = cast(
            list[_ActivityContextRow],
            conn.execute(
                f"SELECT {columns} FROM messages WHERE {common} AND message_id = ?{direct_time}",
                (dialog_id, parent, *bounds),
            ).fetchall(),
        )
        candidates.extend((row, "parent") for row in parent_rows)
        if not parent_rows and request.include_replies_outside_window:
            candidates.append(((dialog_id, parent, None, None, None, None, 0), "parent"))
    replies = cast(
        list[_ActivityContextRow],
        conn.execute(
            f"SELECT {columns} FROM messages WHERE {common} AND reply_to_msg_id = ? "
            f"AND reply_to_peer_id IS NULL AND out = 0 AND (sender_id IS NOT NULL OR dialog_id > 0){direct_time} "
            "ORDER BY sent_at, message_id LIMIT ?",
            (dialog_id, message_id, *bounds, remaining + 1),
        ).fetchall(),
    )
    candidates.extend((row, "reply") for row in replies)
    return candidates


def _activity_context_for_comment(
    conn: sqlite3.Connection,
    comment: dict[str, object],
    request: _RecentActivityRequest,
    remaining: int,
) -> tuple[list[dict[str, object]], int, bool]:
    dialog_id, message_id = cast(int, comment["dialog_id"]), cast(int, comment["message_id"])
    root = cast(
        tuple[int, int | None, int | None, int | None] | None,
        conn.execute(
            "SELECT sent_at, reply_to_msg_id, reply_to_peer_id, forum_topic_id FROM messages "
            "WHERE dialog_id = ? AND message_id = ?",
            (dialog_id, message_id),
        ).fetchone(),
    )
    assert root is not None
    sent_at, parent, parent_peer, topic = root
    lower = max(request.since_ts, request.sent_after_ts if request.sent_after_ts is not None else request.since_ts)
    upper = request.sent_before_ts if request.sent_before_ts is not None else 2**63 - 1
    candidates = _activity_direct_context(
        conn, dialog_id, message_id, parent, parent_peer, request, lower, upper, remaining
    )
    truncated = False
    if request.context:
        neighbors, truncated = _activity_neighbors(
            conn, dialog_id, sent_at, message_id, topic, lower, upper, request.context
        )
        candidates.extend(neighbors)
    return _limit_activity_context(candidates, remaining, truncated)


def _add_activity_context(
    conn: sqlite3.Connection, comments: list[dict[str, object]], request: _RecentActivityRequest
) -> None:
    remaining = _ACTIVITY_CONTEXT_LIMIT
    for comment in comments:
        if remaining:
            context, remaining, truncated = _activity_context_for_comment(conn, comment, request, remaining)
        else:
            context, truncated = [], True
        comment["context"] = context
        comment["context_truncated"] = truncated


def _limit_activity_context(
    candidates: list[tuple[_ActivityContextRow, str]], remaining: int, truncated: bool
) -> tuple[list[dict[str, object]], int, bool]:
    found: dict[int, dict[str, object]] = {}
    for row, relation in candidates:
        key = int(row[1])
        if key in found:
            cast(list[str], found[key]["relations"]).append(relation)
        elif remaining:
            found[key] = dict(
                zip(
                    ("dialog_id", "message_id", "sent_at", "text", "sender_id", "sender_name", "out"),
                    row,
                    strict=True,
                )
            )
            found[key]["out"] = bool(found[key]["out"]) if row[2] is not None else None
            found[key]["available"] = row[2] is not None
            found[key]["relations"] = [relation]
            remaining -= 1
        else:
            truncated = True
    context = sorted(
        found.values(), key=lambda item: (cast(int | None, item["sent_at"]) or 0, cast(int, item["message_id"]))
    )
    return context, remaining, truncated


def _project_activity_comments(
    rows: Sequence[tuple[object, ...]],
    links_by_msg: dict[tuple[int, int], list[tuple[int, int, str]]],
    reactions_by_msg: dict[tuple[int, int], list[dict]],
) -> list[dict[str, object]]:
    comments: list[dict[str, object]] = []
    for row in rows:
        dialog_id = int(cast(int | str, row[0]))
        message_id = int(cast(int | str, row[1]))
        fact = decode_media_fact(row[4], row[5])
        content = project_message_content(
            MessageSnapshot(
                text=cast(str | None, row[3]),
                media_kind=cast(str | None, row[4]),
                media_payload=cast(str | None, row[5]),
                text_links=tuple(links_by_msg.get((dialog_id, message_id), [])),
            )
        )
        comments.append(
            {
                "dialog_id": dialog_id,
                "message_id": message_id,
                "sent_at": int(cast(int | str, row[2])),
                "text": content.text,
                "media_description": content.media_description,
                "media_kind": content.media_kind,
                "media_payload": None if fact is None else fact.payload,
                "dialog_name": row[6] or str(row[0]),
                "dialog_type": row[7],
                "dialog_category": row[10],
                "reply_count": int(cast(int | str, row[8])),
                "history_sync_state": history_sync_state(cast(str | None, row[9])),
                "reactions": reactions_by_msg.get((dialog_id, message_id), []),
            }
        )
    return comments


def _add_activity_forwards(conn: sqlite3.Connection, comments: list[dict[str, object]]) -> None:
    keys = [(cast(int, comment["dialog_id"]), cast(int, comment["message_id"])) for comment in comments]
    sources = fetch_forward_sources_by_message(conn, keys)
    for key, comment in zip(keys, comments, strict=True):
        if key in sources:
            comment["forward"] = {"from_name": sources[key]}


class DaemonActivityStatsService:
    """Activity and stats orchestration for daemon-side query handling."""

    def __init__(self, deps: DaemonActivityStatsDeps) -> None:
        self._deps = deps

    async def get_usage_stats(self, req: Mapping[str, object]) -> dict[str, object]:
        since = _coerce_int(req.get("since", int(time.time()) - 30 * 86400), int(time.time()) - 30 * 86400)
        try:
            db_path = self._deps.sync_db_path
            if db_path is not None:
                stats = await asyncio.to_thread(self._usage_stats_from_reader, db_path, since)
            else:
                stats = _query_usage_stats(self._deps.conn.cursor(), since)
            return {"ok": True, "data": stats}
        except Exception as exc:
            self._deps.logger.exception("get_usage_stats failed: %s", exc)
            return {"ok": False, "error": "internal", "message": "internal error"}

    @staticmethod
    def _usage_stats_from_reader(db_path: Path, since: int) -> dict[str, object]:
        conn = open_sync_db_reader(db_path)
        try:
            conn.execute("BEGIN")
            return _query_usage_stats(conn.cursor(), since)
        finally:
            conn.close()

    async def get_dialog_stats(self, req: Mapping[str, object]) -> dict[str, object]:
        try:
            request = _DialogStatsRequest(
                selector=required_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog")),
                limit=_clamp(_coerce_int(req.get("limit", 5), 5), 1, 20),
            )
        except DialogSelectorError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}

        resolved = await self._deps.resolve_dialog_id(request.selector)
        if isinstance(resolved, dict):
            return resolved
        dialog_id = resolved
        directory_coverage = cast(DialogDirectoryCoverage | None, getattr(resolved, "coverage", None))
        row = cast(
            tuple[str, int | None, int] | None,
            self._deps.conn.execute(_SELECT_SYNC_COVERAGE_SQL, (dialog_id,)).fetchone(),
        )
        status, last_synced_at, depth_complete = row if row is not None else (None, None, 0)
        coverage = local_history_coverage(status, last_synced_at, bool(depth_complete))

        reactions = [
            {"emoji": r[0], "count": int(cast(int | str, r[1]))}
            for r in cast(
                list[tuple[object, object]],
                self._deps.conn.execute(_GET_DIALOG_TOP_REACTIONS_SQL, (dialog_id, request.limit)).fetchall(),
            )
        ]
        mentions = [
            {"value": r[0], "count": int(cast(int | str, r[1]))}
            for r in cast(
                list[tuple[object, object]],
                self._deps.conn.execute(_GET_DIALOG_TOP_MENTIONS_SQL, (dialog_id, request.limit)).fetchall(),
            )
        ]
        hashtags = [
            {"value": r[0], "count": int(cast(int | str, r[1]))}
            for r in cast(
                list[tuple[object, object]],
                self._deps.conn.execute(_GET_DIALOG_TOP_HASHTAGS_SQL, (dialog_id, request.limit)).fetchall(),
            )
        ]
        forwards = [
            {"peer_id": r[0], "name": r[1], "count": int(cast(int | str, r[2]))}
            for r in cast(
                list[tuple[object, object, object]],
                self._deps.conn.execute(_GET_DIALOG_TOP_FORWARDS_SQL, (dialog_id, request.limit)).fetchall(),
            )
        ]
        data: dict[str, object] = {
            "dialog_id": dialog_id,
            "history_sync_state": history_sync_state(status),
            "coverage": coverage.state,
            "observation_horizon_at": coverage.observation_horizon_at,
            "top_reactions": reactions,
            "top_mentions": mentions,
            "top_hashtags": hashtags,
            "top_forwards": forwards,
        }
        if directory_coverage is not None:
            data["directory_coverage"] = directory_coverage.to_wire()
        return {
            "ok": True,
            "data": data,
        }

    async def get_my_recent_activity(self, req: Mapping[str, object]) -> dict[str, object]:
        parsed, error = _parse_recent_activity_request(req)
        if error is not None or parsed is None:
            return error or {"ok": False, "error": "internal", "message": "internal error"}

        db_path = self._deps.sync_db_path
        if db_path is not None:
            return await asyncio.to_thread(self._recent_activity_from_reader, db_path, parsed)
        return self._recent_activity_sync(self._deps.conn, parsed)

    def _recent_activity_from_reader(self, db_path: Path, request: _RecentActivityRequest) -> dict[str, object]:
        conn = open_sync_db_reader(db_path)
        try:
            conn.execute("BEGIN")
            return self._recent_activity_sync(conn, request)
        finally:
            conn.close()

    @staticmethod
    def _recent_activity_sync(conn: sqlite3.Connection, parsed: _RecentActivityRequest) -> dict[str, object]:
        rows, has_more = _query_activity_rows(conn, parsed)

        links_by_msg = _activity_text_links(conn, rows)

        reactions_by_msg = _activity_reactions_by_message(conn, rows)

        comments = _project_activity_comments(rows, links_by_msg, reactions_by_msg)
        _add_activity_forwards(conn, comments)
        if parsed.context is not None or parsed.include_replies_outside_window:
            _add_activity_context(conn, comments, parsed)

        return {
            "ok": True,
            "data": {
                "comments": comments,
                "dialog_kinds": parsed.dialog_kinds,
                "sent_after": parsed.sent_after,
                "sent_before": parsed.sent_before,
                "text_query": parsed.text_query,
                "has_more_local_matches": has_more,
            },
        }
