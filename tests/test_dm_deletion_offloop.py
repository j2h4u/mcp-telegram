"""DM deletion selection does not read SQLite on the event loop."""

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, patch

from mcp_telegram.delta_sync import DmDeletionReconciliationDemandAdapter, DmGapScanPage
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.telegram_demand import RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind


async def test_dm_selection_waits_for_writer_without_blocking_loop(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    writer = await SQLiteWriter.open(path)
    entered = threading.Event()
    release = threading.Event()

    def block_writer(_conn: sqlite3.Connection) -> None:
        entered.set()
        assert release.wait(5)

    try:
        adapter = DmDeletionReconciliationDemandAdapter(
            conn, cast(DmGapScanPage, AsyncMock()), writer=writer, account_id=123
        )
        status = adapter.snapshot_status(conn, 0, frozenset())
        assert status is not None
        conn.close()
        blocked = asyncio.create_task(writer.run(block_writer))
        assert await asyncio.to_thread(entered.wait, 5)
        task = asyncio.create_task(adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected)))
        await asyncio.wait_for(asyncio.sleep(0.01), timeout=1)
        assert not task.done()
        release.set()
        await blocked
        assert (await task).kind is SliceOutcomeKind.NO_PROGRESS
    finally:
        release.set()
        await writer.aclose()


async def test_dm_slice_rechecks_release_time_on_writer(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    writer = await SQLiteWriter.open(path)
    try:
        adapter = DmDeletionReconciliationDemandAdapter(
            conn, cast(DmGapScanPage, AsyncMock()), writer=writer, account_id=123
        )
        status = adapter.snapshot_status(conn, 100, frozenset())
        assert status is not None
        with patch("mcp_telegram.delta_sync.time.time", return_value=100):
            assert (await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))).kind is (
                SliceOutcomeKind.NO_PROGRESS
            )
        future = adapter.snapshot_status(conn, 1_000_000, frozenset())
        assert future is not None
        with patch("mcp_telegram.delta_sync.time.time", return_value=101):
            result = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=future.selected))
        assert result.kind is SliceOutcomeKind.DEFERRED
    finally:
        conn.close()
        await writer.aclose()
