"""Offline reproduction of a full Telethon session database."""

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from telethon.sessions import SQLiteSession

from mcp_telegram import daemon
from tests.test_daemon import _typed_ctx
from tests.test_daemon_api import _insert_message, _make_db, _response_messages, make_server
from tests.test_telegram_rpc import _gate, _reset_process_policy, _scripted_authenticator  # noqa: F401


@pytest.mark.asyncio
async def test_monitor_waits_for_session_write_before_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = SQLiteSession(str(tmp_path / "telegram"))
    connection = session._conn
    assert connection is not None
    pages = cast(int, connection.execute("PRAGMA page_count").fetchone()[0])
    connection.execute(f"PRAGMA max_page_count = {pages}")
    state = SimpleNamespace(pts=1, qts=0, date=datetime.now(UTC), seq=1)
    with pytest.raises(sqlite3.OperationalError) as error:
        for entity_id in range(1, 100_000):
            session.set_update_state(entity_id, state)
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    connection.rollback()

    gate = _gate(initially_ready=False)
    monkeypatch.setattr(gate, "session", session)
    gate._updates_error = error.value
    await gate.disconnect()
    conn = _make_db()
    _insert_message(conn, 2, 200, text="Retained message")
    server = make_server(conn, gate)
    shutdown = asyncio.Event()
    ctx = _typed_ctx(client=gate, shutdown_event=shutdown)
    lock = sqlite3.connect(session.filename)
    lock.execute("BEGIN EXCLUSIVE")
    waits = 0

    async def release_lock(_stop: asyncio.Event, _seconds: float) -> bool:
        nonlocal waits
        waits += 1
        assert not shutdown.is_set()
        result = await server._list_messages({"dialog_id": 2, "limit": 10, "message_state": "sent"})
        assert result["ok"] is True
        assert _response_messages(result)[0]["text"] == "Retained message"
        lock.rollback()
        return False

    monkeypatch.setattr(daemon, "sleep_through_flood", release_lock)
    try:
        await daemon._monitor_auto_resume(ctx)
        assert waits == 1
        assert shutdown.is_set()
        assert ctx.shutdown_request.reason_code == "auto_resume_restart"
    finally:
        lock.close()
        conn.close()
        await gate.close_rpc_scheduler()
