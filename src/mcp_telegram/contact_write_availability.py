"""SQLite availability for native contact and contact-note writes."""

import sqlite3
from typing import Literal


def has_unresolved_peer_operation(
    conn: sqlite3.Connection, account_id: object, entity_id: object, *, domain: Literal["contact", "contact_note"]
) -> bool:
    table = "contact_operation_receipts" if domain == "contact" else "contact_note_operation_receipts"
    return (
        conn.execute(
            f"SELECT 1 FROM {table} WHERE account_id=? AND entity_id=? "
            "AND (outcome='pending' OR (outcome='unknown' AND verification!='observed_after_unknown')) LIMIT 1",
            (account_id, entity_id),
        ).fetchone()
        is not None
    )


