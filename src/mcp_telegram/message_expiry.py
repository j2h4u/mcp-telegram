"""Expiry of marked messages under named retention policies.

Only a marked row of ``messages`` may ever be deleted, and never a protected one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import cast

from .fts import DELETE_FTS_SQL
from .message_protection import protected_message_ids
from .sync_transactions import require_write_transaction, write_transaction


class RetentionVerdict(StrEnum):
    GOVERNS = "governs"  # expired unprotected messages may be deleted
    RELEASED = "released"  # the dialog's messages become permanent
    UNKNOWN = "unknown"  # not enough evidence: keep the marks and ask again later


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """How long marked messages stay, and what the policy says about a dialog.

    ``verdict`` gets the dialog, the newest mark about to be pruned and the current time.
    """

    name: str
    retention: timedelta
    verdict: Callable[[sqlite3.Connection, int, int, int], RetentionVerdict]


@dataclass(frozen=True, slots=True)
class PruneResult:
    removed: int = 0
    kept: int = 0


# Media rows exist only after an explicit request; such a message waits until they are gone.
_EXPIRED_SQL = (
    "FROM message_expiry_marks t WHERE t.policy=:policy AND t.marked_at<:cutoff "
    "AND NOT EXISTS (SELECT 1 FROM message_media_jobs j WHERE j.dialog_id=t.dialog_id AND j.message_id=t.message_id) "
    "AND NOT EXISTS (SELECT 1 FROM message_media_artifacts a "
    "WHERE a.dialog_id=t.dialog_id AND a.message_id=t.message_id)"
)
_EXPIRED_DIALOGS_SQL = (
    f"SELECT t.dialog_id, MIN(t.marked_at) {_EXPIRED_SQL} GROUP BY t.dialog_id ORDER BY 2 LIMIT :dialogs"
)
_EXPIRED_MESSAGES_SQL = (
    f"SELECT t.message_id, t.marked_at {_EXPIRED_SQL} AND t.dialog_id=:dialog ORDER BY t.marked_at LIMIT :limit"
)
# shortcut: more dialogs than this with an UNKNOWN verdict hide the later ones; rotate them then.
_DIALOGS_PER_PASS = 500

# Every per-message table that is cleared with a pruned message, ``messages`` last.
# ``messages_fts`` is cleared before them, through ``message_fts_keys``.
PRUNED_TABLES = (
    "message_reactions",
    "message_entities",
    "message_mentions",
    "message_forwards",
    "mention_checks",  # after message_entities and message_forwards, whose delete triggers queue the message
    "message_reaction_events",
    "message_reaction_event_status",
    "message_read_facts",
    "hydration_jobs",
    "message_transcriptions",
    "message_versions",
    "message_reaction_aggregate_state",
    "message_observations",
    "message_media_sources",
    "message_fts_keys",
    "messages",
)


def mark_message(conn: sqlite3.Connection, dialog_id: int, message_id: int, *, policy: str, marked_at: int) -> None:
    require_write_transaction(conn)
    conn.execute(
        "INSERT OR IGNORE INTO message_expiry_marks(dialog_id,message_id,policy,marked_at) VALUES(?,?,?,?)",
        (dialog_id, message_id, policy, marked_at),
    )


def release_dialog(conn: sqlite3.Connection, dialog_id: int, *, policy: str) -> int:
    """Make the dialog's messages under this policy permanent."""
    require_write_transaction(conn)
    return conn.execute("DELETE FROM message_expiry_marks WHERE dialog_id=? AND policy=?", (dialog_id, policy)).rowcount


def release_messages(conn: sqlite3.Connection, dialog_id: int, message_ids: Sequence[int]) -> None:
    """Make these messages permanent, whatever policy marked them."""
    require_write_transaction(conn)
    conn.executemany(
        "DELETE FROM message_expiry_marks WHERE dialog_id=? AND message_id=?",
        ((dialog_id, message_id) for message_id in message_ids),
    )


def count_unregistered_marks(conn: sqlite3.Connection, policies: Sequence[RetentionPolicy]) -> int:
    """Count marks that no registered policy will ever act on."""
    names = ",".join("?" for _ in policies)
    row = cast(
        tuple[int],
        conn.execute(
            f"SELECT COUNT(*) FROM message_expiry_marks WHERE policy NOT IN ({names})",
            tuple(policy.name for policy in policies),
        ).fetchone(),
    )
    return row[0]


def _expired_dialogs(
    conn: sqlite3.Connection, policies: Sequence[RetentionPolicy], now: int
) -> list[tuple[RetentionPolicy, int, int]]:
    """Return the policy, dialog and cutoff of each expired dialog, longest due first."""
    due: list[tuple[int, int, int, int, RetentionPolicy]] = []
    for order, policy in enumerate(policies):
        seconds = int(policy.retention.total_seconds())
        rows = cast(
            list[tuple[int, int]],
            conn.execute(
                _EXPIRED_DIALOGS_SQL, {"policy": policy.name, "cutoff": now - seconds, "dialogs": _DIALOGS_PER_PASS}
            ).fetchall(),
        )
        due.extend((oldest + seconds, order, dialog_id, now - seconds, policy) for dialog_id, oldest in rows)
    return [(policy, dialog_id, cutoff) for _, _, dialog_id, cutoff, policy in sorted(due, key=lambda item: item[:3])]


def _delete_unprotected(
    conn: sqlite3.Connection, dialog_id: int, message_ids: Sequence[int], *, context: int
) -> PruneResult:
    protected = protected_message_ids(conn, dialog_id, context=context)
    doomed = [(dialog_id, message_id) for message_id in message_ids if message_id not in protected]
    conn.executemany(DELETE_FTS_SQL, doomed)
    for table in PRUNED_TABLES:
        conn.executemany(f"DELETE FROM {table} WHERE dialog_id=? AND message_id=?", doomed)
    release_messages(conn, dialog_id, message_ids)
    return PruneResult(removed=len(doomed), kept=len(message_ids) - len(doomed))


def prune_expired(
    conn: sqlite3.Connection, policies: Sequence[RetentionPolicy], *, now: int, context: int, limit: int
) -> PruneResult:
    """Settle up to ``limit`` expired marks of the longest-due dialog with a known verdict.

    Protected rows are read from the whole dialog and are never deleted, so the
    neighbours of an anchor do not change between batches or passes.
    """
    with write_transaction(conn):
        for policy, dialog_id, cutoff in _expired_dialogs(conn, policies, now):
            expired = cast(
                list[tuple[int, int]],
                conn.execute(
                    _EXPIRED_MESSAGES_SQL,
                    {"policy": policy.name, "cutoff": cutoff, "dialog": dialog_id, "limit": limit},
                ).fetchall(),
            )
            verdict = policy.verdict(conn, dialog_id, expired[-1][1], now)
            if verdict is RetentionVerdict.RELEASED:
                return PruneResult(kept=release_dialog(conn, dialog_id, policy=policy.name))
            if verdict is RetentionVerdict.GOVERNS:
                ids = [message_id for message_id, _ in expired]
                return _delete_unprotected(conn, dialog_id, ids, context=context)
        return PruneResult()
