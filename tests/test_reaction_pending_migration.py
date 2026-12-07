"""Upgrade reaction detail receipts and preserve their published evidence."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

import mcp_telegram.sync_db as sync_db
from mcp_telegram.sync_db import ensure_sync_schema


def test_pending_migration_repairs_only_inconsistent_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sync.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 109)
        ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        for message_id, count, visible in (
            (1, 1, 1),
            (2, 1, 1),
            (3, 0, 1),
            (4, 1, 0),
            (5, 0, 1),
            (6, 1, 1),
            (7, 1, 1),
            (8, 1, 1),
            (9, 1, 1),
            (10, 0, 0),
        ):
            conn.execute(
                "INSERT INTO message_reaction_aggregate_state "
                "(dialog_id,message_id,generation,observed_at,observation_sequence,source,source_rank,"
                "aggregate_row_count,can_see_list) VALUES (1,?,2,10,?,'history',1,?,?)",
                (message_id, message_id, count, visible),
            )
        for message_id, generation, status, retry in (
            (1, 2, "partial", 50),
            (2, 1, "complete", None),
            (3, 1, "partial", 70),
            (4, 1, "complete", None),
            (7, 3, "complete", None),
            (8, 1, "unavailable", None),
            (9, 1, "partial", 90),
            (10, 1, "partial", 90),
        ):
            conn.execute(
                "INSERT INTO message_reaction_event_status "
                "(dialog_id,message_id,aggregate_generation,detail_generation,display_generation,"
                "published_generation,checked_at,status,returned_count,staged_count,next_offset,next_attempt_at) "
                "VALUES (1,?,?,1,1,1,4,?,1,1,'page',?)",
                (message_id, generation, status, retry),
            )
        conn.execute("UPDATE message_reaction_event_status SET failure_kind='access_lost' WHERE message_id=8")
        for message_id in range(1, 11):
            for display in (0, 1):
                conn.execute(
                    "INSERT INTO message_reaction_events "
                    "(dialog_id,message_id,reactor_id,emoji,fetched_at,detail_generation,display_generation) "
                    "VALUES (1,?,?, '👍', 1, 1, ?)",
                    (message_id, 100 + display, display),
                )
        conn.execute(
            "UPDATE message_reaction_event_status SET display_generation=3,published_generation=3 WHERE message_id=7"
        )
        conn.execute(
            "UPDATE message_reaction_events SET detail_generation=3,display_generation=3 WHERE message_id=7 AND display_generation=1"
        )
        valid = cast(
            tuple[object, ...] | None,
            conn.execute("SELECT * FROM message_reaction_event_status WHERE message_id=1").fetchone(),
        )
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT * FROM message_reaction_event_status WHERE message_id=1").fetchone() == valid
        assert conn.execute(
            "SELECT message_id,aggregate_generation,status,display_generation,next_offset,next_attempt_at,failure_kind "
            "FROM message_reaction_event_status ORDER BY message_id"
        ).fetchall() == [
            (1, 2, "partial", 1, "page", 50, None),
            (2, 2, "stale", 1, None, 10, None),
            (3, 2, "unavailable", 1, None, 70, None),
            (4, 2, "unavailable", 2, None, None, "visibility_unavailable"),
            (5, 2, "complete", 2, None, None, None),
            (6, 2, "stale", 1, None, 10, None),
            (7, 2, "stale", 3, None, 10, None),
            (8, 2, "unavailable", 1, None, None, "access_lost"),
            (9, 2, "unavailable", 1, None, 90, None),
            (10, 2, "complete", 2, None, None, None),
        ]
        assert conn.execute(
            "SELECT message_id,display_generation FROM message_reaction_events ORDER BY message_id,display_generation"
        ).fetchall() == [(1, 0), (1, 1), (2, 1), (3, 1), (6, 1), (7, 3), (8, 1), (9, 1)]
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_reaction_detail_pending_due'"
        ).fetchone() == ("idx_reaction_detail_pending_due",)
    ensure_sync_schema(path)
