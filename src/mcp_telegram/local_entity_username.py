"""Exact local username lookup against canonical entities."""

import sqlite3
from typing import cast


def local_username_candidates(conn: sqlite3.Connection, username: str) -> tuple[int, ...]:
    rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT id FROM entities WHERE username = ? COLLATE NOCASE ORDER BY id LIMIT 10", (username,)
        ).fetchall(),
    )
    return tuple(row[0] for row in rows)
