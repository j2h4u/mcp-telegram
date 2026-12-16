import sqlite3
from contextlib import closing
from pathlib import Path

from mcp_telegram.history_receipts import HistoryReceipt, load_history_receipt, save_history_receipt
from mcp_telegram.sync_db import ensure_sync_schema


def test_receipts_follow_history_and_caller_transaction(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO dialogs(dialog_id, last_message_at) VALUES (1, 10)")
        conn.execute("INSERT INTO messages(dialog_id, message_id, sent_at) VALUES (1, 2, 10)")
        conn.commit()
        receipt = HistoryReceipt(1, 2, True)
        save_history_receipt(conn, dialog_id=1, request_key="a", receipt=receipt)
        assert load_history_receipt(conn, dialog_id=1, request_key="a") == receipt
        assert load_history_receipt(conn, dialog_id=1, request_key="b") is None
        conn.rollback()
        assert load_history_receipt(conn, dialog_id=1, request_key="a") is None
        save_history_receipt(conn, dialog_id=1, request_key="a", receipt=receipt)
        conn.execute("UPDATE dialogs SET last_message_at=11 WHERE dialog_id=1")
        assert load_history_receipt(conn, dialog_id=1, request_key="a") is None
        conn.execute("UPDATE dialogs SET last_message_at=10 WHERE dialog_id=1")
        assert load_history_receipt(conn, dialog_id=1, request_key="a") is None
        stable = HistoryReceipt(1, 2)
        save_history_receipt(conn, dialog_id=1, request_key="b", receipt=stable)
        conn.execute("UPDATE dialogs SET last_message_at=12 WHERE dialog_id=1")
        assert load_history_receipt(conn, dialog_id=1, request_key="b") == stable
        save_history_receipt(conn, dialog_id=1, request_key="a", receipt=receipt)
        conn.execute("DELETE FROM messages WHERE dialog_id=1")
        assert load_history_receipt(conn, dialog_id=1, request_key="a") is None
        conn.execute("INSERT INTO messages(dialog_id, message_id, sent_at) VALUES (1, 2, 10)")
        save_history_receipt(conn, dialog_id=1, request_key="a", receipt=receipt)
        conn.execute("UPDATE messages SET is_deleted=1 WHERE dialog_id=1 AND message_id=2")
        assert load_history_receipt(conn, dialog_id=1, request_key="a") is None


def test_upgrade_from_previous_schema(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER history_receipts_message_delete")
        conn.execute("DROP TRIGGER history_receipts_message_deleted")
        conn.execute("DROP TRIGGER history_receipts_dialog_delete")
        conn.execute("DROP TRIGGER history_receipts_dialog_update")
        conn.execute("DROP TABLE history_receipts")
        conn.execute("DROP TABLE recent_history_windows")
        conn.execute("ALTER TABLE dialogs DROP COLUMN top_message_id")
        conn.execute("DELETE FROM schema_version WHERE version>=113")
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (114,)
        assert conn.execute("SELECT COUNT(*) FROM history_receipts").fetchone() == (0,)
