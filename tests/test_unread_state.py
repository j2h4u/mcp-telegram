import sqlite3
from contextlib import closing
from pathlib import Path

from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.unread_state import apply_unread_facts


def test_unread_fields_keep_independent_order_and_exact_false(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn:
        with write_transaction(conn):
            apply_unread_facts(
                conn, 1, observed_at=100, unread_count=3, unread_mark=True, create_missing=True, observation_order=2
            )
            apply_unread_facts(conn, 1, observed_at=200, unread_count=0, observation_order=1)
            apply_unread_facts(conn, 1, observed_at=300, unread_mark=False, observation_order=3)
        assert conn.execute(
            "SELECT unread_count,unread_count_observed_at,unread_mark,unread_mark_observed_at FROM dialogs WHERE dialog_id=1"
        ).fetchone() == (3, 100, 0, 300)
