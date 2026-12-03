"""File-backed owner coverage for asynchronous fact orchestration."""

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram import telegram_fact_queries
from mcp_telegram.fact_hydration import FactHydrationDemandAdapter, MessageFactHydrationWorker
from mcp_telegram.hydration_queue import HydrationPriority
from mcp_telegram.media_hydration import RichCompositionHydrationHandler
from mcp_telegram.message_fact_refresh import (
    MessageFactRefreshDeps,
    MessageFactRefreshPolicy,
    refresh_message_facts_once,
)
from mcp_telegram.models import ReadMessage
from mcp_telegram.reactions.contracts import (
    ReactionAggregate,
    ReactionDetailFetchResult,
    ReactionDetailPage,
    ReactionEvent,
)
from mcp_telegram.reactions.detail import ReactionDetailRefresher
from mcp_telegram.reactions.persistence import apply_aggregate_observation
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind
from mcp_telegram.telegram_fact_queries import refresh_read_at_facts
from mcp_telegram.telegram_reading import ReadDateFetchResult
from tests.test_fact_demand_adapters import _HydrationHandler


@pytest.mark.asyncio
async def test_rich_repair_persists_cursor_through_real_writer(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def seed(db: sqlite3.Connection) -> None:
        with write_transaction(db):
            db.execute("UPDATE dialog_directory_state SET account_id=1 WHERE singleton=1")
            db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (1,'synced')")
            db.execute("INSERT INTO full_history_enrollment VALUES (1,1,1)")
            db.execute(
                "INSERT INTO daemon_state(key,value) VALUES('rich_composition_hydration_cursor',?)",
                ('{"cursor":null,"done":false}',),
            )
            db.executemany(
                "INSERT INTO messages(dialog_id,message_id,sent_at) VALUES (1,?,1777593600)", [(1,), (2,), (3,)]
            )

    try:
        await writer.run(seed)
        worker = MessageFactHydrationWorker(
            object(),
            conn,
            asyncio.Event(),
            writer=writer,
            handlers=(RichCompositionHydrationHandler(batch_size=2),),
            interval_seconds=60,
            max_requests_per_cycle=3,
            max_jobs_per_cycle=2,
            retry_delay_seconds=1,
            circuit_retry_seconds=1,
            max_attempts=3,
            pause_between_requests_seconds=0,
            backfill_debt_limit=1,
            clock=lambda: 100.0,
        )
        adapter = FactHydrationDemandAdapter(worker, HydrationPriority.BACKFILL, account_id=1)
        status = adapter.status(100)
        assert status is not None and status.selected is not None
        outcome = await adapter.run_slice(RpcAttemptBudget(3, selected=status.selected))
        assert outcome.kind is SliceOutcomeKind.PROGRESSED
        assert conn.execute("SELECT message_id FROM hydration_jobs ORDER BY message_id").fetchall() == [(2,), (3,)]
        state = cast(
            tuple[str] | None,
            conn.execute("SELECT value FROM daemon_state WHERE key='rich_composition_hydration_cursor'").fetchone(),
        )
        assert state is not None
        import json

        assert json.loads(state[0])["cursor"] == [1777593600, 1, 2]
        assert json.loads(state[0])["done"] is False
        jobs = worker._queue.due_jobs(100, 2, kind="rich_composition", priority=HydrationPriority.BACKFILL)
        status = adapter.status(100, excluded=frozenset(adapter._revision(job) for job in jobs))
        assert status is not None and status.selected is not None
        assert status.selected.key.target == "rich-repair"
        await adapter.run_slice(RpcAttemptBudget(3, selected=status.selected))
        assert conn.execute("SELECT message_id FROM hydration_jobs ORDER BY message_id").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]
    finally:
        conn.close()
        await writer.aclose()


def _seed(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (1,'synced')")
        conn.execute("INSERT INTO full_history_enrollment VALUES (1,1,1)")
        conn.execute("INSERT INTO entities(id,type,name,updated_at) VALUES (1,'user','peer',1)")
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,out) VALUES (1,2,1,1)")
        conn.execute("INSERT INTO hydration_jobs(kind,dialog_id,message_id,due_at,priority) VALUES ('test',1,2,1,1)")
        apply_aggregate_observation(
            conn, 1, 2, [ReactionAggregate("👍", 1)], source="history", observed_at=1, observation_sequence=1
        )


@pytest.mark.asyncio
async def test_fact_flows_use_owner_with_readonly_loop_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    loop_thread = threading.get_ident()
    observations: list[tuple[str, str]] = []
    reads: list[str] = []

    for name in ("stale_read_at_ids",):
        original = cast(Callable[..., object], getattr(telegram_fact_queries, name))

        def counted(
            *args: object, _name: str = name, _original: Callable[..., object] = original, **kwargs: object
        ) -> object:
            assert threading.get_ident() != loop_thread
            reads.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(telegram_fact_queries, name, counted)

    original_reaction_read = ReactionDetailRefresher._read_expected_state

    def reaction_read(*args: object, **kwargs: object) -> object:
        assert threading.get_ident() != loop_thread
        reads.append("reaction")
        return cast(Callable[..., object], original_reaction_read)(*args, **kwargs)

    monkeypatch.setattr(ReactionDetailRefresher, "_read_expected_state", reaction_read)

    class Gateway:
        async def fetch_reaction_page(
            self, entity: object, message_id: int, *, offset: str | None, limit: int
        ) -> ReactionDetailFetchResult:
            assert threading.get_ident() == loop_thread
            assert not conn.in_transaction
            return ReactionDetailFetchResult(page=ReactionDetailPage((ReactionEvent(7, "👍", None),), None))

        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            assert threading.get_ident() == loop_thread
            return ReadDateFetchResult(read_at=5, status="complete")

    def observe(kind: str, outcome: str) -> None:
        assert threading.get_ident() == loop_thread
        observations.append((kind, outcome))

    try:
        await writer.run(_seed)
        gateway = Gateway()
        refresher = ReactionDetailRefresher(conn, gateway, writer=writer, observation_sink=observe)
        result = await refresh_message_facts_once(
            MessageFactRefreshDeps(conn, refresher, gateway, writer=writer),
            MessageFactRefreshPolicy(1, 0, 0, 60),
            now=100,
        )
        assert result.reaction_refreshed == 1
        assert conn.execute("SELECT status FROM message_reaction_event_status").fetchone() == ("complete",)
        assert observations == [("reaction.detail", "attempt"), ("reaction.detail", "complete")]

        await refresh_read_at_facts(
            conn,
            gateway,
            1,
            [ReadMessage(dialog_id=1, message_id=2, sent_at=1, out=1)],
            writer=writer,
            dialog_type="user",
            read_at_ttl_seconds=60,
            checked_at=100,
        )
        assert conn.execute("SELECT read_at FROM message_read_facts WHERE dialog_id=1 AND message_id=2").fetchone() == (
            5,
        )
        assert reads == ["reaction", "stale_read_at_ids"]
        worker = MessageFactHydrationWorker(
            object(),
            conn,
            asyncio.Event(),
            writer=writer,
            handlers=(_HydrationHandler(),),
            interval_seconds=60,
            max_requests_per_cycle=1,
            max_jobs_per_cycle=1,
            retry_delay_seconds=30,
            circuit_retry_seconds=30,
            max_attempts=3,
            pause_between_requests_seconds=0,
            backfill_debt_limit=1,
            clock=lambda: 100,
        )
        await worker.run_priority_slice(HydrationPriority.FOREGROUND, RpcAttemptBudget(limit=1))
        await worker._run_due_repairs(100, 100)
        assert conn.execute("SELECT COUNT(*) FROM hydration_jobs WHERE kind='test'").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM messages")
    finally:
        conn.close()
        await writer.aclose()


async def test_read_receipt_selection_does_not_block_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    entered, release = threading.Event(), threading.Event()
    original = telegram_fact_queries.stale_read_at_ids

    def blocked(db: sqlite3.Connection, dialog_id: int, ids: list[int], now: int) -> list[int]:
        entered.set()
        assert release.wait(10)
        return original(db, dialog_id, ids, now)

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            return ReadDateFetchResult(read_at=5, status="complete")

    monkeypatch.setattr(telegram_fact_queries, "stale_read_at_ids", blocked)
    try:
        await writer.run(_seed)
        task = asyncio.create_task(
            refresh_read_at_facts(
                conn,
                Gateway(),
                1,
                [ReadMessage(dialog_id=1, message_id=2, sent_at=1, out=1)],
                writer=writer,
                dialog_type="user",
                read_at_ttl_seconds=60,
                checked_at=100,
            )
        )
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.wait_for(asyncio.sleep(0.01), timeout=2)
        assert not task.done()
        release.set()
        await task
        assert conn.execute("SELECT read_at FROM message_read_facts WHERE dialog_id=1 AND message_id=2").fetchone() == (
            5,
        )
    finally:
        release.set()
        conn.close()
        await writer.aclose()


async def test_reaction_cancelled_while_writer_busy_skips_rpc(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    entered, release = threading.Event(), threading.Event()
    cancelled = asyncio.Event()

    class Gateway:
        async def fetch_reaction_page(
            self, entity: object, message_id: int, *, offset: str | None, limit: int
        ) -> ReactionDetailFetchResult:
            raise AssertionError("cancelled refresh must not fetch")

    def block(_conn: sqlite3.Connection) -> None:
        entered.set()
        assert release.wait(10)

    try:
        await writer.run(_seed)
        hold = asyncio.create_task(writer.run(block))
        assert await asyncio.to_thread(entered.wait, 5)
        refresher = ReactionDetailRefresher(conn, Gateway(), writer=writer)
        task = asyncio.create_task(refresher.refresh_one(1, 2, 1, entity=1, cancellation_event=cancelled))
        await asyncio.sleep(0)
        cancelled.set()
        release.set()
        await hold
        assert (await task).status == "cancelled"
    finally:
        release.set()
        conn.close()
        await writer.aclose()
