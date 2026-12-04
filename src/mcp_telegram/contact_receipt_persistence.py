"""Shared terminal persistence for contact and contact-note receipts."""

import sqlite3
from typing import Literal, cast

from .observation_order import allocate_observation_order


def _table(domain: Literal["contact", "contact_note"]) -> str:
    if domain == "contact":
        return "contact_operation_receipts"
    if domain == "contact_note":
        return "contact_note_operation_receipts"
    raise ValueError("invalid receipt domain")


def record_terminal(
    conn: sqlite3.Connection,
    domain: Literal["contact", "contact_note"],
    binding: tuple[object, ...],
    attempt_id: str,
    outcome: str,
) -> bool:
    table = _table(domain)
    where = (
        "account_id=? AND operation_key=? AND dc_id=? AND key_id=? "
        "AND action=? AND entity_id=? AND semantic_fingerprint=? AND binding_revision=?"
    )
    row = cast(
        tuple[object, ...] | None,
        conn.execute(f"SELECT outcome FROM {table} WHERE {where} AND attempt_id=?", (*binding, attempt_id)).fetchone(),
    )
    if row is None or row[0] not in {"pending", "acknowledged", "unknown", "rejected"}:
        return False
    if row[0] != "pending":
        return True
    return (
        conn.execute(
            f"UPDATE {table} SET outcome=?,terminal_revision=terminal_revision+1, "
            f"terminal_observation_order=? WHERE {where} AND attempt_id=? AND outcome='pending'",
            (outcome, allocate_observation_order(conn), *binding, attempt_id),
        ).rowcount
        == 1
    )


def recover_pending(
    conn: sqlite3.Connection, domain: Literal["contact", "contact_note"], identity: tuple[int, int, str]
) -> int:
    table = _table(domain)
    if (
        conn.execute(
            f"SELECT 1 FROM {table} WHERE outcome='pending' AND account_id=? AND dc_id=? AND key_id=? LIMIT 1",
            identity,
        ).fetchone()
        is None
    ):
        return 0
    return conn.execute(
        f"UPDATE {table} SET outcome='unknown',terminal_revision=terminal_revision+1, "
        "terminal_observation_order=? WHERE outcome='pending' AND account_id=? AND dc_id=? AND key_id=?",
        (allocate_observation_order(conn), *identity),
    ).rowcount
