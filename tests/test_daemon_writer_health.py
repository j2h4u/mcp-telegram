"""A retired sole writer must not leave a ready daemon alive."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mcp_telegram.daemon import (
    _create_tracked_task,
    _ensure_folder_projection,
    _monitor_sqlite_writer,
    _SyncMainContext,
)
from mcp_telegram.daemon_shutdown import ShutdownRequest
from mcp_telegram.folders.sqlite_repository import SQLiteFolderSnapshotRepository
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from tests.test_mcp_account_protection import _local_daemon


@dataclass
class _ReadyAPI:
    _ready: bool = True
    startup_detail: str = ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
async def test_critical_task_cancellation_requires_shutdown(stopping: bool) -> None:
    shutdown = ShutdownRequest()
    api = _ReadyAPI()
    ctx = cast(
        _SyncMainContext,
        SimpleNamespace(
            shutdown_event=shutdown.event,
            shutdown_request=shutdown,
            api_server=api,
            rpc_observation_sink=None,
            background_tasks=set(),
        ),
    )
    task = _create_tracked_task(
        ctx, asyncio.Event().wait(), name="reconnect_catch_up_loop", critical=True, fail_on_cancel=True
    )
    await asyncio.sleep(0)
    if stopping:
        shutdown.event.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert api._ready is stopping
    assert shutdown.reason_code == (None if stopping else "critical_task_failed")


@pytest.mark.asyncio
async def test_retired_owner_clears_readiness_and_requests_shutdown(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    shutdown = ShutdownRequest()
    api = _ReadyAPI()
    ctx = cast(
        _SyncMainContext,
        SimpleNamespace(
            writer=writer,
            shutdown_event=shutdown.event,
            shutdown_request=shutdown,
            api_server=api,
            rpc_observation_sink=None,
            background_tasks=set(),
        ),
    )
    monitor = _create_tracked_task(ctx, _monitor_sqlite_writer(ctx), name="sqlite_write_owner", critical=True)
    try:
        with pytest.raises(sqlite3.ProgrammingError):
            await writer.run(lambda conn: conn.close())
        with pytest.raises(RuntimeError, match="SQLite write owner failed"):
            await monitor
        await asyncio.wait_for(shutdown.event.wait(), timeout=1)
        assert shutdown.reason_code == "critical_task_failed"
        assert not api._ready
        assert "sqlite_write_owner" in api.startup_detail
    finally:
        await writer.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", [None, 4_000_000_000])
async def test_folder_read_without_due_expiry_does_not_wait_for_busy_owner(tmp_path: Path, expiry: int | None) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE telegram_folder_projection_state SET next_mute_expiry=? WHERE singleton=1", (expiry,))
    started, release = threading.Event(), threading.Event()

    def pause(_conn: sqlite3.Connection) -> None:
        started.set()
        assert release.wait(2)

    pending = asyncio.create_task(writer.run(pause))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        assert await asyncio.wait_for(_ensure_folder_projection(path, writer, asyncio.Lock()), 0.2) is None
        assert not pending.done()
    finally:
        release.set()
        await pending
        await writer.aclose()


@pytest.mark.asyncio
async def test_folder_read_does_not_block_independent_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    daemon, conn, feedback, _ = _local_daemon(tmp_path, object())
    path = tmp_path / "sync.db"
    writer = await SQLiteWriter.open(path)
    lock = asyncio.Lock()
    daemon._folder_projection_reproject = lambda: _ensure_folder_projection(path, writer, lock)
    entered, release = threading.Event(), threading.Event()
    original = SQLiteFolderSnapshotRepository.next_mute_expiry

    def blocked_read(repository: SQLiteFolderSnapshotRepository) -> int | None:
        entered.set()
        assert release.wait(5)
        return original(repository)

    monkeypatch.setattr(SQLiteFolderSnapshotRepository, "next_mute_expiry", blocked_read)
    task = asyncio.create_task(daemon._list_dialogs({}))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        independent = asyncio.create_task(asyncio.sleep(0, result="responsive"))
        assert await asyncio.wait_for(independent, 0.2) == "responsive"
        assert not task.done()
        task.cancel()
        second = asyncio.create_task(daemon._list_dialogs({}))
        await asyncio.sleep(0)
        assert not task.done() and not second.done()
    finally:
        release.set()
        await asyncio.gather(task, *([second] if second is not None else []), return_exceptions=True)
        await writer.aclose()
        conn.close()
        feedback.close()


@pytest.mark.asyncio
async def test_due_folder_expiry_reprojects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE telegram_folder_projection_state SET next_mute_expiry=1 WHERE singleton=1")
    called = threading.Event()
    original = SQLiteFolderSnapshotRepository.ensure_mute_projection

    def reproject(repository: SQLiteFolderSnapshotRepository, *, now: int) -> int | None:
        called.set()
        return original(repository, now=now)

    monkeypatch.setattr(SQLiteFolderSnapshotRepository, "ensure_mute_projection", reproject)
    writer = await SQLiteWriter.open(path)
    try:
        await _ensure_folder_projection(path, writer, asyncio.Lock())
        assert called.is_set()
    finally:
        await writer.aclose()
