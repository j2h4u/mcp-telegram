"""Access probe storage must not block the asyncio owner."""

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from mcp_telegram.delta_sync import AccessProbePolicy, DeltaAccessProbeDemandAdapter, DeltaSyncWorker
from mcp_telegram.message_history.ports import ForwardGapPagePort
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.telegram_demand import RpcAttemptBudget
from tests.test_fact_demand_adapters import _hydration_db
from tests.test_sync_demand_adapters import _ProbeScope


@pytest.mark.asyncio
async def test_access_probe_validation_waits_for_locked_storage_without_blocking_loop(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    original = _hydration_db()
    conn = sqlite3.connect(path)
    original.backup(conn)
    original.close()
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (1,'access_lost',1)")
    conn.commit()
    writer = await SQLiteWriter.open(path)
    adapter = DeltaAccessProbeDemandAdapter(
        DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=writer),
        AccessProbePolicy(enabled=True, cooldown_seconds=100),
        _ProbeScope(),
        account_id=123,
    )
    status = adapter.snapshot_status(conn, 1000, frozenset())
    assert status is not None and status.selected is not None
    assert status.release_at == 101
    assert adapter.snapshot_status(conn, 1000, frozenset({status.selected})) is None
    entered = threading.Event()
    original_validate = adapter._validate_selected

    def validate(*args: object) -> object:
        entered.set()
        return original_validate(*args)  # type: ignore[arg-type]

    conn.execute("BEGIN EXCLUSIVE")
    try:
        with (
            patch.object(adapter, "_validate_selected", side_effect=validate),
            patch("mcp_telegram.delta_sync.time.time", return_value=1000),
        ):
            task = asyncio.create_task(adapter.run_slice(RpcAttemptBudget(1, selected=status.selected)))
            assert await asyncio.to_thread(entered.wait, 3)
            await asyncio.sleep(0.05)
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
            conn.rollback()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        conn.rollback()
        await writer.aclose()
        conn.close()


@pytest.mark.asyncio
async def test_recovery_rechecks_witness_after_waiting_for_writer() -> None:
    from mcp_telegram.access_lifecycle import set_access_lost
    from mcp_telegram.message_history.contracts import HistoryAccessProbeResult
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.sync_transactions import write_transaction
    from tests.history_enrollment_helpers import seed_full_history_enrollment
    from tests.sqlite_writer_helpers import inline_writer
    from tests.test_sync_demand_adapters import _selected_budget

    conn = _hydration_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (1,'access_lost',1)")
    seed_full_history_enrollment(conn, 1, enabled=True)
    conn.commit()

    class Port(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            return HistoryAccessProbeResult(10, ())

        async def fetch_page(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("obsolete recovery must not call Telegram")

    port = Port()
    writer = inline_writer(conn)
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, port), conn, asyncio.Event(), writer=writer)
    adapter = DeltaAccessProbeDemandAdapter(
        worker, AccessProbePolicy(enabled=True, cooldown_seconds=1), port, account_id=123
    )
    await adapter.run_slice(_selected_budget(adapter))
    budget = _selected_budget(adapter)
    entered, release = asyncio.Event(), asyncio.Event()
    original_run = writer.run
    calls = 0

    async def delayed(callback: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 5:
            entered.set()
            await release.wait()
        return await original_run(callback)  # type: ignore[arg-type]

    with patch.object(writer, "run", side_effect=delayed):
        task = asyncio.create_task(adapter.run_slice(budget))
        await asyncio.wait_for(entered.wait(), 3)
        with write_transaction(conn):
            order = allocate_observation_order(conn)
            set_access_lost(conn, 1, 2, profile_owner_account_id=123, observation_order=order)
        release.set()
        await task
    conn.close()
