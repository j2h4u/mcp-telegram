"""SQLite storage checks for Telethon session recovery."""

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from telethon.sessions import SQLiteSession  # type: ignore[import-untyped]

from .sync_transactions import write_transaction


def is_session_full(error: BaseException | None) -> bool:
    return isinstance(error, sqlite3.Error) and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL


def probe_session_write(session: SQLiteSession) -> bool:
    """Prove filesystem and session writes work before restarting."""
    try:
        path = Path(session.filename).resolve()
        with tempfile.TemporaryFile(dir=path.parent) as probe:
            probe.write(bytes(65536))
            probe.flush()
            os.fsync(probe.fileno())
        session.close()
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)) as db:
            with write_transaction(db):
                db.execute("UPDATE version SET version = version")
        return True
    except OSError, sqlite3.Error:
        return False
