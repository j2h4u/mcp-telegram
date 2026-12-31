"""Retention of messages delivered from chats the account is not a member of."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from .hydration_queue import HydrationPriority
from .message_contracts import ExtractedMessage
from .message_expiry import RetentionPolicy, RetentionVerdict, mark_message
from .messages.sqlite_bundle import insert_messages_with_fts, read_message_text
from .reactions.contracts import ReactionAggregateSource
from .sync_transactions import require_write_transaction

_POLICY = "non_member"
_DIRECTORY_EVIDENCE_MAX_AGE_S = 24 * 60 * 60

# Membership (which a recent window requires) or an enabled full history keeps every message.
_KEEPS_HISTORY_SQL = (
    "SELECT 1 FROM dialog_listing_observations l JOIN dialog_directory_state s "
    "ON s.singleton=1 AND s.account_id=l.account_id WHERE l.dialog_id=:dialog AND l.state='returned' "
    "UNION ALL SELECT 1 FROM full_history_enrollment WHERE dialog_id=:dialog AND enabled=1"
)
_ACCEPTS_SQL = (
    "SELECT 1 FROM dialog_directory_state WHERE singleton=1 AND account_id IS NOT NULL "
    f"AND NOT EXISTS ({_KEEPS_HISTORY_SQL})"
)


# A directory listing shows that the account is not a member only if it started after the
# messages arrived, so a chat joined meanwhile is in it.
_LISTED_SINCE_SQL = (
    "SELECT 1 FROM dialog_directory_publication p JOIN dialog_directory_state s "
    "ON s.singleton=1 AND s.account_id=p.account_id WHERE p.singleton=1 "
    "AND p.observation_completed_at IS NOT NULL AND p.observation_started_at>:newest AND p.observation_started_at>=:oldest"
)


def _verdict(conn: sqlite3.Connection, dialog_id: int, newest_marked_at: int, now: int) -> RetentionVerdict:
    if conn.execute(_KEEPS_HISTORY_SQL, {"dialog": dialog_id}).fetchone() is not None:
        return RetentionVerdict.RELEASED
    evidence = {"newest": newest_marked_at, "oldest": now - _DIRECTORY_EVIDENCE_MAX_AGE_S}
    if conn.execute(_LISTED_SINCE_SQL, evidence).fetchone() is None:
        return RetentionVerdict.UNKNOWN
    return RetentionVerdict.GOVERNS


def non_member_policy(retention: timedelta) -> RetentionPolicy:
    return RetentionPolicy(_POLICY, retention, _verdict)


def accepts_transient_history(conn: sqlite3.Connection, dialog_id: int) -> bool:
    """Whether foreign messages of this dialog are stored for a limited time only."""
    return (
        dialog_id < 0
        and conn.execute(_ACCEPTS_SQL, {"dialog": dialog_id}).fetchone() is not None
        and conn.execute(
            "SELECT 1 FROM synced_dialogs WHERE dialog_id=? AND status='access_lost'", (dialog_id,)
        ).fetchone()
        is None
    )


def store_transient_message(
    conn: sqlite3.Connection, extracted: ExtractedMessage, *, received_at: int, reaction_observed_at: int | None = None
) -> None:
    """Store a delivered foreign message and mark it in the same transaction.

    An own message or an already retained one is left alone, so it is never marked.
    """
    require_write_transaction(conn)
    dialog_id, message_id = extracted.message.dialog_id, extracted.message.message_id
    if extracted.message.out or read_message_text(conn, dialog_id, message_id).found:
        return
    written = insert_messages_with_fts(
        conn,
        [extracted],
        priority=HydrationPriority.FOREGROUND,
        reaction_source=ReactionAggregateSource.REALTIME_MESSAGE,
        reaction_observed_at=reaction_observed_at,
    )
    if written.accepted_count:
        mark_message(conn, dialog_id, message_id, policy=_POLICY, marked_at=received_at)
