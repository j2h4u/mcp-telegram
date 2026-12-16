"""Persist exact history acquisition results alongside local message facts."""

import sqlite3
from dataclasses import dataclass
from typing import cast


@dataclass(frozen=True)
class HistoryReceipt:
    count: int
    next_before_message_id: int | None
    depends_on_last_message: bool = False


def load_history_receipt(conn: sqlite3.Connection, *, dialog_id: int, request_key: str) -> HistoryReceipt | None:
    row = cast(
        tuple[int, int | None, int] | None,
        conn.execute(
            "SELECT r.count, r.next_before_message_id, r.depends_on_last_message FROM history_receipts r "
            "JOIN dialogs d ON d.dialog_id=r.dialog_id AND (NOT r.depends_on_last_message OR d.last_message_at IS r.last_message_at) "
            "WHERE r.dialog_id=? AND r.request_key=?",
            (dialog_id, request_key),
        ).fetchone(),
    )
    return None if row is None else HistoryReceipt(row[0], row[1], bool(row[2]))


def save_history_receipt(
    conn: sqlite3.Connection, *, dialog_id: int, request_key: str, receipt: HistoryReceipt
) -> None:
    conn.execute(
        "INSERT INTO history_receipts(dialog_id, request_key, count, next_before_message_id, depends_on_last_message, last_message_at) "
        "SELECT dialog_id, ?, ?, ?, ?, last_message_at FROM dialogs WHERE dialog_id=? "
        "ON CONFLICT(dialog_id, request_key) DO UPDATE SET count=excluded.count, "
        "next_before_message_id=excluded.next_before_message_id, depends_on_last_message=excluded.depends_on_last_message, last_message_at=excluded.last_message_at",
        (request_key, receipt.count, receipt.next_before_message_id, receipt.depends_on_last_message, dialog_id),
    )
