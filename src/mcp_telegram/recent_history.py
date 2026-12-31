"""Durable scheduling for bounded recent dialog history."""

import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

from .telegram_rpc_recovery import RecoveryCause, backoff_seconds

_FROM = """
FROM dialogs d
JOIN dialog_directory_state s ON s.singleton=1 AND s.account_id IS NOT NULL
JOIN dialog_listing_observations l ON l.account_id=s.account_id AND l.dialog_id=d.dialog_id AND l.state='returned'
LEFT JOIN full_history_enrollment f ON f.dialog_id=d.dialog_id
LEFT JOIN synced_dialogs sd ON sd.dialog_id=d.dialog_id
LEFT JOIN recent_history_windows w ON w.account_id=s.account_id AND w.dialog_id=d.dialog_id
WHERE lower(d.type) IN ('group','supergroup','channel','forum','chat')
AND COALESCE(f.enabled,0)=0 AND COALESCE(sd.status,'')!='access_lost'
"""


def is_window_dialog(conn: sqlite3.Connection, dialog_id: int) -> bool:
    return conn.execute("SELECT d.dialog_id " + _FROM + " AND d.dialog_id=?", (dialog_id,)).fetchone() is not None


def is_after_window_head(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> bool:
    """Whether a message is newer than everything the recent window already read from Telegram."""
    return (
        conn.execute(
            "SELECT 1 FROM recent_history_windows w "
            "JOIN dialog_directory_state s ON s.singleton=1 AND s.account_id=w.account_id "
            "WHERE w.dialog_id=? AND w.head<?",
            (dialog_id, message_id),
        ).fetchone()
        is not None
    )


@dataclass(frozen=True)
class Window:
    dialog_id: int
    before_message_id: int
    remaining_count: int
    cutoff: int
    stop_at_message_id: int | None
    account_id: int
    revision: int
    min_messages: int
    days: int
    latest: int | None
    reset: bool
    refresh: bool
    release_at: int
    top_message_id: int | None


def next_window(  # noqa: PLR0913
    conn: sqlite3.Connection,
    *,
    min_messages: int,
    days: int,
    now: int,
    excluded_revisions: frozenset[tuple[int, int]] = frozenset(),
    dialog_id: int | None = None,
    access_probe_enabled: bool = True,
) -> Window | None:
    retry = (
        "CASE WHEN w.retry_at=9223372036854775807 THEN 0 ELSE COALESCE(w.retry_at,0) END"
        if access_probe_enabled
        else "COALESCE(w.retry_at,0)"
    )
    candidates = (
        "SELECT d.dialog_id, s.account_id, d.last_message_at, w.min_messages, w.days, w.cursor, w.message_count, w.cutoff, w.revision, w.complete, w.stop_at, w.head, "
        + retry
        + ", d.top_message_id "
        + _FROM
    )
    if dialog_id is not None:
        candidates += " AND d.dialog_id=?"
    if excluded_revisions:
        candidates += (
            " AND (d.dialog_id, COALESCE(w.revision,0)) NOT IN (" + ",".join("(?,?)" for _ in excluded_revisions) + ")"
        )
    candidates += (
        " AND (w.dialog_id IS NULL OR w.min_messages!=? OR w.days!=? OR w.complete=0 OR (d.last_message_at IS NOT w.last_message_at AND d.last_message_at > COALESCE((SELECT m.sent_at FROM messages m WHERE m.dialog_id=d.dialog_id ORDER BY m.sent_at DESC LIMIT 1),0)) OR (d.top_message_id > COALESCE(w.head,0) AND d.top_message_id IS NOT w.checked_top_id AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.dialog_id=d.dialog_id AND m.message_id=d.top_message_id))) ORDER BY "
        + retry
        + ">?, CASE WHEN "
        + retry
        + ">? THEN "
        + retry
        + " ELSE 0 END, COALESCE(w.served,0),d.dialog_id LIMIT 1"
    )
    row = cast(
        tuple[
            int,
            int,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
        ]
        | None,
        conn.execute(
            candidates,
            (
                *(() if dialog_id is None else (dialog_id,)),
                *(value for pair in sorted(excluded_revisions) for value in pair),
                min_messages,
                days,
                now,
                now,
            ),
        ).fetchone(),
    )
    if row is None:
        return None
    return _window_from_row(row, min_messages=min_messages, days=days, now=now)


def _window_from_row(
    row: tuple[
        int,
        int,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
        int | None,
    ],
    *,
    min_messages: int,
    days: int,
    now: int,
) -> Window:
    dialog, account, latest, old_min, old_days, cursor, count, cutoff, revision, complete, stop, head, retry = row[:-1]
    reset = _needs_reset(revision, old_min, old_days, min_messages, days)
    refresh = not reset and bool(complete)
    return Window(
        dialog,
        0 if reset or refresh else cursor or 0,
        _remaining(reset, min_messages, count),
        now - int(timedelta(days=days).total_seconds()) if reset or refresh else cast(int, cutoff),
        _stop_boundary(reset, refresh, head, stop),
        account,
        revision or 0,
        min_messages,
        days,
        latest,
        reset,
        refresh,
        0 if reset else retry or 0,
        row[-1],
    )


def _needs_reset(revision: int | None, old_min: int | None, old_days: int | None, min_messages: int, days: int) -> bool:
    return revision is None or old_min != min_messages or old_days != days


def _remaining(reset: bool, minimum: int, count: int | None) -> int:
    return minimum if reset else max(0, minimum - (count or 0))


def _stop_boundary(reset: bool, refresh: bool, head: int | None, stop: int | None) -> int | None:
    return None if reset else (head if refresh else stop)


def _prepare(conn: sqlite3.Connection, window: Window) -> bool:
    if not is_window_dialog(conn, window.dialog_id):
        return False
    current = cast(
        tuple[int | None, int | None] | None,
        conn.execute(
            "SELECT w.revision,d.last_message_at FROM dialogs d JOIN dialog_directory_state s ON s.singleton=1 AND s.account_id=? LEFT JOIN recent_history_windows w ON w.dialog_id=d.dialog_id AND w.account_id=s.account_id WHERE d.dialog_id=?",
            (window.account_id, window.dialog_id),
        ).fetchone(),
    )
    if current is None or (current[0] or 0) != window.revision:
        return False
    if (window.reset or window.refresh) and current[1] != window.latest:
        return False
    if window.reset:
        conn.execute(
            "INSERT INTO recent_history_windows(account_id,dialog_id,last_message_at,min_messages,days,cutoff,cursor,message_count,oldest_at,complete,retry_at,served,revision) VALUES(?,?,?,?,?,?,0,0,NULL,0,0,0,0) ON CONFLICT(account_id,dialog_id) DO UPDATE SET last_message_at=excluded.last_message_at,min_messages=excluded.min_messages,days=excluded.days,cutoff=excluded.cutoff,cursor=0,message_count=0,oldest_at=NULL,complete=0,retry_at=0,head=NULL,stop_at=NULL,resume_cursor=NULL,resume_complete=NULL",
            (window.account_id, window.dialog_id, window.latest, window.min_messages, window.days, window.cutoff),
        )
    elif window.refresh:
        conn.execute(
            "UPDATE recent_history_windows SET last_message_at=?, cutoff=?, cursor=0, stop_at=head, resume_cursor=cursor, resume_complete=complete, complete=0 WHERE account_id=? AND dialog_id=?",
            (window.latest, window.cutoff, window.account_id, window.dialog_id),
        )
    return True


def accept_window_page(
    conn: sqlite3.Connection,
    window: Window,
    *,
    message_ids_and_dates: tuple[tuple[int, int], ...],
    next_before_message_id: int | None,
    now: int,
) -> bool:
    if (
        next_before_message_id is not None
        and window.before_message_id
        and next_before_message_id >= window.before_message_id
    ):
        defer_window(conn, window, now=now, access_denied=False)
        return False
    if not _prepare(conn, window):
        return False
    row = cast(
        tuple[int, int, int | None, int | None, int | None, int | None, int, int] | None,
        conn.execute(
            "SELECT message_count, min_messages, oldest_at, stop_at, resume_cursor, resume_complete, cutoff, cursor FROM recent_history_windows WHERE account_id=? AND dialog_id=? AND revision=? AND account_id=(SELECT account_id FROM dialog_directory_state WHERE singleton=1)",
            (window.account_id, window.dialog_id, window.revision),
        ).fetchone(),
    )
    if row is None:
        return False
    next_cursor, count, oldest, complete, head, reached = _page_progress(
        row, message_ids_and_dates, next_before_message_id
    )
    conn.execute(
        "UPDATE recent_history_windows SET cursor=?, message_count=?, oldest_at=?, complete=?, failure_stage=0, checked_top_id=CASE WHEN ? THEN ? ELSE checked_top_id END, served=(SELECT COALESCE(MAX(served),0)+1 FROM recent_history_windows), revision=revision+1, head=COALESCE(?,head), stop_at=CASE WHEN ? THEN NULL ELSE stop_at END, resume_cursor=CASE WHEN ? THEN NULL ELSE resume_cursor END, resume_complete=CASE WHEN ? THEN NULL ELSE resume_complete END WHERE account_id=? AND dialog_id=? AND revision=?",
        (
            next_cursor,
            count,
            oldest,
            int(complete),
            window.before_message_id == 0,
            window.top_message_id,
            head,
            reached,
            reached,
            reached,
            window.account_id,
            window.dialog_id,
            window.revision,
        ),
    )
    return True


def _page_progress(
    row: tuple[int, int, int | None, int | None, int | None, int | None, int, int],
    messages: tuple[tuple[int, int], ...],
    next_id: int | None,
) -> tuple[int, int, int | None, bool, int | None, bool]:
    count, minimum, oldest, stop, resume_cursor, resume_complete, cutoff, cursor = row
    fresh = _fresh_messages(messages, stop)
    count += len(fresh)
    dates = [date for _, date in fresh]
    if oldest is not None:
        dates.append(oldest)
    oldest = min(dates, default=None)
    reached = _reached_stop(stop, next_id)
    complete = stop is None and _complete(next_id, count, minimum, oldest, cutoff)
    next_cursor = next_id or 0
    if reached:
        next_cursor, complete = resume_cursor or 0, bool(resume_complete)
    head = max((mid for mid, _ in fresh), default=None) if cursor == 0 else None
    return next_cursor, count, oldest, complete, head, reached


def _reached_stop(stop: int | None, next_id: int | None) -> bool:
    return stop is not None and (next_id is None or next_id <= stop)


def _fresh_messages(messages: tuple[tuple[int, int], ...], stop: int | None) -> tuple[tuple[int, int], ...]:
    return tuple((mid, date) for mid, date in messages if stop is None or mid > stop)


def _complete(next_id: int | None, count: int, minimum: int, oldest: int | None, cutoff: int) -> bool:
    return next_id is None or (count >= minimum and oldest is not None and oldest <= cutoff)


def defer_window(
    conn: sqlite3.Connection,
    window: Window,
    *,
    now: int,
    access_denied: bool,
    access_cooldown_seconds: int | None = None,
) -> None:
    if not _prepare(conn, window):
        return
    stage = cast(
        tuple[int],
        conn.execute(
            "SELECT failure_stage FROM recent_history_windows WHERE account_id=? AND dialog_id=?",
            (window.account_id, window.dialog_id),
        ).fetchone(),
    )[0]
    retry = (
        (now + access_cooldown_seconds if access_cooldown_seconds is not None else 2**63 - 1)
        if access_denied
        else now + backoff_seconds(RecoveryCause.TRANSIENT, stage)
    )
    conn.execute(
        "UPDATE recent_history_windows SET retry_at=?, failure_stage=failure_stage+1, served=(SELECT COALESCE(MAX(served),0)+1 FROM recent_history_windows), revision=revision+1 WHERE account_id=? AND dialog_id=? AND revision=?",
        (
            retry,
            window.account_id,
            window.dialog_id,
            window.revision,
        ),
    )
