"""Read-only SQLite queries for the Telegram folder projection."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Sequence
from typing import Protocol, cast, overload

from ..unread_rule import has_unread_activity

_UnreadFacts = tuple[int | None, int | None, int | None, int | None]


class FolderReadCursor(Protocol):
    def fetchall(self) -> object: ...

    def fetchone(self) -> object | None: ...


class FolderReadConnection(Protocol):
    @overload
    def execute(self, sql: str, /) -> FolderReadCursor: ...

    @overload
    def execute(self, sql: str, _: tuple[object, ...], /) -> FolderReadCursor: ...


def _missing_table(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc)


def _state_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def folder_snapshot(
    conn: FolderReadConnection,
    *,
    stale_after_seconds: int,
    account_id: int | None,
    now: int | None = None,
) -> dict[str, object]:
    """Read compact folder projection health metadata without local writes."""
    values = _folder_state_values(conn)
    if account_id is None or _state_int(values.get("account_id")) != account_id:
        return _unavailable_snapshot()
    generation = _state_int(values.get("canonical_generation"))
    completed_at = _state_int(values.get("completed_at"))
    current = int(time.time() if now is None else now)
    age = _folder_receipt_age(values, current)
    complete = (
        generation is not None
        and completed_at is not None
        and values.get("coverage_status") == "complete"
        and age is not None
    )
    return {
        "generation": generation,
        "status": _snapshot_status(complete, age, min(stale_after_seconds, 900)),
        "completed_at": completed_at,
        "age_seconds": age,
        "complete": complete,
    }


def _unavailable_snapshot() -> dict[str, object]:
    return {"generation": None, "status": "unavailable", "completed_at": None, "age_seconds": None, "complete": False}


def _folder_receipt_age(values: dict[str, str | None], now: int) -> int | None:
    rule_started = _state_int(values.get("rule_observation_started_at"))
    directory_started = _state_int(values.get("canonical_observed_at"))
    if rule_started is None or directory_started is None:
        return None
    return max(0, now - rule_started, now - directory_started)


def _folder_state_values(conn: FolderReadConnection) -> dict[str, str | None]:
    values: dict[str, str | None] = {}
    try:
        rows = cast(
            list[tuple[object, object, object, object, object, object]],
            conn.execute(
                "SELECT canonical_generation,completed_at,coverage_status,rule_observation_started_at,canonical_observed_at,account_id "
                "FROM telegram_folder_projection_state WHERE singleton=1"
            ).fetchall(),
        )
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        rows = []
    if rows:
        generation, completed_at, coverage_status, rule_started_at, canonical_observed_at, account_id = rows[0]
        values.update(
            {
                "canonical_generation": None if generation is None else str(generation),
                "account_id": None if account_id is None else str(account_id),
                "completed_at": None if completed_at is None else str(completed_at),
                "coverage_status": None if coverage_status is None else str(coverage_status),
                "rule_observation_started_at": None if rule_started_at is None else str(rule_started_at),
                "canonical_observed_at": None if canonical_observed_at is None else str(canonical_observed_at),
            }
        )
    return values


def _snapshot_status(complete: bool, age: int | None, stale_after_seconds: int) -> str:
    if not complete:
        return "unavailable"
    if age is not None and age >= stale_after_seconds:
        return "stale"
    return "fresh"


def folder_summaries(conn: FolderReadConnection, *, account_id: int | None) -> list[dict[str, object]]:
    """Return one compact structural summary per Telegram folder."""
    if account_id is None:
        return []
    try:
        rows = cast(
            list[tuple[int, str, int, str | None, int, int | None, int]],
            conn.execute(
                """SELECT f.folder_id,
                          f.title,
                          COUNT(fm.dialog_id),
                          CASE WHEN COUNT(fm.dialog_id) <> COUNT(d.unread_count) THEN NULL ELSE json_group_array(json_array(d.unread_count, d.unread_mark, d.unread_mentions_count, d.unread_reactions_count)) END,
                          CASE WHEN COUNT(fm.dialog_id) <> COUNT(d.unread_count) THEN NULL ELSE COALESCE(SUM(d.unread_count), 0) END,
                          MAX(d.last_message_at),
                          (SELECT COUNT(*) FROM telegram_folder_local_members unknown
                           WHERE unknown.namespace=f.namespace AND unknown.folder_id=f.folder_id AND unknown.state='unknown')
                   FROM telegram_folder_rules AS f
                   LEFT JOIN telegram_folder_local_members AS fm ON fm.namespace=f.namespace AND fm.folder_id=f.folder_id AND fm.state='present'
                   LEFT JOIN dialogs AS d ON d.dialog_id = fm.dialog_id
                   WHERE f.deleted=0 AND f.catalog_member IS NOT 0 AND f.account_id=? AND f.account_id=(
                       SELECT account_id FROM telegram_folder_projection_state WHERE singleton=1)
                   GROUP BY f.namespace, f.folder_id, f.title, f.source_position
                   ORDER BY f.source_position IS NULL,f.source_position,
                     COALESCE((SELECT CAST(j.key AS INTEGER) FROM json_each((SELECT filter_order_json FROM
                       telegram_folder_projection_state WHERE singleton=1)) j WHERE CAST(j.value AS INTEGER)=f.folder_id),2147483647),
                     f.folder_id""",
                (account_id,),
            ).fetchall(),
        )
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return []
    return [
        {
            "id": int(folder_id),
            "title": str(title),
            "dialog_count": int(dialog_count),
            "unread_dialog_count": None
            if member_facts is None
            else sum(has_unread_activity(*facts) for facts in cast(list[_UnreadFacts], json.loads(member_facts))),
            "unread_count": None if unread_count is None else int(unread_count),
            "last_message_at": None if last_message_at is None else int(last_message_at),
            "unknown_membership_count": int(unknown_membership_count),
        }
        for folder_id, title, dialog_count, member_facts, unread_count, last_message_at, unknown_membership_count in rows
    ]


def folders_by_dialog(
    conn: FolderReadConnection, dialog_ids: Sequence[int] | None = None, *, account_id: int | None
) -> dict[int, list[dict[str, object]]]:
    result: dict[int, list[dict[str, object]]] = {}
    if account_id is None:
        return result
    try:
        rows = cast(
            list[tuple[int, str, int]],
            conn.execute(
                """SELECT f.folder_id, f.title, m.dialog_id
                   FROM telegram_folder_rules AS f
                   JOIN telegram_folder_local_members AS m ON m.namespace=f.namespace AND m.folder_id=f.folder_id
                   WHERE m.state='present'
                   AND f.deleted=0 AND f.catalog_member IS NOT 0 AND f.account_id=? AND f.account_id=(
                       SELECT account_id FROM telegram_folder_projection_state WHERE singleton=1)
                   AND (? IS NULL OR m.dialog_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)))
                   ORDER BY f.source_position, m.pin_position IS NULL, m.pin_position, m.dialog_id""",
                (
                    account_id,
                    json.dumps(dialog_ids) if dialog_ids is not None else None,
                    json.dumps(dialog_ids) if dialog_ids is not None else None,
                ),
            ).fetchall(),
        )
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        return result
    for folder_id, title, dialog_id in rows:
        result.setdefault(int(dialog_id), []).append({"id": int(folder_id), "title": str(title)})
    return result


def dialog_placement(conn: FolderReadConnection, dialog_id: int, *, account_id: int | None) -> dict[str, object]:
    try:
        archived_row = cast(
            tuple[int] | None, conn.execute("SELECT archived FROM dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone()
        )
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        archived_row = None
    try:
        rows = cast(
            list[tuple[int, str]],
            conn.execute(
                """SELECT f.folder_id, f.title FROM telegram_folder_rules AS f
               JOIN telegram_folder_local_members AS m ON m.namespace=f.namespace AND m.folder_id=f.folder_id
               WHERE m.dialog_id = ? AND m.state='present' AND f.deleted=0 AND f.catalog_member IS NOT 0 AND f.account_id=?
               AND f.account_id=(SELECT account_id FROM telegram_folder_projection_state WHERE singleton=1)
               ORDER BY f.source_position""",
                (dialog_id, account_id),
            ).fetchall(),
        )
    except sqlite3.OperationalError as exc:
        if not _missing_table(exc):
            raise
        rows = []
    return {
        "archived": bool(archived_row[0]) if archived_row is not None and archived_row[0] is not None else None,
        "folders": [{"id": int(row[0]), "title": str(row[1])} for row in rows],
    }
