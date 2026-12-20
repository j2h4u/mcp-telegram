"""Tests for FullSyncWorker — TDD RED phase.

Covers DAEMON-03 (full fetch), DAEMON-04 (resume), DAEMON-05 (FloodWait),
and DAEMON-06 (DM bootstrap) behaviors.
"""
# pyright: reportArgumentType=false

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import ChannelPrivateError  # type: ignore[import-untyped]
from telethon.tl import types  # type: ignore[import-untyped]
from telethon.tl.functions.messages import GetHistoryRequest  # type: ignore[import-untyped]

from helpers import MockTotalList, build_mock_message, build_mock_reactions
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.config import AutomaticGroupHistoryConfig
from mcp_telegram.dialog_identity import capture_identity_baseline, publish_dialog_identity
from mcp_telegram.dialog_identity_contracts import IDENTITY_OMITTED, DialogIdentityObservation
from mcp_telegram.fts import stem_text
from mcp_telegram.history_enrollment import disable_history, enable_history
from mcp_telegram.image_authorization import ScopeCell, ScopeToken
from mcp_telegram.message_contracts import ExtractedMessage, StoredMessage
from mcp_telegram.message_history.contracts import (
    FullHistoryPage,
    HistoryAccessProbeResult,
    MessageHistoryUnavailableError,
)
from mcp_telegram.message_history.telegram_adapter import TelethonFullHistoryPageAdapter, TelethonHistoryAccessProbe
from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts, read_message_text
from mcp_telegram.messages.telegram_adapter import _PeerLike, extract_message_row
from mcp_telegram.observation_order import allocate_observation_order
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.sync_worker import FullSyncDemandAdapter, FullSyncWorker, _FetchedBatchPage
from mcp_telegram.telegram_demand import RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind
from mcp_telegram.telegram_rpc_scheduler import (
    RpcAdmissionClosedError,
    RpcAdmissionSaturatedError,
    current_rpc_scope,
)
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.history_scope_helpers import HistoryScope
from tests.sqlite_writer_helpers import inline_writer


def _selected_budget(adapter: FullSyncDemandAdapter) -> RpcAttemptBudget:
    status = adapter.status(time.time())
    assert status is not None and status.selected is not None
    return RpcAttemptBudget(limit=1, selected=status.selected)


class _ProbeScope(HistoryScope):
    async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
        raise AssertionError(f"unexpected probe for {dialog_id}")


class _SQLiteCursor(Protocol):
    def fetchone(self) -> tuple[object | None, ...] | None: ...

    def fetchall(self) -> list[tuple[object | None, ...]]: ...


class _SQLiteConnection(Protocol):
    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> _SQLiteCursor: ...

    def executemany(self, sql: str, parameters: Sequence[Sequence[object]]) -> _SQLiteCursor: ...

    def commit(self) -> None: ...

    def close(self) -> None: ...

    def __enter__(self) -> _SQLiteConnection: ...

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None: ...


class _Closable(Protocol):
    def close(self) -> None: ...


async def _empty_async_iter() -> AsyncIterator[object]:
    if False:
        yield None


class _MockClient(_ProbeScope):
    def __init__(self) -> None:
        super().__init__()
        self.add_event_handler = MagicMock()
        self.remove_event_handler = MagicMock()
        self.get_messages: AsyncMock = AsyncMock()
        self.get_entity: AsyncMock = AsyncMock()
        self.iter_messages = _empty_async_iter
        self.is_connected = MagicMock(return_value=True)
        self.raw_history_requests: list[object] = []

    async def get_input_entity(self, peer: object) -> object:
        return peer

    async def __call__(self, request: object) -> object:
        self.raw_history_requests.append(request)
        raw_request = cast(GetHistoryRequest, request)
        response = cast(
            MockTotalList,
            await self.get_messages(entity=raw_request.peer, limit=raw_request.limit, offset_id=raw_request.offset_id),
        )
        return types.messages.MessagesSlice(
            count=response.total, messages=list(response), topics=[], users=[], chats=[]
        )


class _PeerLookupClient:
    def __init__(self, *, should_raise: bool = False) -> None:
        self._should_raise = should_raise
        self.passed_peer: _PeerLike | None = None

    async def get_entity(self, peer: object) -> object:
        self.passed_peer = cast(_PeerLike, peer)
        if self._should_raise:
            raise ValueError("Could not find the input entity")
        return SimpleNamespace(title="Private meme collection")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sync_db(tmp_path: Path) -> Iterator[_SQLiteConnection]:
    """Create a real sync.db in tmp_path and return an open connection."""
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = cast(_SQLiteConnection, _open_sync_db(db_path))
    conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture()
def mock_client() -> _MockClient:
    """Return a mock TelegramClient with async iter_messages."""
    return _MockClient()


@pytest.fixture()
def shutdown_event() -> asyncio.Event:
    """Return an unset asyncio.Event (worker should process normally)."""
    return asyncio.Event()


def make_worker(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> FullSyncWorker:
    return FullSyncWorker(
        TelethonFullHistoryPageAdapter(mock_client),
        cast(sqlite3.Connection, sync_db),
        shutdown_event,
        total_messages_probe=TelethonHistoryAccessProbe(mock_client),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )


def _test_page(
    worker: FullSyncWorker, total: int | None, batch: tuple[ExtractedMessage, ...], cursor: int | None
) -> _FetchedBatchPage:
    scope = worker._history_port.capture_scope()
    assert scope is not None
    return _FetchedBatchPage(total, batch, cursor, scope=scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("total,enabled", [(5_000, 1), (5_001, 0), (None, 0)])
async def test_automatic_group_history_uses_fresh_total_and_persists_decision(
    sync_db: _SQLiteConnection, total: int | None, enabled: int
) -> None:
    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            return FullHistoryPage((), total, None)

    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (501,'group',1,?)",
        (int(datetime.now(UTC).timestamp()),),
    )
    sync_db.commit()
    worker = FullSyncWorker(
        Port(),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    await worker._process_one_automatic_group()
    if total is None:
        assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=501").fetchone() is None
        return
    assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=501").fetchone() == (enabled,)
    if total is not None:
        assert sync_db.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id=501").fetchone() == (total,)


@pytest.mark.asyncio
async def test_automatic_group_first_page_is_saved_once(sync_db: _SQLiteConnection) -> None:
    class Port(_ProbeScope):
        calls = 0

        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            self.calls += 1
            return FullHistoryPage((extract_message_row(dialog_id, build_mock_message(id=9, text="one")),), 1, 9)

    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (502,'forum',1,?)",
        (int(datetime.now(UTC).timestamp()),),
    )
    sync_db.commit()
    port = Port()
    worker = FullSyncWorker(
        port,
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    await worker._process_one_automatic_group()
    await worker._process_one_automatic_group()
    assert port.calls == 1
    assert sync_db.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=502").fetchone() == (1,)


@pytest.mark.asyncio
async def test_full_sync_adapter_commits_exact_selected_nonterminal_dialog(sync_db: _SQLiteConnection) -> None:
    for dialog_id in (601, 602):
        sync_db.execute(
            "INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (?, 'syncing', 0)", (dialog_id,)
        )
        seed_full_history_enrollment(cast(sqlite3.Connection, sync_db), dialog_id, enabled=True)
    sync_db.commit()
    calls: list[int] = []

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            del before_message_id
            calls.append(dialog_id)
            messages = tuple(
                extract_message_row(dialog_id, build_mock_message(id=message_id, text=str(message_id)))
                for message_id in range(100, 0, -1)
            )
            return FullHistoryPage(messages, 100, 1)

    worker = FullSyncWorker(
        Port(),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    first = adapter.status(1000.0)
    assert first is not None and first.selected is not None
    selected = adapter.status(1000.0, excluded=frozenset({first.selected}))
    assert selected is not None and selected.selected is not None
    assert selected.selected.key.target == "dialog:602"

    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=selected.selected))

    assert outcome.kind is SliceOutcomeKind.PROGRESSED
    assert calls == [602]
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=602").fetchone() == (1,)
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=601").fetchone() == (0,)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_automatic_group_rechecks_explicit_race(sync_db: _SQLiteConnection, enabled: bool) -> None:
    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            (enable_history if enabled else disable_history)(sync_db, dialog_id, now=2)
            sync_db.commit()
            return FullHistoryPage((extract_message_row(dialog_id, build_mock_message(id=10, text="race")),), 9_999, 10)

    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (503,'group',1,?)",
        (int(datetime.now(UTC).timestamp()),),
    )
    sync_db.commit()
    worker = FullSyncWorker(
        Port(),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    await worker._process_one_automatic_group()
    assert sync_db.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=503").fetchone() == ((1 if enabled else 0),)


@pytest.mark.asyncio
async def test_full_sync_adapter_runs_one_automatic_first_page_under_budget(
    sync_db: _SQLiteConnection,
) -> None:
    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (504,'group',1,?)",
        (int(datetime.now(UTC).timestamp()),),
    )
    sync_db.commit()
    client = _MockClient()
    observed_scopes: list[object] = []

    async def get_messages(**_kwargs: object) -> MockTotalList:
        observed_scopes.append(current_rpc_scope())
        return MockTotalList([], total=3)

    client.get_messages.side_effect = get_messages
    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(client),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)

    status = adapter.status(1_000.0)
    assert status is not None and status.selected is not None
    budget = RpcAttemptBudget(limit=1, selected=status.selected)
    await adapter.run_slice(budget)

    assert observed_scopes and observed_scopes[0].attempt_budget is budget  # type: ignore[union-attr]
    client.get_messages.assert_awaited_once()
    assert len(client.raw_history_requests) == 1
    assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=504").fetchone() == (1,)


@pytest.mark.asyncio
async def test_automatic_group_storage_failure_rolls_back_receipt_and_enrollment(
    sync_db: _SQLiteConnection,
) -> None:
    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (505,'group',1,?)",
        (int(datetime.now(UTC).timestamp()),),
    )
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (505,'own_only',7)")
    sync_db.execute(
        "CREATE TRIGGER fail_full_sync_message AFTER INSERT ON messages "
        "BEGIN SELECT RAISE(ABORT, 'test storage failure'); END"
    )
    sync_db.commit()
    client = _MockClient()
    client.get_messages.return_value = MockTotalList([build_mock_message(id=8, text="new")], total=1)
    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(client),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )

    adapter = FullSyncDemandAdapter(worker, account_id=123)
    budget = _selected_budget(adapter)
    assert budget.selected is not None and budget.selected.key.target == "automatic-group:505"
    with pytest.raises(sqlite3.IntegrityError, match="test storage failure"):
        await adapter.run_slice(budget)

    assert sync_db.execute("SELECT * FROM full_history_enrollment WHERE dialog_id=505").fetchone() is None
    assert sync_db.execute("SELECT status,sync_progress FROM synced_dialogs WHERE dialog_id=505").fetchone() == (
        "own_only",
        7,
    )
    assert sync_db.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=505").fetchone() == (0,)
    assert sync_db.execute(
        "SELECT topic_attribution_version,topic_attribution_state FROM synced_dialogs WHERE dialog_id=505"
    ).fetchone() == (0, "unknown")


@pytest.mark.asyncio
async def test_automatic_group_retry_skips_failed_candidate_and_reports_release(
    sync_db: _SQLiteConnection,
) -> None:
    sync_db.executemany(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (?, 'group', 1, 1)",
        [(506,), (507,)],
    )
    sync_db.commit()

    class Port(_ProbeScope):
        calls = 0

        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            self.calls += 1
            return FullHistoryPage((), None if self.calls == 1 else 1, None)

    port = Port()
    policy = AutomaticGroupHistoryConfig(probe_retry_seconds=60)
    worker = FullSyncWorker(
        port,
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=policy,
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)

    with patch("mcp_telegram.sync_worker.time.time", return_value=1_000):
        await adapter.run_slice(_selected_budget(adapter))
        await adapter.run_slice(_selected_budget(adapter))
        release = adapter.status(1_000.0)

    assert port.calls == 2
    assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=507").fetchone() == (1,)
    assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=506").fetchone() is None
    assert release is not None and release.release_at == 1_060.0


@pytest.mark.asyncio
async def test_automatic_group_ordinary_error_does_not_block_next_candidate(sync_db: _SQLiteConnection) -> None:
    sync_db.executemany(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (?, 'group', 1, 1)", [(510,), (511,)]
    )
    sync_db.commit()

    class Port(_ProbeScope):
        def __init__(self) -> None:
            super().__init__()
            self.attempted: list[int] = []

        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            self.attempted.append(dialog_id)
            if dialog_id == 510:
                raise MessageHistoryUnavailableError("temporary Telegram failure")
            return FullHistoryPage((), 1, None)

    port = Port()
    worker = FullSyncWorker(
        port,
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(probe_retry_seconds=60),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    with patch("mcp_telegram.sync_worker.time.time", return_value=1_000):
        await adapter.run_slice(_selected_budget(adapter))
        await adapter.run_slice(_selected_budget(adapter))

    assert port.attempted == [510, 511]
    assert sync_db.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id=511").fetchone() == (1,)


@pytest.mark.asyncio
async def test_ready_total_repair_runs_during_automatic_candidate_backoff(sync_db: _SQLiteConnection) -> None:
    sync_db.execute("INSERT INTO dialogs(dialog_id,type,members,created) VALUES (512,'group',1,1)")
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (513,'synced')")
    seed_full_history_enrollment(sync_db, 513, enabled=True)
    sync_db.execute("INSERT INTO daemon_state(key,value) VALUES ('automatic_group_history_retry:512','1060')")
    sync_db.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            raise AssertionError("candidate is in backoff")

    class Probe(_ProbeScope):
        def __init__(self) -> None:
            super().__init__()
            self.attempted: list[int] = []

        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            self.attempted.append(dialog_id)
            return HistoryAccessProbeResult(42, ())

    probe = Probe()
    worker = FullSyncWorker(
        Port(),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        total_messages_probe=probe,
        automatic_group_history=AutomaticGroupHistoryConfig(probe_retry_seconds=60),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    with patch("mcp_telegram.sync_worker.time.time", return_value=1_000):
        assert adapter.status(1_000.0) is not None
        await adapter.run_slice(_selected_budget(adapter))

    assert probe.attempted == [513]
    assert sync_db.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id=513").fetchone() == (42,)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", ["own_only", "fragment"])
async def test_automatic_group_acceptance_resumes_partial_history_and_counts_topics(
    sync_db: _SQLiteConnection, initial_status: str
) -> None:
    dialog_id = 508 if initial_status == "own_only" else 509
    sync_db.execute(
        "INSERT INTO dialogs(dialog_id,type,members,created) VALUES (?, 'forum', 1, ?)",
        (dialog_id, int(datetime.now(UTC).timestamp())),
    )
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (?, ?)", (dialog_id, initial_status))
    sync_db.commit()
    messages = [build_mock_message(id=1, forum_topic=True, reply_to_top_id=77)] + [
        build_mock_message(id=message_id) for message_id in range(2, 101)
    ]
    client = _MockClient()
    client.get_messages.return_value = MockTotalList(messages, total=101)
    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(client),
        cast(sqlite3.Connection, sync_db),
        asyncio.Event(),
        automatic_group_history=AutomaticGroupHistoryConfig(),
        writer=inline_writer(cast(sqlite3.Connection, sync_db)),
    )

    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )

    assert sync_db.execute(
        "SELECT enabled FROM full_history_enrollment WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (1,)
    assert sync_db.execute(
        "SELECT status,total_messages,sync_progress,topic_attribution_state FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone() == ("syncing", 101, 1, "partial")


def publish_local_dialogs(
    conn: _SQLiteConnection,
    rows: list[tuple[int, str, str | None, int | None, int | None]],
    *,
    generation: int = 1,
) -> None:
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,type,name,read_inbox_max_id,read_outbox_max_id) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.execute("UPDATE dialogs SET identity_complete=1")
    conn.execute("UPDATE dialog_directory_publication SET generation=?", (generation,))
    conn.commit()


@pytest.mark.asyncio
async def test_dm_bootstrap_consumes_canonical_publication_without_dialog_traversal(
    sync_db: _SQLiteConnection,
) -> None:
    publish_local_dialogs(
        sync_db,
        [(101, "user", "Alice", 7, None), (102, "bot", "Helper", None, 8), (103, "group", "Group", 9, 9)],
    )
    client = MagicMock()
    worker = make_worker(client, sync_db, asyncio.Event())

    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 2
    assert sync_db.execute("SELECT dialog_id FROM synced_dialogs ORDER BY dialog_id").fetchall() == [(101,), (102,)]
    assert sync_db.execute("SELECT id FROM entities ORDER BY id").fetchall() == [(101,), (102,)]


@pytest.mark.asyncio
async def test_dm_bootstrap_is_idempotent_for_consumed_publication(sync_db: _SQLiteConnection) -> None:
    publish_local_dialogs(sync_db, [(101, "user", "Alice", None, None)])
    worker = make_worker(MagicMock(), sync_db, asyncio.Event())

    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 1
    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 0


@pytest.mark.asyncio
async def test_new_full_history_terminal_publishes_complete_topic_attribution_receipt(
    sync_db: _SQLiteConnection,
) -> None:
    """Only a current full-history terminal can turn the receipt complete."""
    dialog_id = 404
    sync_db.execute(
        "INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (?, 'not_synced', 0)", (dialog_id,)
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    worker = make_worker(_MockClient(), sync_db, asyncio.Event())

    await worker._store_batch_page(dialog_id, 0, _test_page(worker, 0, (), None))

    row = sync_db.execute(
        "SELECT status,topic_attribution_version,topic_attribution_state,"
        "topic_attribution_observed_at,topic_attribution_completed_at "
        "FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0:3] == ("synced", 2, "complete")
    await worker._store_batch_page(dialog_id, 0, _test_page(worker, 0, (), None))
    assert (
        sync_db.execute(
            "SELECT topic_attribution_observed_at,topic_attribution_completed_at FROM synced_dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone()
        == row[3:5]
    )


@pytest.mark.asyncio
async def test_orphan_and_stale_terminal_do_not_claim_full_traversal(sync_db: _SQLiteConnection) -> None:
    from mcp_telegram.message_contracts import ExtractedMessage

    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (406,'syncing',7)")
    seed_full_history_enrollment(sync_db, 406, enabled=True)
    sync_db.commit()
    worker = make_worker(_MockClient(), sync_db, asyncio.Event())
    await worker._store_batch_page(406, 0, _test_page(worker, None, (), None))
    assert sync_db.execute(
        "SELECT topic_attribution_version,topic_attribution_state,delta_message_id FROM synced_dialogs WHERE dialog_id=406"
    ).fetchone() == (0, "unknown", None)
    await worker._store_batch_page(
        406, 0, _test_page(worker, 1, (ExtractedMessage(message=_stored(406, 9), reply_count=0),), 9)
    )
    assert sync_db.execute(
        "SELECT sync_progress,topic_attribution_version,topic_attribution_state,delta_message_id "
        "FROM synced_dialogs WHERE dialog_id=406"
    ).fetchone() == (7, 0, "unknown", None)
    assert sync_db.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=406").fetchone() == (0,)
    await worker._store_batch_page(406, 7, _test_page(worker, None, (), None))
    assert sync_db.execute(
        "SELECT topic_attribution_version,topic_attribution_state FROM synced_dialogs WHERE dialog_id=406"
    ).fetchone() == (0, "unknown")


@pytest.mark.asyncio
async def test_receipt_resume_preserves_start_time_and_rejected_terminal(sync_db: _SQLiteConnection) -> None:
    from mcp_telegram.message_contracts import ExtractedMessage

    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (407,'syncing',0)")
    seed_full_history_enrollment(sync_db, 407, enabled=True)
    sync_db.commit()
    worker = make_worker(_MockClient(), sync_db, asyncio.Event())
    page = _test_page(worker, 1, (ExtractedMessage(message=_stored(407, 9), reply_count=0),), 9)
    with patch("mcp_telegram.sync_worker.time.time", return_value=100):
        await worker._store_batch_page(407, 0, page)
    with patch("mcp_telegram.sync_worker.time.time", return_value=200):
        await worker._store_batch_page(407, 0, _test_page(worker, None, (), None))
    assert sync_db.execute(
        "SELECT topic_attribution_state,topic_attribution_observed_at,topic_attribution_completed_at "
        "FROM synced_dialogs WHERE dialog_id=407"
    ).fetchone() == ("partial", 100, None)
    with patch("mcp_telegram.sync_worker.time.time", return_value=300):
        await worker._store_batch_page(407, 9, _test_page(worker, None, (), None))
    assert sync_db.execute(
        "SELECT topic_attribution_state,topic_attribution_observed_at,topic_attribution_completed_at,history_depth_complete "
        "FROM synced_dialogs WHERE dialog_id=407"
    ).fetchone() == ("complete", 100, 300, 1)


def test_real_telethon_topic_headers_and_root() -> None:
    from telethon.tl import types

    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    direct = types.Message(
        id=201,
        peer_id=types.PeerChannel(1),
        date=datetime.now(UTC),
        message="x",
        reply_to=types.MessageReplyHeader(reply_to_msg_id=100, forum_topic=True),
    )
    nested = types.Message(
        id=202,
        peer_id=types.PeerChannel(1),
        date=datetime.now(UTC),
        message="x",
        reply_to=types.MessageReplyHeader(reply_to_msg_id=201, reply_to_top_id=100, forum_topic=True),
    )
    root = types.MessageService(
        id=100,
        peer_id=types.PeerChannel(1),
        date=datetime.now(UTC),
        action=types.MessageActionTopicCreate(title="topic", icon_color=1),
    )
    assert extract_reply_and_topic(direct) == (100, 100)
    assert extract_reply_and_topic(nested) == (201, 100)
    assert extract_reply_and_topic(root) == (None, 100)


@pytest.mark.asyncio
async def test_dm_bootstrap_keeps_omitted_rows_and_preserves_richer_entity_type(sync_db: _SQLiteConnection) -> None:
    publish_local_dialogs(sync_db, [(101, "user", "Visible", None, None), (102, "user", "Omitted", None, None)])
    sync_db.execute("UPDATE dialog_directory_publication SET account_id=42")
    sync_db.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES (42,102,'not_returned','completed_directory',10,1)"
    )
    sync_db.execute("INSERT INTO entities(id,type,name,updated_at) VALUES (101,'channel','Rich',1)")
    sync_db.commit()
    worker = make_worker(MagicMock(), sync_db, asyncio.Event())

    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 2
    assert sync_db.execute("SELECT dialog_id FROM synced_dialogs ORDER BY dialog_id").fetchall() == [(101,), (102,)]
    assert sync_db.execute("SELECT type FROM entities WHERE id=101").fetchone() == ("channel",)


def test_dm_enrollment_uses_canonical_type_after_partial_realtime_identity(sync_db: _SQLiteConnection) -> None:
    sync_db.executemany("INSERT INTO dialogs(dialog_id) VALUES (?)", [(201,), (202,), (203,)])
    for dialog_id, dialog_type, name, username in (
        (201, "user", "Alice", "alice"),
        (202, "user", "Omitted", None),
        (203, "unknown", "Unknown", None),
    ):
        baseline = capture_identity_baseline(sync_db, dialog_id)
        assert publish_dialog_identity(
            sync_db,
            dialog_id,
            DialogIdentityObservation(
                dialog_id,
                name,
                username,
                dialog_type,
                dialog_type != "unknown",
                "directory",
                10,
            ),
            baseline,
        )
    sync_db.execute("UPDATE dialog_directory_publication SET account_id=42")
    sync_db.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES (42,202,'not_returned','completed_directory',10,1)"
    )
    sync_db.execute("UPDATE dialog_directory_publication SET generation=77")
    sync_db.commit()

    baseline = capture_identity_baseline(sync_db, 201)
    assert publish_dialog_identity(
        sync_db,
        201,
        DialogIdentityObservation(
            201,
            username="alice_new",
            dialog_type=IDENTITY_OMITTED,
            complete=False,
            source="realtime",
            observed_at=11,
        ),
        baseline,
    )
    identity = sync_db.execute(
        "SELECT name,username,type,identity_complete FROM dialogs WHERE dialog_id=201"
    ).fetchone()
    assert identity == ("Alice", "alice_new", "user", 0)
    sync_db.commit()

    worker = make_worker(MagicMock(), sync_db, asyncio.Event())
    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 2
    assert sync_db.execute("SELECT dialog_id FROM synced_dialogs ORDER BY dialog_id").fetchall() == [(201,), (202,)]


@pytest.mark.asyncio
async def test_omitted_previously_synced_dm_remains_scheduled(sync_db: _SQLiteConnection) -> None:
    publish_local_dialogs(sync_db, [(102, "user", "Absent", None, None)])
    sync_db.execute("UPDATE dialog_directory_publication SET account_id=42")
    sync_db.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES (42,102,'not_returned','completed_directory',10,1)"
    )
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (102,'syncing')")
    sync_db.execute("INSERT INTO full_history_enrollment VALUES (102,1,1)")
    sync_db.commit()
    worker = make_worker(MagicMock(), sync_db, asyncio.Event())

    assert worker.consume_canonical_dm_publication(cast(sqlite3.Connection, sync_db)) == 0
    assert worker._next_pending_dialog(sync_db) == (102, 0)
    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=102").fetchone() == ("syncing",)


@pytest.mark.asyncio
async def test_full_sync_delayed_page_preserves_newer_unversioned_event(tmp_path: Path) -> None:
    db_path = tmp_path / "message-race.db"
    ensure_sync_schema(db_path)
    conn = cast(sqlite3.Connection, _open_sync_db(db_path))
    conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    conn.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (77, 'syncing')")
    conn.execute("INSERT INTO full_history_enrollment VALUES (77, 1, 1)")
    conn.commit()
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(**_kwargs: object) -> MockTotalList:
        entered.set()
        await release.wait()
        return MockTotalList(
            [
                build_mock_message(id=4, text="stale", edit_date=datetime(2024, 2, 1, tzinfo=UTC)),
                build_mock_message(id=3, text="other"),
                build_mock_message(id=5, text="new body", edit_date=datetime.fromtimestamp(200, UTC)),
            ],
            total=3,
        )

    client = _MockClient()
    client.get_messages.side_effect = fetch
    writer = await SQLiteWriter.open(db_path)
    try:
        worker = FullSyncWorker(TelethonFullHistoryPageAdapter(client), conn, asyncio.Event(), writer=writer)
        task = asyncio.create_task(worker._fetch_batch(77, 0))
        await entered.wait()

        def deliver_event(db: sqlite3.Connection) -> int:
            with write_transaction(db):
                event = extract_message_row(77, build_mock_message(id=4, text="current"))
                insert_messages_with_fts(db, [replace(event, observation_order=allocate_observation_order(db))])
                body = extract_message_row(
                    77, build_mock_message(id=5, text="old body", edit_date=datetime.fromtimestamp(100, UTC))
                )
                body = replace(
                    body,
                    message=replace(body.message, media_kind="photo", media_payload='{"id":99}'),
                    private_media_kind="photo",
                    private_media_id=99,
                    observation_order=allocate_observation_order(db),
                )
                insert_messages_with_fts(db, [body])
                media_order = allocate_observation_order(db)
                db.execute(
                    "UPDATE message_media_sources SET observation_order=? WHERE dialog_id=77 AND message_id=5",
                    (media_order,),
                )
                return media_order

        media_order = await writer.run(deliver_event)
        release.set()
        assert await task == (3, False)
    finally:
        release.set()
        await writer.aclose()
        conn.close()

    reopened = cast(sqlite3.Connection, _open_sync_db(db_path))
    try:
        assert read_message_text(reopened, 77, 4).text == "current"
        assert read_message_text(reopened, 77, 3).text == "other"
        assert read_message_text(reopened, 77, 5).text == "new body"
        assert reopened.execute(
            "SELECT m.media_kind,m.media_payload,s.media_object_id,s.observation_order FROM messages m "
            "JOIN message_media_sources s USING(dialog_id,message_id) WHERE m.dialog_id=77 AND m.message_id=5"
        ).fetchone() == ("photo", '{"id":99}', 99, media_order)
        assert reopened.execute(
            "SELECT message_id, stemmed_text FROM messages_fts WHERE dialog_id=77 ORDER BY message_id"
        ).fetchall() == [(3, stem_text("other")), (4, stem_text("current")), (5, stem_text("new body"))]
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_full_sync_disable_race_discards_fetched_body_and_checkpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "race.db"
    ensure_sync_schema(db_path)
    first = cast(sqlite3.Connection, _open_sync_db(db_path))
    second = cast(sqlite3.Connection, _open_sync_db(db_path))
    first.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    first.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (77, 'syncing')")
    first.execute("INSERT INTO full_history_enrollment VALUES (77, 1, 1)")
    first.commit()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(**_kwargs: object) -> MockTotalList:
        entered.set()
        await release.wait()
        return MockTotalList([build_mock_message(id=4, text="stale")], total=1)

    client = _MockClient()
    client.get_messages.side_effect = fetch
    worker = make_worker(client, first, asyncio.Event())
    task = asyncio.create_task(worker._fetch_batch(77, 0))
    await entered.wait()
    disable_history(second, 77, now=2)
    second.commit()
    release.set()
    assert await task == (0, True)
    assert first.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=77").fetchone() == (0,)
    assert first.execute("SELECT status FROM synced_dialogs WHERE dialog_id=77").fetchone() == ("not_synced",)
    first.close()
    second.close()


@pytest.mark.asyncio
async def test_full_sync_adapter_reports_stale_when_selected_cursor_loses_cas(tmp_path: Path) -> None:
    db_path = tmp_path / "adapter-cas.db"
    ensure_sync_schema(db_path)
    first = cast(sqlite3.Connection, _open_sync_db(db_path))
    second = cast(sqlite3.Connection, _open_sync_db(db_path))
    first.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    first.execute("INSERT INTO synced_dialogs(dialog_id, status, sync_progress) VALUES (78, 'syncing', 0)")
    first.execute("INSERT INTO full_history_enrollment VALUES (78, 1, 1)")
    first.commit()

    async def fetch_page(_dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
        assert before_message_id == 0
        second.execute("UPDATE synced_dialogs SET sync_progress=5 WHERE dialog_id=78")
        second.commit()
        return FullHistoryPage((extract_message_row(78, build_mock_message(id=4, text="stale")),), 3, 1)

    scope = HistoryScope()
    adapter = FullSyncDemandAdapter(
        FullSyncWorker(
            SimpleNamespace(fetch_page=fetch_page, capture_scope=scope.capture_scope, claim_scope=scope.claim_scope),
            first,
            asyncio.Event(),
            writer=inline_writer(first),
        ),
        account_id=123,
    )
    selected = adapter.status(0.0).selected  # type: ignore[union-attr]
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=selected))

    assert outcome.kind is SliceOutcomeKind.STALE
    assert first.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=78").fetchone() == (0,)
    assert first.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=78").fetchone() == (5,)
    first.close()
    second.close()


@pytest.mark.asyncio
async def test_full_sync_stale_access_error_records_lost_for_tracked_dialog(tmp_path: Path) -> None:
    db_path = tmp_path / "access-race.db"
    ensure_sync_schema(db_path)
    first = cast(sqlite3.Connection, _open_sync_db(db_path))
    second = cast(sqlite3.Connection, _open_sync_db(db_path))
    first.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (79, 'syncing')")
    first.execute("INSERT INTO full_history_enrollment VALUES (79, 1, 1)")
    first.commit()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fail(**_kwargs: object) -> MockTotalList:
        entered.set()
        await release.wait()
        raise ChannelPrivateError(request=None)

    client = _MockClient()
    client.get_messages.side_effect = fail
    task = asyncio.create_task(make_worker(client, first, asyncio.Event())._fetch_batch(79, 0))
    await entered.wait()
    disable_history(second, 79, now=2)
    second.commit()
    release.set()
    assert await task == (0, True)
    assert first.execute("SELECT status FROM synced_dialogs WHERE dialog_id=79").fetchone() == ("access_lost",)
    assert first.execute("SELECT kind FROM conversation_history_events WHERE dialog_id=79").fetchone() == (
        "access_lost",
    )
    assert first.execute("SELECT reason_code FROM conversation_history_events WHERE dialog_id=79").fetchone() == (
        "ChannelPrivateError",
    )
    first.close()
    second.close()


@pytest.mark.asyncio
async def test_full_sync_cancellation_leaves_rows_and_checkpoint_unchanged(
    sync_db: _SQLiteConnection,
) -> None:
    dialog_id = 80
    sync_db.execute(
        "INSERT INTO synced_dialogs(dialog_id, status, sync_progress) VALUES (?, 'syncing', ?)",
        (dialog_id, 40),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.execute(
        "INSERT INTO messages(dialog_id, message_id, sent_at) VALUES (?, ?, 1)",
        (dialog_id, 40),
    )
    sync_db.commit()

    client = _MockClient()
    client.get_messages.side_effect = asyncio.CancelledError()
    worker = make_worker(client, sync_db, asyncio.Event())

    with pytest.raises(asyncio.CancelledError):
        await worker._fetch_batch(dialog_id, 40)

    assert sync_db.execute(
        "SELECT sync_progress, status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (40, "syncing")
    assert sync_db.execute(
        "SELECT COUNT(*) FROM messages WHERE dialog_id=? AND message_id>40", (dialog_id,)
    ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# DAEMON-03: Full fetch — stores messages in messages table
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_stores_all_messages(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """process_one_batch() stores all 3 messages in sync.db messages table."""
    dialog_id = 1001
    # Enroll dialog in synced_dialogs
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [
        build_mock_message(id=300, text="msg 300", sender_id=10),
        build_mock_message(id=200, text="msg 200", sender_id=10),
        build_mock_message(id=100, text="msg 100", sender_id=10),
    ]

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=len(msgs)))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    rows = sync_db.execute(
        "SELECT message_id, text, sender_id FROM messages WHERE dialog_id = ? ORDER BY message_id DESC",
        (dialog_id,),
    ).fetchall()
    assert len(rows) == 3
    assert rows[0] == (300, "msg 300", 10)
    assert rows[1] == (200, "msg 200", 10)
    assert rows[2] == (100, "msg 100", 10)


@pytest.mark.asyncio
async def test_message_fields_extracted_correctly(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Message with media, reply_to, forum_topic — all fields stored correctly."""
    dialog_id = 1002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    MediaDocumentClass = type("MessageMediaDocument", (), {})
    media_obj = MediaDocumentClass()

    msg = build_mock_message(
        id=500,
        text="has media",
        sender_id=99,
        sender_first_name="Bob",
        media=media_obj,
        reply_to_msg_id=400,
        forum_topic=True,
        reply_to_top_id=1,
    )

    mock_client.get_messages = AsyncMock(return_value=MockTotalList([msg], total=1))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    row = cast(
        tuple[object | None, ...] | None,
        sync_db.execute(
            "SELECT message_id, sender_id, sender_first_name, media_kind, media_payload, "
            "reply_to_msg_id, forum_topic_id FROM messages WHERE dialog_id = ?",
            (dialog_id,),
        ).fetchone(),
    )
    assert row is not None
    assert row[0] == 500
    assert row[1] == 99
    assert row[2] == "Bob"
    assert row[3] == "other"
    assert row[4] == '{"type":"MessageMediaDocument"}'
    assert row[5] == 400
    assert row[6] == 1


@pytest.mark.asyncio
async def test_extract_reactions_rows(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Reactions are stored as rows in message_reactions table (not JSON blob)."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    dialog_id = 1003
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    sync_db.commit()

    reactions = build_mock_reactions({"👍": 3, "❤": 1})
    msg = build_mock_message(id=600, text="liked", reactions=reactions)

    result = extract_message_row(dialog_id, msg)

    assert isinstance(result.reactions, list)
    assert len(result.reactions) == 2
    emojis = {r.emoji for r in result.reactions}
    assert emojis == {"👍", "❤"}

    # message fields must not contain any JSON reactions blob
    import dataclasses

    for item in cast(tuple[object, ...], dataclasses.astuple(result.message)):
        assert not isinstance(item, str) or not item.startswith("{"), (
            f"message should not contain JSON reactions, got: {item!r}"
        )


@pytest.mark.asyncio
async def test_extract_message_row_uses_rich_message_text_and_unsupported_placeholder(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Rich-message text should survive unsupported media during extraction."""
    import telethon.tl.types as tl

    dialog_id = 1004
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    sync_db.commit()

    rich = tl.RichMessage([tl.PageBlockParagraph(tl.TextPlain("speech to text"))], [], [], rtl=True)
    msg = tl.Message(
        id=700,
        peer_id=tl.PeerUser(dialog_id),
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="",
        media=tl.MessageMediaUnsupported(),
        rich_message=rich,
    )

    extracted = extract_message_row(dialog_id, msg)

    assert extracted.message.text == "speech to text"
    assert extracted.message.media_kind == "other"
    assert extracted.message.media_payload == '{"type":"MessageMediaUnsupported"}'
    assert extracted.message.rich_message is not None
    assert json.loads(extracted.message.rich_message) == rich.to_dict()
    assert extracted.message.formatting_text == ""


@pytest.mark.asyncio
async def test_insert_messages_with_fts_preserves_existing_transcribed_text(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A later blank re-import must not erase already stored transcription text."""
    import telethon.tl.types as tl

    dialog_id = 1005
    message_id = 701
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    sync_db.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, media_kind, media_payload, "
        "reply_to_msg_id, forum_topic_id, edit_date, grouped_id, reply_to_peer_id, out, is_service, post_author, reply_count, is_deleted) "
        "VALUES (?, ?, 1704067200, ?, 10, 'Bob', 'other', '{}', NULL, NULL, NULL, NULL, NULL, 0, 0, NULL, 0, 0)",
        (dialog_id, message_id, "speech to text"),
    )
    sync_db.commit()

    msg = SimpleNamespace(
        id=message_id,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="",
        sender_id=10,
        sender=SimpleNamespace(first_name="Bob"),
        media=tl.MessageMediaUnsupported(),
        reply_to=None,
        reactions=None,
        edit_date=None,
        out=False,
        grouped_id=None,
        post_author=None,
    )
    extracted = [extract_message_row(dialog_id, msg)]

    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), extracted)

    row = cast(
        tuple[object | None, ...] | None,
        sync_db.execute(
            "SELECT text FROM messages WHERE dialog_id=? AND message_id=?",
            (dialog_id, message_id),
        ).fetchone(),
    )
    assert row is not None
    assert row[0] == "speech to text"

    fts_row = cast(
        tuple[object | None, ...] | None,
        sync_db.execute(
            "SELECT stemmed_text FROM messages_fts WHERE dialog_id=? AND message_id=?",
            (dialog_id, message_id),
        ).fetchone(),
    )
    assert fts_row is not None
    assert fts_row[0] == stem_text("speech to text")


# ---------------------------------------------------------------------------
# DAEMON-04: Resume — uses offset_id from sync_progress
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_from_checkpoint(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """process_one_batch() passes offset_id=sync_progress to iter_messages."""
    dialog_id = 2001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 500)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    mock_client.get_messages = AsyncMock(return_value=MockTotalList([], total=0))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    assert mock_client.get_messages.call_args.kwargs.get("offset_id") == 500


@pytest.mark.asyncio
async def test_progress_atomic_commit(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """After batch of ids [300, 200, 100], sync_progress equals 100 (min id)."""
    dialog_id = 2002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [
        build_mock_message(id=300),
        build_mock_message(id=200),
        build_mock_message(id=100),
    ]

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=len(msgs)))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    row = sync_db.execute(
        "SELECT sync_progress FROM synced_dialogs WHERE dialog_id = ?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == 100


# ---------------------------------------------------------------------------
# DAEMON-05: FloodWait — sleep and return without advancing progress
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_floodwait_is_not_slept_in_domain_worker(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """The daemon coordinator owns throttle delay; the worker returns without sleeping."""
    from mcp_telegram.flood import TelegramRpcThrottled

    dialog_id = 3001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    err = TelegramRpcThrottled(retry_after_seconds=5)

    mock_client.get_messages = AsyncMock(side_effect=err)

    slept_for: list[float] = []

    async def _mock_wait_for(coro: _Closable, timeout: float) -> None:
        slept_for.append(timeout)
        coro.close()
        raise TimeoutError

    worker = make_worker(mock_client, sync_db, shutdown_event)

    with patch("mcp_telegram.sync_worker.asyncio.wait_for", side_effect=_mock_wait_for):
        result = await worker.process_one_batch()

    # Must return False (not done) after FloodWait
    assert result is False
    assert not slept_for


@pytest.mark.asyncio
async def test_floodwait_no_progress_loss(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """sync_progress in DB has NOT changed after a FloodWait."""
    from mcp_telegram.flood import TelegramRpcThrottled

    dialog_id = 3002
    initial_progress = 750
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', ?)",
        (dialog_id, initial_progress),
    )
    sync_db.commit()

    err = TelegramRpcThrottled(retry_after_seconds=2)

    mock_client.get_messages = AsyncMock(side_effect=err)

    async def _mock_wait_for(coro: _Closable, timeout: float) -> None:
        coro.close()
        raise TimeoutError

    worker = make_worker(mock_client, sync_db, shutdown_event)

    with patch("mcp_telegram.sync_worker.asyncio.wait_for", side_effect=_mock_wait_for):
        await worker.process_one_batch()

    row = sync_db.execute(
        "SELECT sync_progress FROM synced_dialogs WHERE dialog_id = ?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == initial_progress, "sync_progress must not change after FloodWait"


@pytest.mark.asyncio
async def test_admission_rejection_defers_without_checkpoint_or_transport_attempt(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 60001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', ?)", (dialog_id, 77)
    )
    sync_db.execute("INSERT INTO full_history_enrollment VALUES (?, 1, 1)", (dialog_id,))
    sync_db.commit()

    async def reject(**_kwargs: object) -> MockTotalList:
        raise RpcAdmissionSaturatedError(current_rpc_scope(), "full-sync capacity is full")

    mock_client.get_messages.side_effect = reject
    result = await make_worker(mock_client, sync_db, shutdown_event)._fetch_batch(dialog_id, 77)

    assert result == (77, False)
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone() == (
        77,
    )


@pytest.mark.asyncio
async def test_typed_timeout_propagates_to_coordinator_without_losing_cursor(sync_db: _SQLiteConnection) -> None:
    from mcp_telegram.telegram_demand import RpcReadTimeoutError

    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (60003,'syncing',77)")
    seed_full_history_enrollment(sync_db, 60003, enabled=True)
    sync_db.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            raise RpcReadTimeoutError("gateway retired the request")

    worker = FullSyncWorker(Port(), cast(sqlite3.Connection, sync_db), asyncio.Event(), writer=inline_writer(sync_db))
    with pytest.raises(RpcReadTimeoutError):
        await worker._fetch_batch(60003, 77)
    assert sync_db.execute(
        "SELECT status,sync_progress,topic_attribution_state FROM synced_dialogs WHERE dialog_id=60003"
    ).fetchone() == ("syncing", 77, "unknown")


@pytest.mark.asyncio
async def test_scheduler_closure_propagates_from_full_sync(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 60002
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'syncing')", (dialog_id,))
    sync_db.execute("INSERT INTO full_history_enrollment VALUES (?, 1, 1)", (dialog_id,))
    sync_db.commit()

    async def close(**_kwargs: object) -> MockTotalList:
        raise RpcAdmissionClosedError(current_rpc_scope(), "scheduler closed")

    mock_client.get_messages.side_effect = close
    with pytest.raises(RpcAdmissionClosedError, match="scheduler closed"):
        await make_worker(mock_client, sync_db, shutdown_event)._fetch_batch(dialog_id, 0)


# ---------------------------------------------------------------------------
# Completion detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_batch_marks_synced(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Empty iter_messages result marks dialog as 'synced' and returns True."""
    dialog_id = 4001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 100)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    mock_client.get_messages = AsyncMock(return_value=MockTotalList([], total=100))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is True

    row = sync_db.execute(
        "SELECT status FROM synced_dialogs WHERE dialog_id = ?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "synced"


@pytest.mark.asyncio
async def test_sparse_batch_advances_cursor_without_marking_synced(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A short raw page with messages advances its cursor and remains in progress."""
    dialog_id = 4002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [build_mock_message(id=i) for i in range(50, 0, -1)]  # 50 messages

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=50))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is False

    row = sync_db.execute(
        "SELECT status FROM synced_dialogs WHERE dialog_id = ?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "syncing"
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        1,
    )


@pytest.mark.asyncio
async def test_sparse_raw_pages_resume_from_cursor_until_empty_page(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 4004
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)", (dialog_id,)
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    mock_client.get_messages = AsyncMock(
        side_effect=[
            MockTotalList([build_mock_message(id=900), build_mock_message(id=700)], total=189),
            MockTotalList([build_mock_message(id=400), build_mock_message(id=250)], total=189),
            MockTotalList([], total=189),
        ]
    )

    await make_worker(mock_client, sync_db, shutdown_event).process_one_batch()
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        700,
    )
    await make_worker(mock_client, sync_db, shutdown_event).process_one_batch()
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        250,
    )
    await make_worker(mock_client, sync_db, shutdown_event).process_one_batch()

    assert [cast(GetHistoryRequest, request).offset_id for request in mock_client.raw_history_requests] == [0, 700, 250]
    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "synced",
    )


@pytest.mark.asyncio
async def test_full_batch_not_marked_synced(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Batch of exactly 100 messages keeps dialog status as 'syncing'."""
    dialog_id = 4003
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [build_mock_message(id=i) for i in range(100, 0, -1)]  # exactly 100

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=1000))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is False

    row = sync_db.execute(
        "SELECT status FROM synced_dialogs WHERE dialog_id = ?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "syncing"


@pytest.mark.asyncio
async def test_no_pending_dialogs_returns_true(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """process_one_batch() returns True when no dialogs have pending status."""
    # All dialogs already synced
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (5001, 'synced')",
    )
    sync_db.commit()

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is True


# ---------------------------------------------------------------------------
# DAEMON-11: Access-loss classification in _fetch_batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_access_lost_channel_private(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """ChannelPrivateError sets status='access_lost' and access_lost_at != NULL, returns True."""
    from telethon.errors import ChannelPrivateError  # type: ignore[import-untyped]

    dialog_id = 6001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    err = ChannelPrivateError(request=None)

    mock_client.get_messages = AsyncMock(side_effect=err)

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is True
    row = sync_db.execute(
        "SELECT status, access_lost_at FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "access_lost"
    assert row[1] is not None


@pytest.mark.asyncio
async def test_access_lost_chat_forbidden(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """ChatForbiddenError sets status='access_lost' and access_lost_at != NULL."""
    from telethon.errors import ChatForbiddenError  # type: ignore[import-untyped]

    dialog_id = 6002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    err = ChatForbiddenError(request=None)

    mock_client.get_messages = AsyncMock(side_effect=err)

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is True
    row = sync_db.execute(
        "SELECT status, access_lost_at FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "access_lost"
    assert row[1] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("error_name", ["UserBannedInChannelError", "ChatWriteForbiddenError"])
async def test_write_ban_does_not_mark_read_access_lost(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
    error_name: str,
) -> None:
    """A send restriction does not establish loss of read access."""
    from telethon import errors  # type: ignore[import-untyped]

    dialog_id = 6003
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    err = cast(Exception, getattr(errors, error_name)(request=None))

    mock_client.get_messages = AsyncMock(side_effect=err)

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is False
    row = sync_db.execute(
        "SELECT status, access_lost_at FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row == ("syncing", None)


@pytest.mark.asyncio
async def test_access_lost_preserves_messages(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """After access_lost, messages table rows for dialog still exist (not deleted)."""
    from telethon.errors import ChannelPrivateError  # type: ignore[import-untyped]

    dialog_id = 6004
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    # Pre-insert messages
    for msg_id in [10, 20, 30]:
        sync_db.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at) VALUES (?, ?, 1704067200)",
            (dialog_id, msg_id),
        )
    sync_db.commit()

    err = ChannelPrivateError(request=None)

    mock_client.get_messages = AsyncMock(side_effect=err)

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    row = sync_db.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=?", (dialog_id,)).fetchone()
    assert row is not None
    count = row[0]
    assert count == 3, f"Expected 3 messages preserved, got {count}"


@pytest.mark.asyncio
async def test_generic_rpc_error_still_skips(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Non-access-loss RPCError leaves dialog in-progress (is_done=False) without setting access_lost status."""
    from telethon.errors import RPCError  # type: ignore[import-untyped]

    dialog_id = 6005
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    err = RPCError(request=None, message="SOME_GENERIC_ERROR", code=400)

    mock_client.get_messages = AsyncMock(side_effect=err)

    worker = make_worker(mock_client, sync_db, shutdown_event)
    result = await worker.process_one_batch()

    assert result is False, "Generic RPCError should leave dialog in-progress (is_done=False)"
    row = sync_db.execute(
        "SELECT status FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    assert row is not None
    assert row[0] != "access_lost", f"Generic RPCError must not set access_lost, got {row[0]}"
    assert row[0] == "syncing", f"Generic RPCError must leave dialog as syncing for retry, got {row[0]}"


# ---------------------------------------------------------------------------
# Phase 29-02: FTS population in FullSyncWorker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_one_batch_populates_fts(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """After process_one_batch(), messages_fts has matching rows with non-empty stemmed_text."""
    dialog_id = 7001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [
        build_mock_message(id=101, text="написал сообщение"),
        build_mock_message(id=102, text="hello world"),
        build_mock_message(id=103, text="third message"),
    ]

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=len(msgs)))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    fts_rows = sync_db.execute(
        "SELECT dialog_id, message_id, stemmed_text FROM messages_fts WHERE dialog_id = ? ORDER BY message_id",
        (dialog_id,),
    ).fetchall()
    assert len(fts_rows) == 3, f"Expected 3 FTS rows, got {len(fts_rows)}"
    for row in fts_rows:
        assert row[0] == dialog_id
        assert row[2] != "", "stemmed_text must be non-empty for messages with text"


@pytest.mark.asyncio
async def test_process_one_batch_fts_matches_message_ids(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """FTS rows have message_ids matching those in the messages table."""
    dialog_id = 7002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()

    msgs = [build_mock_message(id=200, text="test"), build_mock_message(id=201, text="data")]

    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=len(msgs)))

    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()

    fts_ids = {
        row[0]
        for row in sync_db.execute("SELECT message_id FROM messages_fts WHERE dialog_id = ?", (dialog_id,)).fetchall()
    }
    assert fts_ids == {200, 201}


# ---------------------------------------------------------------------------
# extract_reply_and_topic shared helper (M-9)
# ---------------------------------------------------------------------------


def test_extract_reply_and_topic_no_reply():
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    msg = SimpleNamespace(reply_to=None)
    reply_id, topic_id = extract_reply_and_topic(msg)
    assert reply_id is None
    assert topic_id is None


def test_extract_reply_and_topic_simple_reply():
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    reply_to = SimpleNamespace(
        reply_to_msg_id=42,
        forum_topic=False,
        reply_to_top_id=None,
    )
    msg = SimpleNamespace(reply_to=reply_to)
    reply_id, topic_id = extract_reply_and_topic(msg)
    assert reply_id == 42
    assert topic_id is None


def test_extract_reply_and_topic_forum_with_top_id():
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    reply_to = SimpleNamespace(
        reply_to_msg_id=100,
        forum_topic=True,
        reply_to_top_id=7,
    )
    msg = SimpleNamespace(reply_to=reply_to)
    reply_id, topic_id = extract_reply_and_topic(msg)
    assert reply_id == 100
    assert topic_id == 7


def test_extract_reply_and_topic_direct_forum_post():
    """A direct topic post replies to the topic root."""
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    reply_to = SimpleNamespace(
        reply_to_msg_id=200,
        forum_topic=True,
        reply_to_top_id=None,
    )
    msg = SimpleNamespace(reply_to=reply_to)
    reply_id, topic_id = extract_reply_and_topic(msg)
    assert reply_id == 200
    assert topic_id == 200


def test_extract_reply_and_topic_bot_dm_topic_with_top_id_without_forum_flag() -> None:
    """Bot-DM topics may expose Telethon's top id without the forum-supergroup flag."""
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    reply_to = SimpleNamespace(
        reply_to_msg_id=300,
        forum_topic=False,
        reply_to_top_id=306001,
    )
    msg = SimpleNamespace(reply_to=reply_to)

    assert extract_reply_and_topic(msg) == (300, 306001)


def test_extract_reply_and_topic_ignores_unsupported_top_id_field() -> None:
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    reply_to = SimpleNamespace(
        reply_to_msg_id=400,
        forum_topic=True,
        reply_to_reply_top_id=320601,
    )
    msg = SimpleNamespace(reply_to=reply_to)

    assert extract_reply_and_topic(msg) == (400, 400)


def test_extract_reply_and_topic_uses_message_thread_id_when_reply_to_missing() -> None:
    """Bot API-style topic metadata should still populate forum_topic_id."""
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    msg = SimpleNamespace(reply_to=None, message_thread_id=7, is_topic_message=True)
    reply_id, topic_id = extract_reply_and_topic(msg)
    assert reply_id is None
    assert topic_id == 7


def test_extract_reply_and_topic_leaves_flag_only_message_unknown() -> None:
    from mcp_telegram.messages.telegram_adapter import extract_reply_and_topic

    msg = SimpleNamespace(reply_to=None, message_thread_id=None, is_topic_message=True)

    assert extract_reply_and_topic(msg) == (None, None)


# ---------------------------------------------------------------------------
# Phase 36-01: total_messages and last_synced_at writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_total_messages_written_on_batch(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """_fetch_batch writes total_messages from result.total to synced_dialogs."""
    dialog_id = 8001
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    msgs = [build_mock_message(id=300), build_mock_message(id=200), build_mock_message(id=100)]
    mock_client.get_messages = AsyncMock(return_value=MockTotalList(msgs, total=9999))
    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()
    row = sync_db.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone()
    assert row is not None
    assert row[0] == 9999


@pytest.mark.asyncio
async def test_last_synced_at_set_on_empty_batch(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """When _fetch_batch gets empty batch (is_done=True), last_synced_at is set."""
    dialog_id = 8002
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 100)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    mock_client.get_messages = AsyncMock(return_value=MockTotalList([], total=200))
    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()
    row = sync_db.execute(
        "SELECT last_synced_at, status FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)
    ).fetchone()
    assert row is not None
    assert row[0] is not None  # last_synced_at is set
    assert row[1] == "synced"


@pytest.mark.asyncio
async def test_last_synced_at_set_on_partial_batch(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Completion metadata is written when an empty raw page arrives after a sparse page."""
    dialog_id = 8003
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress) VALUES (?, 'syncing', 0)",
        (dialog_id,),
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    msgs = [build_mock_message(id=50), build_mock_message(id=40)]  # < 100 = partial
    mock_client.get_messages = AsyncMock(side_effect=[MockTotalList(msgs, total=200), MockTotalList([], total=200)])
    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()
    await worker.process_one_batch()
    row = sync_db.execute(
        "SELECT last_synced_at, status FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)
    ).fetchone()
    assert row is not None
    assert row[0] is not None  # last_synced_at is set
    assert row[1] == "synced"


@pytest.mark.asyncio
async def test_total_messages_not_overwritten_by_offset_completion(
    mock_client: _MockClient,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Offset completion totals are page/window metadata, not dialog-level totals."""
    dialog_id = 8004
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, sync_progress, total_messages) VALUES (?, 'syncing', 100, 6000)",
        (dialog_id,),
    )
    sync_db.commit()
    mock_client.get_messages = AsyncMock(return_value=MockTotalList([], total=5000))
    worker = make_worker(mock_client, sync_db, shutdown_event)
    await worker.process_one_batch()
    row = sync_db.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone()
    assert row is not None
    assert row[0] == 6000


# ---------------------------------------------------------------------------
# ExtractedMessage and extraction helpers (v7 write path)
# ---------------------------------------------------------------------------


def test_extract_reactions_rows_returns_empty_for_none() -> None:
    """extract_reactions_rows(1, 1, None) returns empty list."""
    from mcp_telegram.messages.telegram_adapter import extract_reactions_rows

    assert extract_reactions_rows(1, 1, None) == []


def test_extract_entity_rows_mention_and_bold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only mention is extracted; bold is skipped (not in analytics types)."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeMention:
        offset = 0
        length = 6

    class FakeBold:
        offset = 7
        length = 4

    # Monkeypatch _ANALYTICS_ENTITY_TYPES to use our fake classes
    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeMention, "mention")
    # FakeBold is NOT in the dict — simulates bold/italic being excluded

    msg = SimpleNamespace(
        entities=[FakeMention(), FakeBold()],
        message="@alice world",
    )
    rows = extract_entity_rows(1, 100, msg)

    # Only the mention should be extracted
    types_found = {r.type for r in rows}
    assert "mention" in types_found, "mention entity must be extracted"
    # Bold is not in _ANALYTICS_ENTITY_TYPES so no 'bold' type should appear
    assert all(r.type != "bold" for r in rows), "bold must not be extracted"


def test_extract_entity_rows_hashtag_populates_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hashtag entity value is the text span (not None). Priority Action #1."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeHashtag:
        offset = 6
        length = 7  # len("#python") = 7

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeHashtag, "hashtag")

    msg = SimpleNamespace(
        entities=[FakeHashtag()],
        message="Check #python for updates",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1
    assert rows[0].type == "hashtag"
    assert rows[0].value == "#python", f"hashtag value should be text span '#python', got {rows[0].value!r}"


def test_extract_entity_rows_url_populates_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """URL entity value is the text span (not None). Priority Action #1."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeUrl:
        offset = 6
        length = 19  # len("https://example.com") = 19

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeUrl, "url")

    msg = SimpleNamespace(
        entities=[FakeUrl()],
        message="Visit https://example.com today",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1
    assert rows[0].type == "url"
    assert rows[0].value == "https://example.com", f"url value should be text span, got {rows[0].value!r}"


def test_extract_entity_rows_text_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """text_url entity value is from entity.url attribute (not text span)."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeTextUrl:
        offset = 0
        length = 4
        url = "https://real-url.example.com"

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeTextUrl, "text_url")

    msg = SimpleNamespace(
        entities=[FakeTextUrl()],
        message="Click here",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1
    assert rows[0].type == "text_url"
    assert rows[0].value == "https://real-url.example.com"


def test_extract_entity_rows_mention_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """mention_name entity value is str(user_id)."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeMentionName:
        offset = 0
        length = 10
        user_id = 12345

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeMentionName, "mention_name")

    msg = SimpleNamespace(
        entities=[FakeMentionName()],
        message="Hello friend!",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1
    assert rows[0].type == "mention_name"
    assert rows[0].value == "12345"


def test_extract_entity_rows_mention_stores_username_text_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mention entity value is @username text span.

    CONTEXT.md specified value=peer_id for mention, but MessageEntityMention
    has no peer_id. @username text span is the correct value -- enables
    'who is mentioned most' analytics via GROUP BY value.
    """
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeMention:
        offset = 6  # "@alice" starts at index 6 in "Hello @alice how are you"
        length = 6  # len("@alice") == 6

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeMention, "mention")

    msg = SimpleNamespace(
        entities=[FakeMention()],
        message="Hello @alice how are you",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1
    assert rows[0].type == "mention"
    assert rows[0].value == "@alice", f"mention value should be '@alice' text span, got {rows[0].value!r}"


def test_extract_entity_rows_uses_isinstance(monkeypatch: pytest.MonkeyPatch) -> None:
    """isinstance() dispatch matches subclasses of tracked entity types."""
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class BaseHashtag:
        offset = 0
        length = 5

    class SubHashtag(BaseHashtag):
        """Subclass -- isinstance(sub, BaseHashtag) is True."""

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, BaseHashtag, "hashtag")

    msg = SimpleNamespace(
        entities=[SubHashtag()],
        message="#test",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert len(rows) == 1, "SubHashtag must be matched via isinstance() dispatch"
    assert rows[0].type == "hashtag"


def test_utf16_slice_with_emoji() -> None:
    """_utf16_slice correctly handles non-BMP emoji (2 UTF-16 code units)."""
    from mcp_telegram.messages.telegram_adapter import _utf16_slice

    # Flag emoji "\U0001f1fa\U0001f1f8" (US flag) is 4 UTF-16 code units (2 surrogates each).
    # Text: "\U0001f1fa\U0001f1f8 #usa"
    # UTF-16 layout: [U+1F1FA surrogate pair = 2 units] [U+1F1F8 surrogate pair = 2 units] [space = 1] [#=1] [u=1] [s=1] [a=1]
    # offset=5 (after 4 flag units + 1 space), length=4 ("#usa")
    text = "\U0001f1fa\U0001f1f8 #usa"
    result = _utf16_slice(text, 5, 4)
    assert result == "#usa", f"Expected '#usa', got {result!r}"


def test_utf16_slice_returns_none_on_decode_error() -> None:
    """_utf16_slice returns None (not a fallback string) on decode error."""
    from mcp_telegram.messages.telegram_adapter import _utf16_slice

    # Odd byte length will cause decode error (UTF-16-LE needs even number of bytes)
    # Use an offset that causes an uneven slice
    text = "ab"
    # offset=0, length=999 -- goes way past end, slice is empty bytes which decode fine
    # Use an approach: monkeypatching decode to raise -- but simpler:
    # A surrogate character in a UTF-16 slice that can't be decoded back
    # We test the IndexError path: negative offset would give empty slice which decodes OK.
    # Test with a contrived case: text with 1 char, offset=0, length=2 (requests 2 UTF-16
    # code units but the surrogate pair for a BMP char is only 1)
    # Actually the safest test: provide text="" with offset=5 -- encoded is 0 bytes,
    # byte_offset=10 > len(encoded), slice is b"" which decodes fine.
    # Let's test the UnicodeDecodeError path with actual bad data by using a raw string
    # that when re-sliced at UTF-16 byte level produces an odd surrogate half.
    # Simplest: use the function on a text containing a supplementary char at a position
    # that if offset is wrong, the decode half-splits a surrogate pair.
    # \U0001f600 encodes as 2 UTF-16 code units (surrogates).
    # Slicing at offset=1, length=1 would extract just one surrogate (half a pair) => UnicodeDecodeError
    text_with_emoji = "\U0001f600"  # 1 Python codepoint but 2 UTF-16 code units
    result = _utf16_slice(text_with_emoji, 1, 1)
    # Extracting just the second surrogate half should fail to decode
    assert result is None, f"Expected None for half-surrogate slice, got {result!r}"


def test_extract_entity_rows_skips_on_utf16_decode_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entity row is SKIPPED (not stored) when _utf16_slice returns None. Priority Action #4."""
    from mcp_telegram.messages import telegram_adapter
    from mcp_telegram.messages.telegram_adapter import _ANALYTICS_ENTITY_TYPES, extract_entity_rows

    class FakeMention:
        offset = 0
        length = 5

    monkeypatch.setitem(_ANALYTICS_ENTITY_TYPES, FakeMention, "mention")
    # Force _utf16_slice to return None (simulates decode error)
    monkeypatch.setattr(telegram_adapter, "_utf16_slice", lambda text, offset, length: None)

    msg = SimpleNamespace(
        entities=[FakeMention()],
        message="@hello",
    )
    rows = extract_entity_rows(1, 100, msg)

    assert rows == [], "Entity row must be SKIPPED (not stored) when _utf16_slice returns None"


def test_extract_fwd_row() -> None:
    """extract_fwd_row extracts forward metadata from a message."""
    from datetime import datetime

    from mcp_telegram.messages.telegram_adapter import extract_fwd_row

    fwd_date = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    fwd_from = SimpleNamespace(
        from_id=SimpleNamespace(channel_id=99999, user_id=None, chat_id=None),
        from_name="Test Channel",
        date=fwd_date,
        channel_post=42,
    )
    msg = SimpleNamespace(fwd_from=fwd_from)

    result = extract_fwd_row(1, 100, msg)

    assert result is not None
    assert result.dialog_id == 1
    assert result.message_id == 100
    assert result.fwd_from_peer_id == -1000000000000 - 99999  # marked channel id
    assert result.fwd_from_name == "Test Channel"
    assert result.fwd_date == int(fwd_date.timestamp())
    assert result.fwd_channel_post == 42

    # None when no fwd_from
    msg_no_fwd = SimpleNamespace(fwd_from=None)
    assert extract_fwd_row(1, 100, msg_no_fwd) is None


def test_extract_message_row_returns_dataclass() -> None:
    """extract_message_row returns an ExtractedMessage with expected fields."""
    from mcp_telegram.message_contracts import ExtractedMessage
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = build_mock_message(id=123, text="hello")
    result = extract_message_row(1, msg)

    from mcp_telegram.message_contracts import StoredMessage

    assert isinstance(result, ExtractedMessage)
    assert isinstance(result.message, StoredMessage)
    assert isinstance(result.reactions, list)
    assert isinstance(result.entities, list)
    assert result.forward is None  # build_mock_message has no fwd_from


def test_extract_message_row_populates_v7_columns() -> None:
    """extract_message_row populates edit_date, grouped_id, reply_to_peer_id."""
    from datetime import datetime

    from mcp_telegram.messages.telegram_adapter import extract_message_row

    edit_dt = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)

    class FakeReplyPeer:
        channel_id = 12345
        user_id = None
        chat_id = None

    reply_to = SimpleNamespace(
        reply_to_msg_id=10,
        forum_topic=False,
        reply_to_reply_top_id=None,
        reply_to_peer_id=FakeReplyPeer(),
    )
    msg = SimpleNamespace(
        id=500,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="test",
        sender_id=1,
        sender=SimpleNamespace(first_name="Alice"),
        media=None,
        reply_to=reply_to,
        reactions=None,
        edit_date=edit_dt,
        grouped_id=9999,
        fwd_from=None,
        entities=None,
    )
    result = extract_message_row(1, msg)

    assert result.message.edit_date == int(edit_dt.timestamp()), "edit_date mismatch"
    assert result.message.grouped_id == 9999, "grouped_id mismatch"
    assert result.message.reply_to_peer_id == 12345, "reply_to_peer_id mismatch"

    # All three as None
    msg_none = SimpleNamespace(
        id=501,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="test",
        sender_id=1,
        sender=None,
        media=None,
        reply_to=None,
        reactions=None,
        edit_date=None,
        grouped_id=None,
        fwd_from=None,
        entities=None,
    )
    result_none = extract_message_row(1, msg_none)
    assert result_none.message.edit_date is None
    assert result_none.message.grouped_id is None
    assert result_none.message.reply_to_peer_id is None


def test_extract_message_row_prefers_channel_title_when_first_name_missing() -> None:
    """Channel/chat-like sender uses title if first_name is unavailable."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = SimpleNamespace(
        id=700,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="channel message",
        sender_id=123,
        sender=SimpleNamespace(title="Channel title"),
        media=None,
        reply_to=None,
        reactions=None,
        edit_date=None,
        grouped_id=None,
        fwd_from=None,
        entities=None,
    )
    result = extract_message_row(1, msg)

    assert result.message.sender_first_name == "Channel title"


def test_extract_message_row_prefers_channel_title_when_first_name_is_non_string() -> None:
    """Non-string first_name should be ignored and title used as fallback."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = SimpleNamespace(
        id=702,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="channel message",
        sender_id=123,
        sender=SimpleNamespace(first_name=123, title="Channel title"),
        media=None,
        reply_to=None,
        reactions=None,
        edit_date=None,
        grouped_id=None,
        fwd_from=None,
        entities=None,
    )
    result = extract_message_row(1, msg)

    assert result.message.sender_first_name == "Channel title"


def test_extract_message_row_returns_none_when_sender_has_no_name_fields() -> None:
    """Missing first_name/title should not raise and should return None."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    sender = SimpleNamespace(other_field="X")
    msg = SimpleNamespace(
        id=701,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="no name",
        sender_id=456,
        sender=sender,
        media=None,
        reply_to=None,
        reactions=None,
        edit_date=None,
        grouped_id=None,
        fwd_from=None,
        entities=None,
    )
    result = extract_message_row(1, msg)

    assert result.message.sender_first_name is None


# ---------------------------------------------------------------------------
# Phase 39.1 v9 columns: out + is_service extraction
# ---------------------------------------------------------------------------


def _minimal_msg(**overrides: object) -> SimpleNamespace:
    """Build a minimal Telethon-like Message for extract_message_row tests."""
    from datetime import datetime

    base = {
        "id": 1,
        "date": datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        "message": "hi",
        "sender_id": 1,
        "sender": SimpleNamespace(first_name="Alice"),
        "media": None,
        "reply_to": None,
        "reactions": None,
        "edit_date": None,
        "grouped_id": None,
        "fwd_from": None,
        "entities": None,
        "out": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_extract_message_row_captures_out_true() -> None:
    """`msg.out=True` -> message.out == 1."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = _minimal_msg(out=True)
    result = extract_message_row(1, msg)
    assert result.message.out == 1, "out must be 1 when msg.out=True"
    assert result.message.is_service == 0, "is_service must be 0 for regular Message"


def test_extract_message_row_captures_out_false_when_missing() -> None:
    """`msg.out=False` or attribute missing -> message.out == 0."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg_false = _minimal_msg(out=False)
    assert extract_message_row(1, msg_false).message.out == 0

    # Attribute missing entirely: use a namespace without `out`
    from datetime import datetime

    msg_missing = SimpleNamespace(
        id=2,
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        message="hi",
        sender_id=1,
        sender=SimpleNamespace(first_name="Alice"),
        media=None,
        reply_to=None,
        reactions=None,
        edit_date=None,
        grouped_id=None,
        fwd_from=None,
        entities=None,
    )
    assert extract_message_row(1, msg_missing).message.out == 0, "out must default to 0 when attribute is missing"


def test_extract_message_row_flags_message_service_as_is_service() -> None:
    """`isinstance(msg, MessageService)` -> message.is_service == 1 regardless of `out`."""
    from datetime import datetime

    from telethon.tl import types as tl

    from mcp_telegram.messages.telegram_adapter import extract_message_row

    svc = tl.MessageService(
        id=500,
        peer_id=tl.PeerUser(user_id=1),
        date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        action=tl.MessageActionHistoryClear(),
        out=True,  # even with out=True, is_service must be 1
    )
    result = extract_message_row(1, svc)
    assert result.message.is_service == 1, "is_service must be 1 for MessageService"


def test_extract_message_row_regular_message_is_service_zero() -> None:
    """Regular (non-service) Message -> message.is_service == 0."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = _minimal_msg()
    result = extract_message_row(1, msg)
    assert result.message.is_service == 0


def test_extract_message_row_insert_roundtrip_preserves_out_and_is_service(
    sync_db: _SQLiteConnection,
) -> None:
    """End-to-end: extract -> insert -> SELECT returns correct out/is_service."""
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    dialog_id = 42
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (dialog_id,),
    )
    sync_db.commit()

    msg = _minimal_msg(id=777, out=True)
    em = extract_message_row(dialog_id, msg)
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em])

    row = sync_db.execute(
        "SELECT out, is_service FROM messages WHERE dialog_id=? AND message_id=?",
        (dialog_id, 777),
    ).fetchone()
    assert row == (1, 0)


def test_extract_message_row_persists_reply_count(sync_db: _SQLiteConnection) -> None:
    """Telegram Message.replies.replies is stored as messages.reply_count."""
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    dialog_id = 42
    sync_db.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (dialog_id,),
    )
    sync_db.commit()

    msg = build_mock_message(id=778, reply_count=3)
    em = extract_message_row(dialog_id, msg)
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em])

    row = sync_db.execute(
        "SELECT reply_count FROM messages WHERE dialog_id=? AND message_id=?",
        (dialog_id, 778),
    ).fetchone()
    assert row == (3,)


def test_extract_message_row_persists_message_thread_id_topic_id() -> None:
    """message_thread_id should survive extraction as forum_topic_id."""
    from mcp_telegram.messages.telegram_adapter import extract_message_row

    msg = _minimal_msg(id=779, reply_to=None, message_thread_id=11, is_topic_message=True)
    result = extract_message_row(1, msg)
    assert result.message.forum_topic_id == 11


def _stored(dialog_id: int, message_id: int, text: str = "hello") -> StoredMessage:
    return StoredMessage(
        dialog_id=dialog_id,
        message_id=message_id,
        sent_at=1700000000,
        text=text,
        sender_id=1,
        sender_first_name="Alice",
        reply_to_msg_id=None,
        forum_topic_id=None,
        edit_date=None,
        grouped_id=None,
        reply_to_peer_id=None,
        out=0,
        is_service=0,
        post_author=None,
    )


def test_insert_messages_with_fts_writes_reactions(sync_db: _SQLiteConnection) -> None:
    """insert_messages_with_fts writes reaction rows to message_reactions table."""
    from mcp_telegram.message_contracts import ExtractedMessage, ReactionRecord
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts

    dialog_id = 9001
    message_id = 1
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()

    em = ExtractedMessage(
        message=_stored(dialog_id, message_id, "hello"),
        reply_count=0,
        reactions=[
            ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="👍", count=5),
            ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="❤", count=2),
        ],
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em])

    rows = sync_db.execute(
        "SELECT emoji, count FROM message_reactions WHERE dialog_id=? AND message_id=? ORDER BY emoji",
        (dialog_id, message_id),
    ).fetchall()
    reaction_dict = {r[0]: r[1] for r in rows}
    assert reaction_dict == {"👍": 5, "❤": 2}


def test_insert_messages_with_fts_writes_forwards(sync_db: _SQLiteConnection) -> None:
    """insert_messages_with_fts writes forward metadata to message_forwards table."""
    from mcp_telegram.message_contracts import ExtractedMessage, ForwardRecord
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts

    dialog_id = 9002
    message_id = 2
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()

    em = ExtractedMessage(
        message=_stored(dialog_id, message_id, "forwarded"),
        reply_count=0,
        forward=ForwardRecord(
            dialog_id=dialog_id,
            message_id=message_id,
            fwd_from_peer_id=55555,
            fwd_from_name="Original Author",
            fwd_date=1700000000,
            fwd_channel_post=None,
        ),
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em])

    row = sync_db.execute(
        "SELECT fwd_from_peer_id, fwd_from_name FROM message_forwards WHERE dialog_id=? AND message_id=?",
        (dialog_id, message_id),
    ).fetchone()
    assert row is not None
    assert row[0] == 55555
    assert row[1] == "Original Author"


def test_insert_messages_with_fts_edit_idempotency_reactions(sync_db: _SQLiteConnection) -> None:
    """Inserting same message_id twice replaces reactions (DELETE-before-INSERT)."""
    from mcp_telegram.message_contracts import ExtractedMessage, ReactionRecord
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts

    dialog_id = 9003
    message_id = 3
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()

    em1 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "v1"),
        reply_count=0,
        reactions=[
            ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="👍", count=3),
            ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="❤", count=1),
        ],
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em1])

    em2 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "v2"),
        reply_count=0,
        reactions=[ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="🔥", count=7)],
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em2])

    rows = sync_db.execute(
        "SELECT emoji, count FROM message_reactions WHERE dialog_id=? AND message_id=?",
        (dialog_id, message_id),
    ).fetchall()
    assert len(rows) == 1, f"Only 1 reaction row should remain after re-insert. Got: {rows}"
    assert rows[0] == ("🔥", 7)


def test_insert_messages_with_fts_edit_idempotency_entities(sync_db: _SQLiteConnection) -> None:
    """Inserting same message_id twice replaces entities (DELETE-before-INSERT)."""
    from mcp_telegram.message_contracts import EntityRecord, ExtractedMessage
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts

    dialog_id = 9004
    message_id = 4
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()

    em1 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "old"),
        reply_count=0,
        entities=[
            EntityRecord(dialog_id=dialog_id, message_id=message_id, offset=0, length=5, type="mention", value="@old1"),
            EntityRecord(dialog_id=dialog_id, message_id=message_id, offset=6, length=5, type="mention", value="@old2"),
        ],
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em1])

    em2 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "new"),
        reply_count=0,
        entities=[
            EntityRecord(dialog_id=dialog_id, message_id=message_id, offset=0, length=4, type="hashtag", value="#new")
        ],
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em2])

    rows = sync_db.execute(
        "SELECT type, value FROM message_entities WHERE dialog_id=? AND message_id=?",
        (dialog_id, message_id),
    ).fetchall()
    assert len(rows) == 1, f"Only 1 entity row should remain. Got: {rows}"
    assert rows[0] == ("hashtag", "#new")


def test_insert_messages_with_fts_edit_idempotency_forwards(sync_db: _SQLiteConnection) -> None:
    """Inserting same message_id with no forward clears forward row."""
    from mcp_telegram.message_contracts import ExtractedMessage, ForwardRecord
    from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts

    dialog_id = 9005
    message_id = 5
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()

    em1 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "fwd msg"),
        reply_count=0,
        forward=ForwardRecord(
            dialog_id=dialog_id,
            message_id=message_id,
            fwd_from_peer_id=12345,
            fwd_from_name="Src",
            fwd_date=1700000000,
            fwd_channel_post=None,
        ),
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em1])

    row = sync_db.execute(
        "SELECT COUNT(*) FROM message_forwards WHERE dialog_id=? AND message_id=?",
        (dialog_id, message_id),
    ).fetchone()
    assert row is not None
    fwd = row[0]
    assert fwd == 1

    em2 = ExtractedMessage(
        message=_stored(dialog_id, message_id, "edited msg"),
        reply_count=0,
        forward=None,
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [em2])

    row = sync_db.execute(
        "SELECT COUNT(*) FROM message_forwards WHERE dialog_id=? AND message_id=?",
        (dialog_id, message_id),
    ).fetchone()
    assert row is not None
    fwd_after = row[0]
    assert fwd_after == 0, "Forward row must be cleared when re-inserted without forward"


def test_insert_messages_with_fts_clears_empty_child_projections(sync_db: _SQLiteConnection) -> None:
    """A later extraction with empty children clears every replaceable projection."""
    from mcp_telegram.message_contracts import EntityRecord, ExtractedMessage, ForwardRecord, ReactionRecord

    dialog_id, message_id = 9006, 6
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()
    populated = ExtractedMessage(
        message=_stored(dialog_id, message_id, "populated"),
        reply_count=0,
        entities=[
            EntityRecord(dialog_id=dialog_id, message_id=message_id, offset=0, length=4, type="mention", value="@old")
        ],
        reactions=[ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="👍", count=2)],
        forward=ForwardRecord(
            dialog_id=dialog_id,
            message_id=message_id,
            fwd_from_peer_id=123,
            fwd_from_name="Source",
            fwd_date=1700000000,
            fwd_channel_post=None,
        ),
    )
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [populated])
    empty = ExtractedMessage(message=_stored(dialog_id, message_id, "empty"), reply_count=0)
    with write_transaction(cast(sqlite3.Connection, sync_db)):
        insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [empty])

    for table in ("message_entities", "message_reactions", "message_forwards"):
        assert sync_db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE dialog_id=? AND message_id=?", (dialog_id, message_id)
        ).fetchone() == (0,)


def test_insert_messages_with_fts_uses_callers_transaction_for_all_projections(sync_db: _SQLiteConnection) -> None:
    """A caller rollback removes canonical, FTS, and child projection writes together."""
    from mcp_telegram.message_contracts import EntityRecord, ExtractedMessage, ForwardRecord, ReactionRecord

    dialog_id, message_id = 9007, 7
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (dialog_id,))
    sync_db.commit()
    extracted = ExtractedMessage(
        message=_stored(dialog_id, message_id, "atomic"),
        reply_count=0,
        entities=[
            EntityRecord(dialog_id=dialog_id, message_id=message_id, offset=0, length=4, type="mention", value="@one")
        ],
        reactions=[ReactionRecord(dialog_id=dialog_id, message_id=message_id, emoji="👍", count=1)],
        forward=ForwardRecord(
            dialog_id=dialog_id,
            message_id=message_id,
            fwd_from_peer_id=123,
            fwd_from_name="Source",
            fwd_date=1700000000,
            fwd_channel_post=None,
        ),
    )

    with pytest.raises(RuntimeError, match="rollback"):
        with write_transaction(cast(sqlite3.Connection, sync_db)):
            insert_messages_with_fts(cast(sqlite3.Connection, sync_db), [extracted])
            raise RuntimeError("rollback")

    for table in ("messages", "messages_fts", "message_entities", "message_reactions", "message_forwards"):
        assert sync_db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE dialog_id=? AND message_id=?", (dialog_id, message_id)
        ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# Forward-source peer resolution — type preservation (regression)
# ---------------------------------------------------------------------------
# A channel forward-source arrives as PeerChannel(channel_id=N). Flattening it
# to the bare positive int N and calling get_entity(N) makes Telethon treat N as
# a *user_id* → "Could not find the input entity for PeerUser(user_id=N)". The
# resolver must receive the typed Peer so the channel/chat kind survives.

from telethon.tl.types import PeerChannel as _PeerChannel
from telethon.tl.types import PeerUser as _PeerUser


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer",
    [
        _PeerChannel(channel_id=1579759981),
        _PeerUser(user_id=429356),
    ],
    ids=["channel", "user"],
)
async def test_resolve_peer_name_passes_typed_peer_to_get_entity(peer: object) -> None:
    """get_entity receives the typed Peer object, never a type-erased bare int."""
    from mcp_telegram.messages.telegram_adapter import _resolve_peer_name

    client = _PeerLookupClient()
    typed_peer = cast(_PeerLike, peer)

    name = await _resolve_peer_name(client, typed_peer)

    assert name == "Private meme collection"
    assert client.passed_peer is peer, "resolver must hand get_entity the typed Peer, not a bare int"


@pytest.mark.asyncio
async def test_resolve_peer_name_uncacheable_logs_marked_id_without_raising(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ValueError → single warning with the marked id, returns None, no stacktrace/raise."""
    import logging

    from telethon.tl import types

    from mcp_telegram.messages.telegram_adapter import _resolve_peer_name

    peer = types.PeerChannel(channel_id=1579759981)
    client = _PeerLookupClient(should_raise=True)
    typed_peer = cast(_PeerLike, peer)

    with caplog.at_level(logging.WARNING):
        name = await _resolve_peer_name(client, typed_peer)

    assert name is None
    assert "resolve_peer_name_uncacheable" in caplog.text
    # Marked channel id proves type-aware logging (a channel, not a phantom user).
    assert "-1001579759981" in caplog.text


@pytest.mark.asyncio
async def test_resolve_peer_name_budget_exhaustion_is_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exhausted slice budget skips optional enrichment without a warning."""
    import logging

    from mcp_telegram.messages.telegram_adapter import _resolve_peer_name
    from mcp_telegram.telegram_demand import RpcAttemptBudgetExhaustedError

    class _BudgetExhaustedClient:
        async def get_entity(self, peer: object) -> object:
            raise RpcAttemptBudgetExhaustedError("slice budget exhausted")

    peer = cast(_PeerLike, _PeerChannel(channel_id=1579759981))

    with caplog.at_level(logging.DEBUG):
        name = await _resolve_peer_name(_BudgetExhaustedClient(), peer)

    assert name is None
    assert "resolve_peer_name_budget_exhausted" in caplog.text
    assert not any("resolve_peer_name_unexpected" in record.message for record in caplog.records)
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.asyncio
async def test_forward_batch_resolver_uses_typed_peer_and_marked_id() -> None:
    """Batch enrichment resolves a typed channel peer and extraction uses its marked key."""
    from telethon.tl import types

    from mcp_telegram.messages.telegram_adapter import extract_fwd_row, resolve_forward_entity_name_map

    peer = cast(_PeerLike, types.PeerChannel(channel_id=1579759981))
    fwd = SimpleNamespace(from_id=peer, from_name=None, date=None, channel_post=None)
    msg = SimpleNamespace(fwd_from=fwd)
    client = _PeerLookupClient()

    result = await resolve_forward_entity_name_map([msg], client)

    # Resolution used the typed Peer...
    assert isinstance(client.passed_peer, types.PeerChannel)
    # ...and the map key is the MARKED id (JOINable, kind-unambiguous storage contract).
    assert result == {-1001579759981: "Private meme collection"}
    forward = extract_fwd_row(4, 5, msg, entity_name_map=result)
    assert forward is not None
    assert forward.fwd_from_peer_id == -1001579759981
    assert forward.fwd_from_name == "Private meme collection"


def test_marked_peer_id_matches_telethon_convention() -> None:
    """_marked_peer_id mirrors telethon.utils.get_peer_id for every Peer kind."""
    from telethon import utils as tl_utils
    from telethon.tl import types

    from mcp_telegram.messages.telegram_adapter import _marked_peer_id

    cases = [
        types.PeerChannel(channel_id=1579759981),
        types.PeerChat(chat_id=4276001234),
        types.PeerUser(user_id=429356),
    ]
    for peer in cases:
        assert _marked_peer_id(peer) == tl_utils.get_peer_id(peer)
    assert _marked_peer_id(SimpleNamespace(channel_id=None, chat_id=None, user_id=None)) is None


@pytest.mark.asyncio
async def test_full_history_null_topic_completes_current_receipt_with_evaluated_count(
    sync_db: _SQLiteConnection,
) -> None:
    """A legal NULL topic member is evaluated no-topic, not incomplete extraction."""
    from mcp_telegram.message_contracts import ExtractedMessage

    dialog_id = 405
    sync_db.execute(
        "INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (?, 'not_synced', 0)", (dialog_id,)
    )
    seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    worker = make_worker(_MockClient(), sync_db, asyncio.Event())

    await worker._store_batch_page(
        dialog_id,
        0,
        _test_page(worker, 1, (ExtractedMessage(message=_stored(dialog_id, 1), reply_count=0),), 1),
    )
    await worker._store_batch_page(dialog_id, 1, _test_page(worker, None, (), None))

    assert sync_db.execute(
        "SELECT topic_attribution_version,topic_attribution_state FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone() == (2, "complete")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [MessageHistoryUnavailableError, TimeoutError])
async def test_failed_history_peer_does_not_starve_ready_peer(
    sync_db: sqlite3.Connection, failure: type[Exception]
) -> None:
    for dialog_id in (1, 2):
        sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (?,'syncing')", (dialog_id,))
        seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    calls = []

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            calls.append(dialog_id)
            if dialog_id == 1:
                raise failure("retry")
            return FullHistoryPage(messages=(), next_before_message_id=None, total_messages=0)

    worker = FullSyncWorker(Port(), sync_db, asyncio.Event(), writer=inline_writer(sync_db))
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    assert calls == [1, 2]
    assert sync_db.execute("SELECT full_sync_retry_at FROM synced_dialogs WHERE dialog_id=1").fetchone()[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [MessageHistoryUnavailableError, TimeoutError])
async def test_failed_total_repair_peer_does_not_starve_ready_peer(
    sync_db: sqlite3.Connection, failure: type[Exception]
) -> None:
    for dialog_id in (1, 2):
        sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (?,'synced')", (dialog_id,))
        seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    calls: list[int] = []

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            raise AssertionError("unexpected history")

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            calls.append(dialog_id)
            if dialog_id == 1:
                raise failure("retry")
            return HistoryAccessProbeResult(10, ())

    worker = FullSyncWorker(
        Port(), sync_db, asyncio.Event(), total_messages_probe=Probe(), writer=inline_writer(sync_db)
    )
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    assert calls == [1, 2]


@pytest.mark.asyncio
async def test_cancelled_full_page_rotates_peer_and_resumes_checkpoint(sync_db: sqlite3.Connection) -> None:
    for dialog_id in (1, 2):
        sync_db.execute(
            "INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (?,'syncing',12)", (dialog_id,)
        )
        seed_full_history_enrollment(sync_db, dialog_id, enabled=True)
    sync_db.commit()
    calls: list[tuple[int, int]] = []

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            calls.append((dialog_id, before_message_id))
            if len(calls) == 1:
                raise asyncio.CancelledError
            return FullHistoryPage(messages=(), next_before_message_id=None, total_messages=0)

    worker = FullSyncWorker(Port(), sync_db, asyncio.Event(), writer=inline_writer(sync_db))
    with pytest.raises(asyncio.CancelledError):
        await FullSyncDemandAdapter(worker, account_id=123).run_slice(
            _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
        )
    assert sync_db.execute("SELECT sync_progress FROM synced_dialogs WHERE dialog_id=1").fetchone() == (12,)
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    await FullSyncDemandAdapter(worker, account_id=123).run_slice(
        _selected_budget(FullSyncDemandAdapter(worker, account_id=123))
    )
    assert calls == [(1, 12), (2, 12), (1, 12)]


@pytest.mark.asyncio
async def test_full_sync_old_page_cannot_refresh_new_account_profile(sync_db: _SQLiteConnection) -> None:
    """A page retains its selected account even if a new adapter appears during RPC."""
    from dataclasses import replace

    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (-5,'syncing',0)")
    seed_full_history_enrollment(conn, -5, enabled=True)
    conn.execute("UPDATE dialog_directory_state SET account_id=77 WHERE singleton=1")
    conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (12,'user',1)")
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (12,'user')")
    conn.execute(
        "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES (12,'{}',1,88)"
    )
    conn.execute(
        "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES (12,'common_chats','fresh',?)",
        ('{"published":{"owner_account_id":88,"observation_started_at":200}}',),
    )
    conn.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    extracted = extract_message_row(-5, build_mock_message(id=3, text=""))
    extracted = replace(
        extracted,
        message=replace(
            extracted.message,
            is_service=1,
            service_action='{"_":"MessageActionChatAddUser","users":[12]}',
            sent_at=300,
        ),
    )

    class Port(_ProbeScope):
        def __init__(self) -> None:
            self._scope = ScopeCell()
            assert self._scope.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, 77, 2, 99))

        def capture_scope(self) -> ScopeToken | None:
            return self._scope.capture()

        def claim_scope(self, token: ScopeToken) -> bool:
            return self._scope.claim(token)

        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            assert dialog_id == -5 and before_message_id == 0
            entered.set()
            await release.wait()
            return FullHistoryPage((extracted,), 1, 3)

    worker = FullSyncWorker(Port(), conn, asyncio.Event(), writer=inline_writer(conn))
    observations = []
    old_adapter = FullSyncDemandAdapter(worker, account_id=77, membership_observer=observations.append)
    task = asyncio.create_task(old_adapter.run_slice(_selected_budget(old_adapter)))
    await entered.wait()
    conn.execute("UPDATE dialog_directory_state SET account_id=88 WHERE singleton=1")
    conn.commit()
    FullSyncDemandAdapter(worker, account_id=88)
    release.set()
    await task

    assert conn.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=-5 AND message_id=3").fetchone() == (0,)
    assert conn.execute(
        "SELECT status,reason FROM entity_detail_sections WHERE entity_id=12 AND section='common_chats'"
    ).fetchone() == ("fresh", None)
    assert conn.execute("SELECT COUNT(*) FROM entity_profile_refresh_state WHERE entity_id=12").fetchone() == (0,)
    assert observations == []


@pytest.mark.asyncio
async def test_full_page_does_not_adopt_new_scope_for_old_selected_account(sync_db: _SQLiteConnection) -> None:
    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (604,'syncing',0)")
    seed_full_history_enrollment(conn, 604, enabled=True)
    conn.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            raise AssertionError("old selected account must not fetch under new scope")

    worker = FullSyncWorker(Port(), conn, asyncio.Event(), writer=inline_writer(conn))
    assert await worker._fetch_batch(604, 0, profile_owner_account_id=77) == (0, False)
    assert conn.execute("SELECT sync_progress,delta_message_id FROM synced_dialogs WHERE dialog_id=604").fetchone() == (
        0,
        None,
    )


@pytest.mark.asyncio
async def test_automatic_group_stale_account_does_not_write_retry_or_enrollment(sync_db: _SQLiteConnection) -> None:
    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("INSERT INTO dialogs(dialog_id,type,members,created) VALUES (605,'group',1,?)", (int(time.time()),))
    conn.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            raise AssertionError("old selected account must not fetch under new scope")

    worker = FullSyncWorker(
        Port(), conn, asyncio.Event(), automatic_group_history=AutomaticGroupHistoryConfig(), writer=inline_writer(conn)
    )
    assert not await worker._process_one_automatic_group(605, profile_owner_account_id=77)
    assert worker._last_page_stale
    assert conn.execute("SELECT * FROM full_history_enrollment WHERE dialog_id=605").fetchone() is None
    assert conn.execute("SELECT * FROM synced_dialogs WHERE dialog_id=605").fetchone() is None
    assert (
        conn.execute("SELECT value FROM daemon_state WHERE key='automatic_group_history_retry:605'").fetchone() is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_full_page_scope_revoked_after_identity_publication_cannot_commit(
    sync_db: _SQLiteConnection, empty: bool
) -> None:
    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (602,'syncing',0)")
    seed_full_history_enrollment(conn, 602, enabled=True)
    conn.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            if empty:
                return FullHistoryPage((), 0, None)
            return FullHistoryPage((extract_message_row(dialog_id, build_mock_message(id=9)),), 1, 9)

    port = Port()
    worker = FullSyncWorker(port, conn, asyncio.Event(), writer=inline_writer(conn))
    page = await worker._fetch_batch_page(602, 0)
    assert page.retry is None
    port.cell.begin_change()
    await worker._store_batch_page(602, 0, page)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=602").fetchone() == (0,)
    assert conn.execute(
        "SELECT status,sync_progress,delta_message_id,history_depth_complete,topic_attribution_state "
        "FROM synced_dialogs WHERE dialog_id=602"
    ).fetchone() == ("syncing", 0, None, 0, "unknown")


@pytest.mark.asyncio
async def test_full_page_scope_revoked_during_write_rolls_back(sync_db: _SQLiteConnection) -> None:
    from mcp_telegram.sync_worker import _FULL_MEMBERSHIP_OBSERVER

    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (603,'syncing',0)")
    seed_full_history_enrollment(conn, 603, enabled=True)
    conn.commit()
    client = _MockClient()
    worker = make_worker(client, sync_db, asyncio.Event())
    page = _test_page(worker, 1, (extract_message_row(603, build_mock_message(id=9)),), 9)
    observations = []
    token = _FULL_MEMBERSHIP_OBSERVER.set(observations.append)
    try:
        with patch.object(
            worker, "_capture_committed_page_revision", side_effect=lambda *_: client.cell.begin_change()
        ):
            assert await worker._store_batch_page(603, 0, page) == (0, False)
    finally:
        _FULL_MEMBERSHIP_OBSERVER.reset(token)
    assert observations == []
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=603").fetchone() == (0,)
    assert conn.execute(
        "SELECT sync_progress,delta_message_id,topic_attribution_state FROM synced_dialogs WHERE dialog_id=603"
    ).fetchone() == (0, None, "unknown")


@pytest.mark.asyncio
async def test_full_sync_rollback_does_not_report_membership(sync_db: _SQLiteConnection) -> None:
    """A message write rolled back after extraction never emits a committed receipt."""
    conn = cast(sqlite3.Connection, sync_db)
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,sync_progress) VALUES (601,'syncing',0)")
    seed_full_history_enrollment(conn, 601, enabled=True)
    conn.commit()

    class Port(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
            return FullHistoryPage((extract_message_row(dialog_id, build_mock_message(id=9, text="one")),), 1, 9)

    worker = FullSyncWorker(Port(), conn, asyncio.Event(), writer=inline_writer(conn))
    observations = []
    adapter = FullSyncDemandAdapter(worker, account_id=123, membership_observer=observations.append)
    with patch.object(worker, "_capture_committed_page_revision", side_effect=RuntimeError("abort transaction")):
        with pytest.raises(RuntimeError, match="abort transaction"):
            await adapter.run_slice(_selected_budget(adapter))
    assert not observations
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=601").fetchone() == (0,)
    assert conn.execute(
        "SELECT sync_progress,topic_attribution_version,topic_attribution_state FROM synced_dialogs WHERE dialog_id=601"
    ).fetchone() == (0, 0, "unknown")
