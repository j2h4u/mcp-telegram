"""SQLite read queries for dialogs, sync status, and read-only alerts."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, NotRequired, Protocol, TypedDict, cast

from ..alert_policy import incoming_human_dm_sql
from ..message_contracts import FORWARD_SOURCE_NAME_SQL
from ..models import DialogType, ReadMessage, ReadState
from ..sync_read_model import LocalHistoryCoverage, compute_sync_coverage, history_sync_state, local_history_coverage
from ..unread_rule import has_unread_activity_sql

_SELECT_SYNC_STATUS_SQL = "SELECT status FROM synced_dialogs WHERE dialog_id = ?"
_MESSAGE_SENT_AT_SQL = "SELECT sent_at FROM messages WHERE dialog_id = ? AND message_id = ?"
_MESSAGE_CONTEXT_ANCHOR_SQL = "SELECT sent_at, is_deleted FROM messages WHERE dialog_id = ? AND message_id = ?"


class _AccessMetadata(TypedDict):
    dialog_access: str
    history_sync_state: str
    coverage: str
    observation_horizon_at: int | None
    verified_from_at: int | None
    last_synced_at: int | None
    history_depth_complete: bool
    last_event_at: int | None
    last_delta_checked_at: int | None
    access_lost_at: NotRequired[int | None]
    sync_coverage_pct: NotRequired[int | None]
    archived_message_count: NotRequired[int]


class _ListMessagesDbRequest(Protocol):
    @property
    def dialog_id(self) -> int: ...

    @property
    def limit(self) -> int: ...

    @property
    def self_id(self) -> int | None: ...

    @property
    def direction(self) -> str: ...

    @property
    def anchor_msg_id(self) -> int | None: ...

    @property
    def anchor_sent_at(self) -> int | None: ...

    @property
    def sender_id(self) -> int | None: ...

    @property
    def sender_name(self) -> str | None: ...

    @property
    def topic_id(self) -> int | None: ...

    @property
    def unread_after_id(self) -> int | None: ...

    @property
    def since_utc(self) -> int | None: ...

    @property
    def until_utc(self) -> int | None: ...


class _QueryLogger(Protocol):
    def debug(self, msg: str, *args: object, **kwargs: object) -> None: ...


_SNAPSHOT_STALE_THRESHOLD_S = 12 * 3600


def _compute_snapshot_age_h(max_snapshot_at: int | None, now: int) -> int | None:
    """Return integer hours since the freshest snapshot, or None when fresh/unknown."""
    if max_snapshot_at is None:
        return None
    age_s = now - int(max_snapshot_at)
    if age_s > _SNAPSHOT_STALE_THRESHOLD_S:
        return age_s // 3600
    return None


def count_dialog_rows(conn: sqlite3.Connection) -> int:
    row = cast(tuple[object] | None, conn.execute("SELECT COUNT(*) FROM dialogs").fetchone())
    return 0 if row is None or row[0] is None else int(cast(int | str, row[0]))


def read_topic_attribution_receipt(conn: sqlite3.Connection, dialog_id: int) -> dict[str, object]:
    """Read the local projection receipt without inferring history completeness."""
    row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT topic_attribution_version, topic_attribution_state, "
            "topic_attribution_observed_at, topic_attribution_completed_at, "
            "(SELECT COUNT(*) FROM messages WHERE dialog_id = ? AND is_deleted = 0 AND forum_topic_id IS NULL) "
            "FROM synced_dialogs WHERE dialog_id = ?",
            (dialog_id, dialog_id),
        ).fetchone(),
    )
    if row is None:
        count = cast(
            tuple[int],
            conn.execute(
                "SELECT COUNT(*) FROM messages WHERE dialog_id = ? AND is_deleted = 0 AND forum_topic_id IS NULL",
                (dialog_id,),
            ).fetchone(),
        )[0]
        return {
            "version": 0,
            "state": "unknown",
            "observed_at": None,
            "completed_at": None,
            "unassigned_message_count": count,
        }
    values = row
    return {
        "version": int(cast(int | str, values[0] or 0)),
        "state": str(values[1] or "unknown"),
        "observed_at": values[2],
        "completed_at": values[3],
        "unassigned_message_count": int(cast(int | str, values[4] or 0)),
    }


def read_daemon_state_value(conn: sqlite3.Connection, key: str) -> str | None:
    row = cast(tuple[object] | None, conn.execute("SELECT value FROM daemon_state WHERE key = ?", (key,)).fetchone())
    return None if row is None or row[0] is None else str(row[0])


def read_daemon_state_int(conn: sqlite3.Connection, key: str) -> int | None:
    value = read_daemon_state_value(conn, key)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def message_sent_at(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> int | None:
    """Return a local history cursor's timestamp when the message remains projected."""
    row = cast(tuple[object] | None, conn.execute(_MESSAGE_SENT_AT_SQL, (dialog_id, message_id)).fetchone())
    return None if row is None or row[0] is None else int(cast(int | str, row[0]))


def read_context_anchor(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> tuple[int, int] | None:
    """Read an anchor's timestamp and deletion flag without filtering either away."""
    return cast(
        tuple[int, int] | None,
        conn.execute(_MESSAGE_CONTEXT_ANCHOR_SQL, (dialog_id, message_id)).fetchone(),
    )


def last_retained_message_key(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """Capture the upper key of the currently retained message archive."""
    return cast(
        tuple[int, int] | None,
        conn.execute(
            "SELECT dialog_id,message_id FROM messages ORDER BY dialog_id DESC,message_id DESC LIMIT 1"
        ).fetchone(),
    )


def read_retained_message_action_page(
    conn: sqlite3.Connection, *, after: tuple[int, int] | None, through: tuple[int, int], limit: int
) -> list[tuple[int, int, int, str | None, int | None, int, int | None, int]]:
    """Read one bounded keyset page, including nonservice and deleted records."""
    lower_bound = " AND (dialog_id,message_id) > (?,?)" if after is not None else ""
    parameters = (*through, *(after or ()), min(limit, 32))
    return cast(
        list[tuple[int, int, int, str | None, int | None, int, int | None, int]],
        conn.execute(
            "SELECT dialog_id,message_id,is_service,service_action,sender_id,sent_at,edit_date,is_deleted FROM messages "
            "WHERE (dialog_id,message_id) <= (?,?)" + lower_bound + " ORDER BY dialog_id,message_id LIMIT ?",
            parameters,
        ).fetchall(),
    )


# A completed recent window is gap-free from its oldest message to its head. Consecutive
# channel message ids extend it past the head; ids of legacy groups are account-wide and
# cannot. The listing proves "nothing newer" only while its top message is still the one
# stored in dialogs, which the equal snapshot time shows.
# shortcut: scans every retained id after the head, advance the head if that gets slow.
_RECENT_HISTORY_COVERAGE_SQL = """
WITH window AS (
    SELECT w.dialog_id, w.oldest_at, w.head, d.top_message_id,
           CASE WHEN l.state = 'returned' AND l.observed_at = d.snapshot_at THEN l.observed_at END AS listed_at,
           CASE WHEN w.dialog_id > -1000000000000 THEN w.head ELSE COALESCE((
               SELECT MAX(message_id) FROM (
                   SELECT message_id, ROW_NUMBER() OVER (ORDER BY message_id) AS position
                   FROM messages WHERE dialog_id = w.dialog_id AND message_id > w.head
               ) WHERE message_id = w.head + position
           ), w.head) END AS tip
    FROM recent_history_windows w
    JOIN dialog_directory_state s ON s.singleton = 1 AND s.account_id = w.account_id
    JOIN dialogs d ON d.dialog_id = w.dialog_id
    LEFT JOIN dialog_listing_observations l ON l.account_id = w.account_id AND l.dialog_id = w.dialog_id
    WHERE w.dialog_id = ? AND w.complete = 1 AND w.head IS NOT NULL AND w.oldest_at IS NOT NULL
)
SELECT window.oldest_at + 1,
       CASE WHEN window.tip >= window.top_message_id AND window.listed_at > m.sent_at
            THEN window.listed_at ELSE m.sent_at END
FROM window JOIN messages m ON m.dialog_id = window.dialog_id AND m.message_id = window.tip
"""


def _dialog_coverage(
    conn: sqlite3.Connection, dialog_id: int, full_history: LocalHistoryCoverage
) -> LocalHistoryCoverage:
    """Fall back to the interval a completed recent window proves to have no gaps."""
    if full_history.observation_horizon_at is not None:
        return full_history
    row = cast(tuple[int, int] | None, conn.execute(_RECENT_HISTORY_COVERAGE_SQL, (dialog_id,)).fetchone())
    return full_history if row is None else LocalHistoryCoverage("partial", row[1], row[0])


def _history_coverage(metadata: Mapping[str, object]) -> LocalHistoryCoverage:
    """Rebuild the coverage carried by ``_build_access_metadata`` fields."""
    return LocalHistoryCoverage(
        cast(Literal["complete_as_of", "partial", "unknown"], metadata["coverage"]),
        cast(int | None, metadata["observation_horizon_at"]),
        cast(int | None, metadata["verified_from_at"]),
    )


def _build_access_metadata(
    conn: sqlite3.Connection,
    dialog_id: int,
    status: str | None,
) -> _AccessMetadata:
    """Build consistent access metadata for list_messages and search_messages."""
    row = cast(
        tuple[int | None, int | None, int | None, int, int] | None,
        conn.execute(
            "SELECT last_synced_at, last_event_at, last_delta_checked_at, history_depth_complete, "
            "CASE WHEN status = 'own_only' THEN EXISTS "
            "(SELECT 1 FROM messages WHERE dialog_id = synced_dialogs.dialog_id AND out = 0 AND is_deleted = 0) "
            "ELSE 0 END FROM synced_dialogs WHERE dialog_id = ?",
            (dialog_id,),
        ).fetchone(),
    )
    last_synced_at, last_event_at, last_delta_checked_at, depth_complete, has_incoming = (
        row if row is not None else (None, None, None, 0, 0)
    )
    coverage = _dialog_coverage(conn, dialog_id, local_history_coverage(status, last_synced_at, bool(depth_complete)))
    meta: _AccessMetadata = {
        "dialog_access": "archived" if status == "access_lost" else "unknown",
        "history_sync_state": "fragment_only" if has_incoming else history_sync_state(status),
        "coverage": coverage.state,
        "observation_horizon_at": coverage.observation_horizon_at,
        "verified_from_at": coverage.verified_from_at,
        "last_synced_at": last_synced_at,
        "history_depth_complete": bool(depth_complete),
        "last_event_at": last_event_at,
        "last_delta_checked_at": last_delta_checked_at,
    }

    if status == "access_lost":
        access_row = cast(
            tuple[str | None, int | None, int | None, int | None, int | None] | None,
            conn.execute(_SELECT_DIALOG_ACCESS_META_SQL, (dialog_id,)).fetchone(),
        )
        if access_row:
            _, total_messages, access_lost_at, last_synced_at, last_event_at = access_row
            total_messages_i = cast(int | None, total_messages)
            count_row = cast(tuple[object] | None, conn.execute(_COUNT_SYNCED_MESSAGES_SQL, (dialog_id,)).fetchone())
            local_count = int(cast(int | str, count_row[0])) if count_row else 0

            meta["access_lost_at"] = access_lost_at
            meta["last_synced_at"] = last_synced_at
            meta["last_event_at"] = last_event_at
            meta["sync_coverage_pct"] = compute_sync_coverage(total_messages_i, local_count)
            if total_messages_i is None:
                meta["archived_message_count"] = local_count

    return meta


# Phase 44 (LISTDIALOGS-01/02/04, DIFF-04): pure-SQL dialog list.
# LEFT JOIN synced_dialogs to preserve sync_status/total_messages/access_lost_at.
# Dialog name filtering is applied after the owner selects canonical identity.
# Cyrillic case-folding is delegated to the Python fuzzy pass because SQLite
# LOWER() is ASCII-only.
# `:archived_filter` and `:pinned_filter` are 0 (filter rows where col=0)
# or None (no filter).
# Direction of the retained latest message, reported only when local history
# reaches Telegram's known top message (otherwise the newest local row may be stale).
_LAST_MESSAGE_DIRECTION_SQL = """CASE
        WHEN dmb.latest_out IS NULL THEN NULL
        WHEN (d.top_message_id IS NOT NULL AND dmb.latest_message_id >= d.top_message_id)
          OR (d.top_message_id IS NULL AND (d.last_message_at IS NULL OR dmb.latest_sent_at >= d.last_message_at))
        THEN CASE dmb.latest_out WHEN 1 THEN 'outgoing' ELSE 'incoming' END
    END"""

_LIST_DIALOGS_SQL = """
WITH agent_visible_dialogs AS (
    SELECT
        d.dialog_id,
        d.archived,
        d.pinned,
        d.members,
        d.joined_at,
        d.created_at,
        d.last_message_at,
        d.snapshot_at,
        d.unread_mentions_count,
        d.unread_reactions_count,
        d.unread_count,
        tc.applicable AS topic_applicable,
        sd.status AS sync_status,
        sd.total_messages,
        sd.last_synced_at,
        sd.last_event_at,
        sd.last_delta_checked_at,
        sd.access_lost_at, sd.history_depth_complete,
        dmb.first_message_at AS first_message_at,
        __DIRECTION__ AS last_message_direction
    FROM dialogs d
    LEFT JOIN synced_dialogs sd USING(dialog_id)
    LEFT JOIN dialog_message_bounds dmb ON dmb.dialog_id = d.dialog_id
    LEFT JOIN topic_catalog_state tc ON tc.dialog_id = d.dialog_id
    WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=d.dialog_id AND lo.state='not_returned')

    UNION ALL

    SELECT
        sd.dialog_id,
        NULL AS archived,
        NULL AS pinned,
        NULL AS members,
        NULL AS joined_at,
        NULL AS created_at,
        NULL AS last_message_at,
        NULL AS snapshot_at,
        NULL AS unread_mentions_count,
        NULL AS unread_reactions_count,
        NULL AS unread_count,
        tc.applicable AS topic_applicable,
        sd.status AS sync_status,
        sd.total_messages,
        sd.last_synced_at,
        sd.last_event_at,
        sd.last_delta_checked_at,
        sd.access_lost_at, sd.history_depth_complete,
        dmb.first_message_at AS first_message_at,
        NULL AS last_message_direction
    FROM synced_dialogs sd
    LEFT JOIN dialogs d USING(dialog_id)
    LEFT JOIN dialog_message_bounds dmb ON dmb.dialog_id = sd.dialog_id
    LEFT JOIN topic_catalog_state tc ON tc.dialog_id = sd.dialog_id
    WHERE sd.status = 'access_lost' AND d.dialog_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=sd.dialog_id AND lo.state='not_returned')
)
SELECT
    dialog_id, archived, pinned,
    members, joined_at, created_at, last_message_at, snapshot_at,
    unread_mentions_count, unread_reactions_count, unread_count,
    CASE topic_applicable WHEN 1 THEN 'supported' WHEN 0 THEN 'unsupported' ELSE 'unknown' END AS topic_capability,
    sync_status, total_messages, last_synced_at, last_event_at, last_delta_checked_at, access_lost_at, history_depth_complete,
    first_message_at, last_message_direction
FROM agent_visible_dialogs
WHERE (:archived_filter IS NULL OR archived = :archived_filter)
AND (:pinned_filter IS NULL OR pinned = :pinned_filter)
ORDER BY pinned DESC, last_message_at DESC, dialog_id ASC
""".replace("__DIRECTION__", _LAST_MESSAGE_DIRECTION_SQL)


# Both branches remain keyset-bounded and SQLite merges their primary-key order.
_DIALOG_DIRECTORY_BASE_SQL = """
SELECT d.dialog_id AS dialog_id, d.archived, d.pinned, d.members, d.joined_at, d.created_at, d.last_message_at, d.snapshot_at,
       d.unread_mentions_count, d.unread_reactions_count, d.unread_count, __TELEGRAM_UNREAD__ AS telegram_unread,
       CASE tc.applicable WHEN 1 THEN 'supported' WHEN 0 THEN 'unsupported' ELSE 'unknown' END AS topic_capability,
       sd.status AS sync_status, sd.total_messages, sd.last_synced_at, sd.last_event_at,
       sd.last_delta_checked_at, sd.access_lost_at, sd.history_depth_complete,
       dmb.first_message_at AS first_message_at, __DIRECTION__ AS last_message_direction
FROM dialogs d LEFT JOIN synced_dialogs sd USING(dialog_id)
LEFT JOIN dialog_message_bounds dmb ON dmb.dialog_id=d.dialog_id
LEFT JOIN topic_catalog_state tc ON tc.dialog_id=d.dialog_id
WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=d.dialog_id AND lo.state='not_returned')
  AND d.dialog_id > :after_id AND d.dialog_id <= :upper_id
  AND (:archived_filter IS NULL OR d.archived=:archived_filter)
  AND (:pinned_filter IS NULL OR d.pinned=:pinned_filter)
UNION ALL
SELECT sd.dialog_id AS dialog_id, NULL AS archived, NULL AS pinned, NULL AS members, NULL AS joined_at, NULL AS created_at,
       NULL AS last_message_at, NULL AS snapshot_at, NULL AS unread_mentions_count,
       NULL AS unread_reactions_count, NULL AS unread_count, 0 AS telegram_unread,
       CASE tc.applicable WHEN 1 THEN 'supported' WHEN 0 THEN 'unsupported' ELSE 'unknown' END AS topic_capability,
       sd.status AS sync_status, sd.total_messages, sd.last_synced_at, sd.last_event_at,
       sd.last_delta_checked_at, sd.access_lost_at, sd.history_depth_complete,
       dmb.first_message_at AS first_message_at, NULL AS last_message_direction
FROM synced_dialogs sd NOT INDEXED LEFT JOIN dialogs d USING(dialog_id)
LEFT JOIN dialog_message_bounds dmb ON dmb.dialog_id=sd.dialog_id
LEFT JOIN topic_catalog_state tc ON tc.dialog_id=sd.dialog_id
WHERE sd.status='access_lost' AND d.dialog_id IS NULL
  AND :archived_filter IS NULL AND :pinned_filter IS NULL
  AND NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=sd.dialog_id AND lo.state='not_returned')
  AND sd.dialog_id > :after_id AND sd.dialog_id <= :upper_id
""".replace("__DIRECTION__", _LAST_MESSAGE_DIRECTION_SQL).replace("__TELEGRAM_UNREAD__", has_unread_activity_sql("d"))
_DIALOG_DIRECTORY_PAGE_SQL = _DIALOG_DIRECTORY_BASE_SQL + "ORDER BY dialog_id ASC LIMIT 501"
_DIALOG_DIRECTORY_FIRST_BASE_SQL = _DIALOG_DIRECTORY_BASE_SQL.replace("sd.dialog_id > :after_id AND ", "").replace(
    "d.dialog_id > :after_id AND ", ""
)
_DIALOG_DIRECTORY_FIRST_PAGE_SQL = _DIALOG_DIRECTORY_FIRST_BASE_SQL + "ORDER BY dialog_id ASC LIMIT 501"


def directory_time_page_sql(*, folder: bool, order: str, continuation: bool) -> str:
    base = (_FOLDER_DIALOG_ROWS_SQL + " AND m.dialog_id <= :upper_id") if folder else _DIALOG_DIRECTORY_FIRST_BASE_SQL
    column = "first_message_at" if order.startswith("first_message_at_") else "last_message_at"
    comparison = ">" if order.endswith("asc") else "<"
    seek = (
        f" WHERE ({column} IS NULL AND :after_time IS NOT NULL) OR ({column} IS :after_time AND dialog_id > :after_id) OR ({column} {comparison} :after_time)"
        if continuation
        else ""
    )
    direction = "ASC" if comparison == ">" else "DESC"
    return (
        f"SELECT * FROM ({base})" + seek + f" ORDER BY {column} IS NULL, {column} {direction}, dialog_id ASC LIMIT 501"
    )


_DIALOG_DIRECTORY_UPPER_SQL = """
SELECT MAX(bound) FROM (
  SELECT MAX(d.dialog_id) AS bound FROM dialogs d LEFT JOIN synced_dialogs sd USING(dialog_id)
  WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=d.dialog_id AND lo.state='not_returned')
    AND (:archived_filter IS NULL OR d.archived=:archived_filter)
    AND (:pinned_filter IS NULL OR d.pinned=:pinned_filter)
  UNION ALL
  SELECT MAX(sd.dialog_id) AS bound FROM synced_dialogs sd NOT INDEXED LEFT JOIN dialogs d USING(dialog_id)
  WHERE sd.status='access_lost' AND d.dialog_id IS NULL
    AND :archived_filter IS NULL AND :pinned_filter IS NULL
    AND NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=sd.dialog_id AND lo.state='not_returned')
)
"""

_LIST_DIALOG_MESSAGE_AGGREGATES_SQL = """
WITH selected_dialogs AS MATERIALIZED (
    SELECT CAST(value AS INTEGER) AS dialog_id
    FROM json_each(:dialog_ids_json)
)
SELECT
    ids.dialog_id,
    (SELECT COUNT(*) FROM messages m
     WHERE m.dialog_id = ids.dialog_id AND m.is_deleted = 0) AS local_message_count,
    CASE WHEN sd.status IN ('synced', 'syncing') THEN
        (SELECT COUNT(*) FROM messages m
         WHERE m.dialog_id = ids.dialog_id AND m.is_deleted = 0 AND m.is_service = 0
           AND m."out" = 0 AND m.message_id > COALESCE(sd.read_inbox_max_id, -1))
    ELSE 0 END AS unread_in,
    CASE WHEN sd.status IN ('synced', 'syncing') THEN
        (SELECT COUNT(*) FROM messages m
         WHERE m.dialog_id = ids.dialog_id AND m.is_deleted = 0 AND m.is_service = 0
           AND m."out" = 1 AND m.message_id > COALESCE(sd.read_outbox_max_id, -1))
    ELSE 0 END AS unread_out
FROM selected_dialogs ids
LEFT JOIN synced_dialogs sd USING(dialog_id)
"""

# Unread summary is intentionally sourced only from the persisted Telegram
# Dialog projection plus the dialog lifecycle visibility join.  The
# ``synced_dialogs`` join exists solely to exclude access-lost dialogs; it does
# not enroll dialogs, provide unread facts, or supply message bodies.
_UNREAD_SUMMARY_SQL = """
WITH matching AS (
    SELECT
        d.dialog_id,
        d.archived,
        d.last_message_at,
        d.unread_count,
        d.unread_mark,
        d.unread_mentions_count,
        d.unread_reactions_count
    FROM dialogs d
    LEFT JOIN synced_dialogs sd USING(dialog_id)
    WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=d.dialog_id AND lo.state='not_returned')
      AND (sd.status IS NULL OR sd.status <> 'access_lost')
      AND __TELEGRAM_UNREAD__
)
SELECT
    matching.*,
    COUNT(*) OVER () AS total_matching
FROM matching
ORDER BY
    CASE WHEN COALESCE(unread_mark, 0) <> 0 THEN 1 ELSE 0 END DESC,
    COALESCE(unread_mentions_count, 0) DESC,
    COALESCE(unread_reactions_count, 0) DESC,
    COALESCE(unread_count, 0) DESC,
    last_message_at DESC,
    dialog_id ASC
LIMIT :limit
""".replace("__TELEGRAM_UNREAD__", has_unread_activity_sql("d"))

# Contract note (WR-06): results are emitted as unread_in / unread_out only for DMs.
_COUNT_SYNCED_MESSAGES_SQL = "SELECT COUNT(*) FROM messages WHERE dialog_id = ? AND is_deleted = 0"

_SELECT_DIALOG_ACCESS_META_SQL = (
    "SELECT status, total_messages, access_lost_at, last_synced_at, last_event_at "
    "FROM synced_dialogs WHERE dialog_id = ?"
)

# Unread SQL - zero Telegram API calls.
_COLLECT_UNREAD_DIALOG_CANDIDATES_SQL = (
    "SELECT sd.dialog_id, d.members FROM synced_dialogs sd "
    "LEFT JOIN dialogs d ON d.dialog_id = sd.dialog_id "
    "WHERE sd.status IN ('synced', 'syncing') AND sd.read_inbox_max_id IS NOT NULL "
    # A group the account left has no unread state; a personal chat may still hold unread deleted messages.
    "AND (sd.dialog_id > 0 OR NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo "
    "JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id "
    "WHERE lo.dialog_id=sd.dialog_id AND lo.state='not_returned'))"
)

_COLLECT_UNREAD_DIALOGS_WITH_COUNTS_SQL = (
    "SELECT sd.dialog_id, sd.read_inbox_max_id, sd.last_event_at, "
    "d.members AS participants_count, "
    "(SELECT COUNT(*) FROM messages m "
    " WHERE m.dialog_id = sd.dialog_id "
    "   AND m.message_id > sd.read_inbox_max_id "
    '   AND m."out" = 0'
    "   AND m.is_service = 0"
    "   AND ((m.is_deleted = 0 AND (:since_utc IS NULL OR m.sent_at >= :since_utc))"
    "     OR (m.is_deleted = 1 AND m.deleted_at >= :deleted_since_utc"
    "       AND (:since_utc IS NULL OR m.deleted_at >= :since_utc)"
    f"       AND {incoming_human_dm_sql('m')}))) AS unread_count "
    "FROM synced_dialogs sd "
    "LEFT JOIN dialogs d ON d.dialog_id = sd.dialog_id "
    "WHERE sd.status IN ('synced', 'syncing') "
    "AND sd.read_inbox_max_id IS NOT NULL "
    "AND sd.dialog_id IN (SELECT CAST(value AS INTEGER) FROM json_each(:dialog_ids))"
)

_GET_READ_POSITION_SQL = "SELECT read_inbox_max_id FROM synced_dialogs WHERE dialog_id = ?"
_COUNT_READ_POSITION_PENDING_SQL = (
    "SELECT COUNT(*) FROM synced_dialogs WHERE status IN ('synced', 'syncing') AND read_inbox_max_id IS NULL"
)
_READ_POSITION_PENDING_IDENTITIES_SQL = (
    "SELECT sd.dialog_id "
    "FROM synced_dialogs sd "
    "WHERE sd.status IN ('synced', 'syncing') AND sd.read_inbox_max_id IS NULL "
    "ORDER BY sd.dialog_id LIMIT 20"
)


# Phase 39.1-02: effective_sender_id collapses DM direction into a concrete user id.
# For DM outgoing rows (sender_id IS NULL, out=1) -> self_id (from :self_id parameter).
# For DM incoming rows (sender_id IS NULL, out=0) -> dialog_id (the peer).
# For service messages (is_service=1) or group unknown senders -> NULL.
# Interpolated into every read-path SELECT; every caller MUST bind :self_id.
_EFFECTIVE_SENDER_ID_EXPR = (
    "COALESCE("
    "m.sender_id, "
    "CASE "
    "WHEN m.is_service = 1 THEN NULL "
    "WHEN m.dialog_id > 0 AND m.out = 1 THEN :self_id "
    "WHEN m.dialog_id > 0 AND m.out = 0 THEN m.dialog_id "
    "ELSE NULL "
    "END"
    ")"
)
EFFECTIVE_SENDER_ID_SQL = _EFFECTIVE_SENDER_ID_EXPR + " AS effective_sender_id"

# Shared sender_first_name projection with dual JOINs: resolve name either from
# the raw sender_id OR, when sender_id IS NULL, from the effective_sender_id (peer
# first_name for DM incoming; self name for DM outgoing - though "Я" wins at render).
_SENDER_FIRST_NAME_SQL = "COALESCE(e_raw.name, e_eff.name, m.sender_first_name) AS sender_first_name"
_SENDER_USERNAME_SQL = "COALESCE(e_raw.username, e_eff.username) AS sender_username"
_SENDER_ENTITY_JOINS_SQL = (
    "LEFT JOIN entities e_raw ON e_raw.id = m.sender_id "
    f"LEFT JOIN entities e_eff ON e_eff.id = {_EFFECTIVE_SENDER_ID_EXPR} "
)

_SELECT_MESSAGES_SQL = (
    f"SELECT m.message_id, m.sent_at, m.text, m.sender_id, "
    f"{_SENDER_FIRST_NAME_SQL}, "
    f"m.media_kind, m.media_payload, NULL AS content_kind, m.reply_to_msg_id, m.forum_topic_id, "
    f"m.is_deleted, m.deleted_at, "
    f"{EFFECTIVE_SENDER_ID_SQL}, m.is_service, m.out, m.dialog_id, m.service_action, m.formatting_entities, m.formatting_text, m.rich_message "
    f"FROM messages m "
    f"{_SENDER_ENTITY_JOINS_SQL}"
    f"WHERE m.dialog_id = :dialog_id AND m.is_deleted = 0 "
    f"ORDER BY m.sent_at DESC LIMIT :limit"
)

# Identities come from message_fts_keys: reading them from messages_fts loads the stored text of every match.
_FTS_MESSAGE_JOIN_SQL = (
    "FROM messages_fts f JOIN message_fts_keys k ON k.id = f.rowid "
    "JOIN messages m ON m.dialog_id = k.dialog_id AND m.message_id = k.message_id "
)

_FTS_SCOPED_QUERY_BODY_SQL = (
    f"k.message_id, m.text, "
    f"{_SENDER_FIRST_NAME_SQL}, "
    f"m.sent_at, m.media_kind, m.media_payload, NULL AS content_kind, m.reply_to_msg_id, m.sender_id, m.forum_topic_id, "
    f"COALESCE(tm.title, CASE WHEN m.forum_topic_id = 1 THEN 'General' END) AS topic_title, "
    f"{EFFECTIVE_SENDER_ID_SQL}, m.is_service, m.out, m.dialog_id, m.service_action, m.formatting_entities, m.formatting_text, m.rich_message "
    f"{_FTS_MESSAGE_JOIN_SQL}"
    f"LEFT JOIN topic_metadata tm "
    f"  ON tm.dialog_id = m.dialog_id AND tm.topic_id = m.forum_topic_id "
    f"{_SENDER_ENTITY_JOINS_SQL}"
    f"WHERE messages_fts MATCH :query AND k.dialog_id = :dialog_id "
    f"AND (:since_utc IS NULL OR m.sent_at >= :since_utc) "
    f"AND (:until_utc IS NULL OR m.sent_at < :until_utc) "
)

# _SELECT_FTS_ALL_SQL keeps entity joins only for sender identity.
_FTS_GLOBAL_QUERY_BODY_SQL = (
    f"k.message_id, m.text, "
    f"{_SENDER_FIRST_NAME_SQL}, "
    f"m.sent_at, m.media_kind, m.media_payload, NULL AS content_kind, m.reply_to_msg_id, m.sender_id, m.forum_topic_id, "
    f"COALESCE(tm.title, CASE WHEN m.forum_topic_id = 1 THEN 'General' END) AS topic_title, "
    f"k.dialog_id, "
    f"{EFFECTIVE_SENDER_ID_SQL}, m.is_service, m.out, m.service_action, m.formatting_entities, m.formatting_text, m.rich_message "
    f"{_FTS_MESSAGE_JOIN_SQL}"
    f"LEFT JOIN topic_metadata tm "
    f"  ON tm.dialog_id = m.dialog_id AND tm.topic_id = m.forum_topic_id "
    f"{_SENDER_ENTITY_JOINS_SQL}"
    f"WHERE messages_fts MATCH :query "
    f"AND (:since_utc IS NULL OR m.sent_at >= :since_utc) "
    f"AND (:until_utc IS NULL OR m.sent_at < :until_utc) "
)

_FTS_RELEVANCE_ORDER_SQL = "ORDER BY rank LIMIT :limit OFFSET :offset"
_FTS_CHRONOLOGICAL_ORDER_SQL = "ORDER BY m.sent_at ASC, m.message_id ASC, m.dialog_id ASC LIMIT :limit OFFSET :offset"
_SELECT_FTS_SQL = "SELECT " + _FTS_SCOPED_QUERY_BODY_SQL + _FTS_RELEVANCE_ORDER_SQL
_SELECT_FTS_ALL_SQL = "SELECT " + _FTS_GLOBAL_QUERY_BODY_SQL + _FTS_RELEVANCE_ORDER_SQL
_SELECT_FTS_CHRONOLOGICAL_SQL = "SELECT DISTINCT " + _FTS_SCOPED_QUERY_BODY_SQL + _FTS_CHRONOLOGICAL_ORDER_SQL
_SELECT_FTS_ALL_CHRONOLOGICAL_SQL = "SELECT DISTINCT " + _FTS_GLOBAL_QUERY_BODY_SQL + _FTS_CHRONOLOGICAL_ORDER_SQL

_EDIT_DATE_SQL = (
    "COALESCE("
    "  (SELECT MAX(mv.edit_date) FROM message_versions mv "
    "   WHERE mv.dialog_id = m.dialog_id AND mv.message_id = m.message_id), "
    "  m.edit_date"
    ") AS edit_date"
)


_FETCH_UNREAD_MESSAGES_SQL = (
    f"SELECT m.message_id, m.sent_at, m.text, m.sender_id, "
    f"{_SENDER_FIRST_NAME_SQL}, {_SENDER_USERNAME_SQL}, m.media_kind, m.media_payload, NULL AS content_kind, "
    f"m.reply_to_msg_id, {_EDIT_DATE_SQL}, "
    f"m.forum_topic_id, COALESCE(tm.title, CASE WHEN m.forum_topic_id = 1 THEN 'General' END) AS topic_title, "
    f"{EFFECTIVE_SENDER_ID_SQL}, m.is_service, m.out, m.dialog_id, m.is_deleted, m.deleted_at, m.service_action, m.formatting_entities, m.formatting_text, m.rich_message "
    f"FROM messages m "
    f"LEFT JOIN topic_metadata tm "
    f"  ON tm.dialog_id = m.dialog_id AND tm.topic_id = m.forum_topic_id "
    f"{_SENDER_ENTITY_JOINS_SQL}"
    f"WHERE m.dialog_id = :dialog_id AND m.message_id > :after_msg_id "
    f'AND m."out" = 0 AND m.is_service = 0 '
    f"AND ((m.is_deleted = 0 AND (:since_utc IS NULL OR m.sent_at >= :since_utc)) "
    f"OR (m.is_deleted = 1 AND m.deleted_at >= :deleted_since_utc "
    f"AND (:since_utc IS NULL OR m.deleted_at >= :since_utc) AND {incoming_human_dm_sql('m')})) "
    f"ORDER BY m.sent_at DESC, m.message_id DESC LIMIT :limit"
)

# Base SELECT shared by _build_list_messages_query and _list_messages_context_window.
# Appends dialog_id=:dialog_id and is_deleted=0 guards; callers add further conditions
# (appended as " AND ..." with named params or positional - see _build_list_messages_query).
# Callers MUST bind :self_id (used by EFFECTIVE_SENDER_ID_SQL CASE expression).
LIST_MESSAGES_SELECT_SQL = (
    f"SELECT m.message_id, m.sent_at, m.text, m.sender_id, "
    f"{_SENDER_FIRST_NAME_SQL}, "
    f"m.media_kind, m.media_payload, NULL AS content_kind, m.reply_to_msg_id, m.forum_topic_id, "
    f"m.is_deleted, m.deleted_at, "
    f"{_EDIT_DATE_SQL}, "
    f"COALESCE(tm.title, CASE WHEN m.forum_topic_id = 1 THEN 'General' END) AS topic_title, "
    f"{EFFECTIVE_SENDER_ID_SQL}, m.is_service, m.out, m.dialog_id, "
    f"{FORWARD_SOURCE_NAME_SQL} AS fwd_from_name, m.post_author, m.service_action, m.formatting_entities, m.formatting_text, m.rich_message "
    f"FROM messages m "
    f"LEFT JOIN topic_metadata tm "
    f"  ON tm.dialog_id = m.dialog_id AND tm.topic_id = m.forum_topic_id "
    f"{_SENDER_ENTITY_JOINS_SQL}"
    f"LEFT JOIN message_forwards mf ON mf.dialog_id = m.dialog_id AND mf.message_id = m.message_id "
)
_LIST_MESSAGES_BASE_SQL = LIST_MESSAGES_SELECT_SQL + "WHERE m.dialog_id = :dialog_id AND m.is_deleted = 0"


def _assert_select_columns_match_read_message() -> None:
    """Verify SELECT aliases in _LIST_MESSAGES_BASE_SQL cover ReadMessage fields."""
    from dataclasses import fields as dc_fields

    expected = frozenset(
        f.name
        for f in dc_fields(ReadMessage)
        if f.name
        not in {
            "reactions_display",
            "dialog_name",
            "dialog_name_source",
            "read_at",
            "reaction_events",
            "reaction_events_status",
            "media_description",
            "media_payload",
            # Username is an inbox-only enrichment; other read surfaces keep
            # their existing SQL contract during this vertical slice.
            "sender_username",
            "rich_message_status",
            "rich_text_status",
        }
    )
    sql = _LIST_MESSAGES_BASE_SQL.replace(FORWARD_SOURCE_NAME_SQL, "")  # its internals are not output columns
    aliases = frozenset(re.findall(r"\bAS\s+(\w+)", sql))
    bare = frozenset(re.findall(r"\b(?:m|mf)\.(\w+)\b", sql))
    found = aliases | bare
    missing = expected - found
    extra = (found - expected) - {"media_payload"}
    assert not missing and not extra, f"SELECT/ReadMessage field mismatch - missing: {missing}, extra: {extra}"


_assert_select_columns_match_read_message()


def _apply_list_messages_anchor_filter(
    sql: str,
    params: dict[str, object],
    req: _ListMessagesDbRequest,
) -> tuple[str, dict[str, object]]:
    anchor_msg_id = req.anchor_msg_id
    if anchor_msg_id is None:
        return sql, params

    anchor_sent_at = getattr(req, "anchor_sent_at", None)
    if anchor_sent_at is not None:
        if req.direction == "oldest":
            sql += (
                " AND (m.sent_at > :anchor_sent_at OR (m.sent_at = :anchor_sent_at AND m.message_id > :anchor_msg_id))"
            )
        else:
            sql += (
                " AND (m.sent_at < :anchor_sent_at OR (m.sent_at = :anchor_sent_at AND m.message_id < :anchor_msg_id))"
            )
        params["anchor_sent_at"] = anchor_sent_at
    elif req.direction == "oldest":
        sql += " AND m.message_id > :anchor_msg_id"
    else:
        sql += " AND m.message_id < :anchor_msg_id"
    params["anchor_msg_id"] = anchor_msg_id
    return sql, params


def _build_list_messages_query(
    req: _ListMessagesDbRequest,
    *,
    query_logger: _QueryLogger | None = None,
) -> tuple[str, dict[str, object]]:
    """Build a parameterized SELECT for list_messages against sync.db."""
    dialog_id = req.dialog_id
    limit = req.limit
    self_id = getattr(req, "self_id", None)
    direction = req.direction
    anchor_msg_id = req.anchor_msg_id
    sender_id = req.sender_id
    sender_name = req.sender_name
    topic_id = req.topic_id
    unread_after_id = req.unread_after_id
    since_utc = getattr(req, "since_utc", None)
    until_utc = getattr(req, "until_utc", None)

    params: dict[str, object] = {
        "dialog_id": dialog_id,
        "limit": limit,
        "self_id": self_id,
    }
    sql = _LIST_MESSAGES_BASE_SQL
    sql, params = _apply_list_messages_time_filters(sql, params, since_utc, until_utc)
    sql, params = _apply_list_messages_sender_filter(sql, params, sender_id)
    sql, params = _apply_list_messages_topic_and_unread_filters(sql, params, topic_id, unread_after_id)
    sql, params = _apply_list_messages_anchor_filter(sql, params, req)

    if direction == "oldest":
        sql += " ORDER BY m.sent_at ASC, m.message_id ASC"
    else:
        sql += " ORDER BY m.sent_at DESC, m.message_id DESC"

    sql += " LIMIT :limit"

    if query_logger is not None:
        _log_list_messages_query(
            query_logger,
            params,
            direction,
            sender_id=sender_id,
            sender_name=sender_name,
            topic_id=topic_id,
            unread_after_id=unread_after_id,
            anchor=anchor_msg_id,
            since_utc=since_utc,
            until_utc=until_utc,
        )
    return sql, params


def _apply_list_messages_time_filters(
    sql: str,
    params: dict[str, object],
    since_utc: int | None,
    until_utc: int | None,
) -> tuple[str, dict[str, object]]:
    if since_utc is not None:
        sql += " AND m.sent_at >= :since_utc"
        params["since_utc"] = since_utc
    if until_utc is not None:
        sql += " AND m.sent_at < :until_utc"
        params["until_utc"] = until_utc
    return sql, params


def _apply_list_messages_sender_filter(
    sql: str,
    params: dict[str, object],
    sender_id: int | None,
) -> tuple[str, dict[str, object]]:
    if sender_id is not None:
        sql += f" AND {_EFFECTIVE_SENDER_ID_EXPR} = :filter_sender_id"
        params["filter_sender_id"] = sender_id
    return sql, params


def _apply_list_messages_topic_and_unread_filters(
    sql: str,
    params: dict[str, object],
    topic_id: int | None,
    unread_after_id: int | None,
) -> tuple[str, dict[str, object]]:
    if topic_id is not None:
        sql += " AND m.forum_topic_id = :topic_id"
        params["topic_id"] = topic_id
    if unread_after_id is not None:
        sql += " AND m.message_id > :unread_after_id"
        params["unread_after_id"] = unread_after_id
    return sql, params


def _log_list_messages_query(
    query_logger: _QueryLogger,
    params: dict[str, object],
    direction: str,
    **filters: int | str | None,
) -> None:
    active_filters = "+".join(name for name, value in filters.items() if value is not None) or "none"
    query_logger.debug(
        "list_messages_query filters=%s param_count=%d direction=%s",
        active_filters,
        len(params),
        direction,
    )


_READ_STATE_SQL = """
WITH sd AS (
  SELECT read_inbox_max_id AS in_c, read_outbox_max_id AS out_c
  FROM synced_dialogs WHERE dialog_id = :dialog_id
)
SELECT
  (SELECT in_c FROM sd)  AS in_cursor,
  (SELECT out_c FROM sd) AS out_cursor,
  SUM(CASE WHEN m.out = 0 AND m.message_id > COALESCE((SELECT in_c FROM sd), -1)  THEN 1 ELSE 0 END) AS in_cnt,
  SUM(CASE WHEN m.out = 1 AND m.message_id > COALESCE((SELECT out_c FROM sd), -1) THEN 1 ELSE 0 END) AS out_cnt,
  MIN(CASE WHEN m.out = 0 AND m.message_id > COALESCE((SELECT in_c FROM sd), -1)  THEN m.sent_at END) AS in_min,
  MIN(CASE WHEN m.out = 1 AND m.message_id > COALESCE((SELECT out_c FROM sd), -1) THEN m.sent_at END) AS out_min
FROM messages m
WHERE m.dialog_id = :dialog_id AND m.is_deleted = 0 AND m.is_service = 0
"""


@dataclass(frozen=True, slots=True)
class _ReadStateValues:
    inbox_cursor: int | None
    outbox_cursor: int | None
    inbox_count: int
    outbox_count: int
    inbox_oldest: int | None
    outbox_oldest: int | None


def _read_state_for_dialog(conn: sqlite3.Connection, dialog_id: int, dialog_type: str) -> ReadState | None:
    """Compute bidirectional read state for a direct-message dialog."""
    if DialogType.parse(dialog_type) != DialogType.USER:
        return None

    row = cast(
        tuple[object, object, object, object, object, object] | None,
        conn.execute(_READ_STATE_SQL, {"dialog_id": dialog_id}).fetchone(),
    )
    return _read_state_from_row(row)


def _read_state_from_row(row: tuple[object, object, object, object, object, object] | None) -> ReadState:
    values = _read_state_values(row)
    rs: ReadState = {
        "inbox_unread_count": values.inbox_count,
        "inbox_cursor_state": _read_cursor_state(values.inbox_cursor, values.inbox_count),
        "outbox_unread_count": values.outbox_count,
        "outbox_cursor_state": _read_cursor_state(values.outbox_cursor, values.outbox_count),
    }
    _add_read_state_positions(rs, values)
    return rs


def read_states_for_dialogs(conn: sqlite3.Connection, dialog_ids: list[int]) -> dict[int, ReadState]:
    """Compute direct-message states in one query for the selected dialogs."""
    if not dialog_ids:
        return {}
    rows = cast(
        list[tuple[int, object, object, object, object, object, object]],
        conn.execute(
            "WITH ids AS MATERIALIZED (SELECT CAST(value AS INTEGER) AS id FROM json_each(?)) "
            "SELECT ids.id,sd.read_inbox_max_id,sd.read_outbox_max_id, "
            "SUM(CASE WHEN m.out=0 AND m.message_id>COALESCE(sd.read_inbox_max_id,-1) THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN m.out=1 AND m.message_id>COALESCE(sd.read_outbox_max_id,-1) THEN 1 ELSE 0 END), "
            "MIN(CASE WHEN m.out=0 AND m.message_id>COALESCE(sd.read_inbox_max_id,-1) THEN m.sent_at END), "
            "MIN(CASE WHEN m.out=1 AND m.message_id>COALESCE(sd.read_outbox_max_id,-1) THEN m.sent_at END) "
            "FROM ids LEFT JOIN synced_dialogs sd ON sd.dialog_id=ids.id "
            "LEFT JOIN messages m ON m.dialog_id=ids.id AND m.is_deleted=0 AND m.is_service=0 "
            "GROUP BY ids.id",
            (json.dumps(dialog_ids),),
        ).fetchall(),
    )
    return {int(row[0]): _read_state_from_row((row[1], row[2], row[3], row[4], row[5], row[6])) for row in rows}


def _read_state_values(
    row: tuple[object, object, object, object, object, object] | None,
) -> _ReadStateValues:
    # Aggregate functions return one row even when no messages match.
    if row is None:
        return _ReadStateValues(None, None, 0, 0, None, None)
    return _ReadStateValues(
        inbox_cursor=cast(int | None, row[0]),
        outbox_cursor=cast(int | None, row[1]),
        inbox_count=int(cast(int | None, row[2]) or 0),
        outbox_count=int(cast(int | None, row[3]) or 0),
        inbox_oldest=cast(int | None, row[4]),
        outbox_oldest=cast(int | None, row[5]),
    )


def _read_cursor_state(cursor: int | None, unread_count: int) -> Literal["populated", "null", "all_read"]:
    if cursor is None:
        return "null"
    if unread_count == 0:
        return "all_read"
    return "populated"


def _add_read_state_positions(state: ReadState, values: _ReadStateValues) -> None:
    if values.inbox_cursor is not None:
        state["inbox_max_id_anchor"] = int(values.inbox_cursor)
    if values.outbox_cursor is not None:
        state["outbox_max_id_anchor"] = int(values.outbox_cursor)
    if values.inbox_count > 0 and values.inbox_oldest is not None:
        state["inbox_oldest_unread_date"] = int(values.inbox_oldest)
    if values.outbox_count > 0 and values.outbox_oldest is not None:
        state["outbox_oldest_unread_date"] = int(values.outbox_oldest)


_FOLDER_DIALOG_ROWS_SQL = """
SELECT m.dialog_id, d.archived, d.pinned, d.members, d.joined_at, d.created_at, d.last_message_at, d.snapshot_at,
       d.unread_mentions_count, d.unread_reactions_count, d.unread_count, __TELEGRAM_UNREAD__ AS telegram_unread,
       CASE tc.applicable WHEN 1 THEN 'supported' WHEN 0 THEN 'unsupported' ELSE 'unknown' END AS topic_capability,
       sd.status AS sync_status, sd.total_messages, sd.last_synced_at, sd.last_event_at,
       sd.last_delta_checked_at, sd.access_lost_at, sd.history_depth_complete,
       dmb.first_message_at AS first_message_at, __DIRECTION__ AS last_message_direction
FROM telegram_folder_local_members m
JOIN telegram_folder_rules f ON f.namespace=m.namespace AND f.folder_id=m.folder_id
JOIN telegram_folder_projection_state ps ON ps.singleton=1 AND ps.account_id=f.account_id
LEFT JOIN dialogs d ON d.dialog_id=m.dialog_id
LEFT JOIN synced_dialogs sd ON sd.dialog_id=m.dialog_id
LEFT JOIN dialog_message_bounds dmb ON dmb.dialog_id=m.dialog_id
LEFT JOIN topic_catalog_state tc ON tc.dialog_id=m.dialog_id
WHERE f.account_id=:account_id AND f.folder_id=:folder_id AND f.deleted=0
  AND f.catalog_member IS NOT 0 AND m.state='present'
  AND (:archived_filter IS NULL OR d.archived=:archived_filter)
  AND (:pinned_filter IS NULL OR d.pinned=:pinned_filter)
""".replace("__DIRECTION__", _LAST_MESSAGE_DIRECTION_SQL).replace("__TELEGRAM_UNREAD__", has_unread_activity_sql("d"))
