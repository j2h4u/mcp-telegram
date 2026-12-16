"""Session-write recovery only reconstructs a failed update lifecycle."""

import asyncio
import sqlite3
from pathlib import Path

import pytest
from telethon.sessions import SQLiteSession

from mcp_telegram import telegram_session_storage
from tests.test_telegram_rpc import _gate, _reset_process_policy, _scripted_authenticator  # noqa: F401


@pytest.mark.asyncio
async def test_restart_requires_full_error_and_completed_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate(initially_ready=False)
    session = SQLiteSession(str(tmp_path / "session"))
    session.close()
    monkeypatch.setattr(gate, "session", session)
    error = sqlite3.OperationalError("full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    gate._updates_error = error
    pending = asyncio.create_task(asyncio.sleep(60))
    gate._owned_disconnect = pending
    try:
        assert not await gate.maintain_auto_resume()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert not await gate.maintain_auto_resume()
    gate._owned_disconnect = asyncio.create_task(asyncio.sleep(0))
    await gate._owned_disconnect
    gate._updates_error = sqlite3.OperationalError("other")
    assert not await gate.maintain_auto_resume()
    gate._updates_error = error
    assert await gate.maintain_auto_resume()


def test_probe_commits_session_transaction_and_requires_filesystem_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SQLiteSession(str(tmp_path / "session"))
    connection = session._conn
    assert connection is not None
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE version SET version = version")

    def no_space(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(telegram_session_storage.tempfile, "TemporaryFile", no_space)
        assert not telegram_session_storage.probe_session_write(session)
    assert session._conn is connection
    assert telegram_session_storage.probe_session_write(session)
    assert session._conn is None
