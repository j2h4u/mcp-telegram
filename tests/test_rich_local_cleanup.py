"""The obsolete rich queue cleanup is an atomic schema transition."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram import sync_db


@pytest.mark.parametrize("completed", [False, True])
def test_upgrade_preserves_current_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed: bool) -> None:
    path = tmp_path / "sync.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 107)
        sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at,text,edit_date,rich_message) VALUES(1,?,?, '',?,?)",
            [
                (1, 1, None, None),
                (2, 1777593600, None, None),
                (3, 1, 1777593600, None),
                (4, 1, None, '{"part":true}'),
                (5, 1, None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO hydration_jobs(kind,dialog_id,message_id,due_at,priority) VALUES('rich_composition',1,?,1,?)",
            [(1, 0), (2, 0), (3, 0), (4, 0), (5, 1)],
        )
        conn.execute(
            "INSERT INTO daemon_state(key,value) VALUES('rich_composition_hydration_cursor',?)",
            (json.dumps({"cursor": [5, 1, 3], "done": False, "cleanup_done": completed, "cleanup_cursor": [1, 2]}),),
        )
        if completed:
            conn.execute(
                "CREATE TRIGGER forbid_cleanup BEFORE DELETE ON hydration_jobs BEGIN SELECT RAISE(ABORT,'unexpected cleanup'); END"
            )
    sync_db.ensure_sync_schema(path)
    sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT message_id FROM hydration_jobs ORDER BY message_id").fetchall() == [
            (i,) for i in (range(1, 6) if completed else range(2, 6))
        ]
        row = cast(
            tuple[str],
            conn.execute("SELECT value FROM daemon_state WHERE key='rich_composition_hydration_cursor'").fetchone(),
        )
        state = cast(dict[str, object], json.loads(row[0]))
        assert state == {"cursor": [5, 1, 3], "done": False}
        assert conn.execute("SELECT count(*) FROM messages").fetchone() == (5,)


def test_failed_upgrade_rolls_back_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sync.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 107)
        sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(1,1,1,'kept')")
        conn.execute(
            "INSERT INTO hydration_jobs(kind,dialog_id,message_id,due_at,priority) VALUES('rich_composition',1,1,1,0)"
        )
        conn.execute(
            "CREATE TRIGGER fail_cleanup BEFORE DELETE ON hydration_jobs BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="fail"):
        sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM hydration_jobs").fetchone() == (1,)
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone() == (107,)
        conn.execute("DROP TRIGGER fail_cleanup")
    sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM hydration_jobs").fetchone() == (0,)
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone() == (sync_db._CURRENT_SCHEMA_VERSION,)
