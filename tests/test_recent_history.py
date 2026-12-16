import sqlite3
from contextlib import closing
from pathlib import Path

from mcp_telegram.recent_history import accept_window_page, defer_window, is_window_dialog, next_window
from mcp_telegram.sync_db import ensure_sync_schema


def test_windows_rotate_resume_and_ignore_stale_pages(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=7 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,type,last_message_at) VALUES(?,?,100)",
            [(1, "group"), (2, "channel"), (3, "user")],
        )
        conn.executemany(
            "INSERT INTO dialog_listing_observations VALUES(7,?,'returned','completed_directory',1,1)",
            [(1,), (2,), (3,)],
        )
        assert is_window_dialog(conn, 1)
        assert not is_window_dialog(conn, 3)
        first = next_window(conn, min_messages=3, days=1, now=200000)
        assert first is not None and first.dialog_id == 1
        other = next_window(conn, min_messages=3, days=1, now=200000, excluded_revisions=frozenset({(1, 0)}))
        assert other is not None and other.dialog_id == 2
        assert conn.execute("SELECT COUNT(*) FROM recent_history_windows").fetchone() == (0,)
        assert accept_window_page(
            conn, first, message_ids_and_dates=((10, 100), (9, 90)), next_before_message_id=9, now=200000
        )
        assert not accept_window_page(conn, first, message_ids_and_dates=(), next_before_message_id=None, now=200000)
        second = next_window(conn, min_messages=3, days=1, now=200000)
        assert second is not None and second.dialog_id == 2
        defer_window(conn, second, now=200000, access_denied=True, access_cooldown_seconds=604800)
        resumed = next_window(conn, min_messages=3, days=1, now=200001)
        assert resumed is not None and resumed.dialog_id == 1 and resumed.before_message_id == 9
        assert accept_window_page(
            conn, resumed, message_ids_and_dates=((8, 80),), next_before_message_id=None, now=200001
        )
        delayed = next_window(conn, min_messages=3, days=1, now=200002)
        assert delayed is not None and delayed.dialog_id == 2 and delayed.release_at > 200002
        conn.execute("UPDATE dialogs SET last_message_at=101 WHERE dialog_id=1")
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(1,11,101)")
        delayed = next_window(conn, min_messages=3, days=1, now=200002)
        assert delayed is not None and delayed.dialog_id == 2
        conn.execute("UPDATE dialogs SET last_message_at=102 WHERE dialog_id=1")
        gap = next_window(conn, min_messages=3, days=1, now=200002)
        assert gap is not None and gap.stop_at_message_id == 10
        assert accept_window_page(conn, gap, message_ids_and_dates=((20, 102),), next_before_message_id=19, now=200002)
        gap = next_window(conn, min_messages=3, days=1, now=200002)
        assert gap is not None and gap.dialog_id == 1 and gap.before_message_id == 19
        assert not accept_window_page(
            conn, gap, message_ids_and_dates=((19, 102),), next_before_message_id=19, now=200002
        )
        gap = next_window(conn, min_messages=3, days=1, now=200100)
        assert gap is not None and gap.dialog_id == 1 and gap.stop_at_message_id == 10
        assert accept_window_page(conn, gap, message_ids_and_dates=((12, 102),), next_before_message_id=9, now=200100)
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(1,22,102)")
        conn.execute("UPDATE dialogs SET top_message_id=21 WHERE dialog_id=1")
        same_second = next_window(conn, min_messages=3, days=1, now=200101)
        assert same_second is not None and same_second.dialog_id == 1 and same_second.stop_at_message_id == 20
        assert accept_window_page(conn, same_second, message_ids_and_dates=(), next_before_message_id=None, now=200101)
        assert next_window(conn, min_messages=3, days=1, now=200101, dialog_id=1) is None
        changed = next_window(conn, min_messages=5, days=1, now=200101)
        assert changed is not None and changed.dialog_id == 1 and changed.remaining_count == 5


def test_empty_history_does_not_repeat_missing_catalog_head(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=7 WHERE singleton=1")
        conn.execute("INSERT INTO dialogs(dialog_id,type,last_message_at,top_message_id) VALUES(1,'group',100,10)")
        conn.execute("INSERT INTO dialog_listing_observations VALUES(7,1,'returned','completed_directory',1,1)")
        window = next_window(conn, min_messages=3, days=1, now=200000)
        assert window is not None
        assert accept_window_page(conn, window, message_ids_and_dates=(), next_before_message_id=None, now=200000)
        assert next_window(conn, min_messages=3, days=1, now=200001) is None
        conn.execute("UPDATE dialogs SET top_message_id=11 WHERE dialog_id=1")
        window = next_window(conn, min_messages=3, days=1, now=200001)
        assert window is not None and window.before_message_id == 0
        assert accept_window_page(conn, window, message_ids_and_dates=(), next_before_message_id=None, now=200001)
        assert next_window(conn, min_messages=3, days=1, now=200002) is None


def test_new_catalog_head_during_backfill_remains_unchecked(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=7 WHERE singleton=1")
        conn.execute("INSERT INTO dialogs(dialog_id,type,last_message_at,top_message_id) VALUES(1,'group',100,10)")
        conn.execute("INSERT INTO dialog_listing_observations VALUES(7,1,'returned','completed_directory',1,1)")
        first = next_window(conn, min_messages=3, days=1, now=200000)
        assert first is not None
        assert accept_window_page(conn, first, message_ids_and_dates=((10, 100),), next_before_message_id=9, now=200000)
        conn.execute("UPDATE dialogs SET top_message_id=11 WHERE dialog_id=1")
        older = next_window(conn, min_messages=3, days=1, now=200001)
        assert older is not None and older.before_message_id == 9
        assert accept_window_page(conn, older, message_ids_and_dates=(), next_before_message_id=None, now=200001)
        refresh = next_window(conn, min_messages=3, days=1, now=200002)
        assert refresh is not None and refresh.before_message_id == 0 and refresh.stop_at_message_id == 10
