"""Durable demand adapters for history, delta, and dialog synchronization."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from telethon.errors import ChannelPrivateError, RPCError  # type: ignore[import-untyped]
from telethon.tl import types  # type: ignore[import-untyped]
from telethon.tl.functions.messages import GetHistoryRequest  # type: ignore[import-untyped]
from telethon.tl.types import PeerChannel  # type: ignore[import-untyped]

from helpers import MockTotalList, build_mock_message
from mcp_telegram.config import RecentHistoryConfig, SchedulingConfig, resolve_scheduling_config
from mcp_telegram.daemon import _access_probe_policy_from_scheduling
from mcp_telegram.delta_sync import (
    AccessProbePolicy,
    DeltaAccessProbeDemandAdapter,
    DeltaGapFillDemandAdapter,
    DeltaSyncWorker,
    DmDeletionReconciliationDemandAdapter,
    DmGapScanPage,
    DmGapScanStateError,
    _DurableAccessRecovery,
    prepare_dm_deletion_reconciliation,
)
from mcp_telegram.dialog_sync import DialogLightReconciliationDemandAdapter, DialogReconciliationWorker
from mcp_telegram.entity_profile.membership import MembershipSignalCounts
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.message_deletion_evidence import DmScanReceipt
from mcp_telegram.message_history.contracts import (
    HistoryAccessProbeResult,
    MessageHistoryAccessLostError,
)
from mcp_telegram.message_history.ports import ForwardGapPagePort, FullHistoryPagePort
from mcp_telegram.message_history.telegram_adapter import (
    TelethonForwardGapPageAdapter,
    TelethonFullHistoryPageAdapter,
    TelethonHistoryAccessProbe,
)
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_worker import FullSyncDemandAdapter, FullSyncDmEnrollmentDemandAdapter, FullSyncWorker
from mcp_telegram.telegram_demand import (
    AcquisitionKind,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    acquisition_context,
    current_demand_token,
)
from mcp_telegram.telegram_demand import (
    demand_context as task_demand_context,
)
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind, WorkKey, WorkRevision
from mcp_telegram.telegram_rpc_consumers import DemandKind, TelegramRpcSource
from mcp_telegram.telegram_rpc_scheduler import (
    RpcAdmissionClosedError,
    RpcAdmissionExpiredError,
    RpcAdmissionSaturatedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcScope,
    current_rpc_scope,
    rpc_scope,
)
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.history_scope_helpers import HistoryScope, dm_scan_receipt
from tests.sqlite_writer_helpers import inline_writer


class _ProbeScope(HistoryScope):
    async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
        raise AssertionError(f"unexpected probe for {dialog_id}")


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    return path


@pytest.fixture()
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = _open_sync_db(db_path)
    connection.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    connection.commit()
    try:
        yield connection
    finally:
        connection.close()


def _seed_history_dialog(  # noqa: PLR0913
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    status: str,
    last_synced_at: int | None = None,
    last_delta_checked_at: int | None = None,
    refresh_requested_at: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO synced_dialogs "
        "(dialog_id, status, last_synced_at, last_delta_checked_at, delta_refresh_requested_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (dialog_id, status, last_synced_at, last_delta_checked_at, refresh_requested_at),
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=True)
    conn.commit()


def _delta_policy() -> AccessProbePolicy:
    return AccessProbePolicy(
        enabled=True,
        cooldown_seconds=100,
    )


def _selected_budget(adapter: object, limit: int = 1) -> RpcAttemptBudget:
    status = adapter.status(0.0)  # type: ignore[attr-defined]
    selected = None if status is None else status.selected
    if selected is None and isinstance(adapter, DmDeletionReconciliationDemandAdapter):
        row = cast(
            tuple[str] | None,
            adapter._conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone(),
        )
        state = json.loads(row[0]) if row is not None else None
        if state is not None:
            selected = WorkRevision(
                WorkKey(DemandKind.DM_DELETION_RECONCILIATION, adapter._account_id, "dm-gap-scan"),
                repr(
                    (
                        state["generation"],
                        state["dialog_id_cursor"],
                        state["message_cursor"],
                        state["policy_version"],
                        state["status"],
                    )
                ),
            )
    assert selected is not None
    return RpcAttemptBudget(limit=limit, selected=selected)


class _RawHistoryClient(_ProbeScope):
    def __init__(
        self,
        get_messages: Callable[..., Awaitable[MockTotalList]],
        *,
        get_entity: Callable[[object], Awaitable[object]] | None = None,
    ) -> None:
        super().__init__()
        self._get_messages = get_messages
        self._get_entity = get_entity

    async def get_input_entity(self, peer: object) -> object:
        return peer

    async def get_messages(self, **kwargs: object) -> MockTotalList:
        return await self._get_messages(**kwargs)

    async def __call__(self, request: object, **_kwargs: object) -> object:
        history_request = cast(GetHistoryRequest, request)
        response = await self.get_messages(
            entity=history_request.peer, limit=history_request.limit, offset_id=history_request.offset_id
        )
        return types.messages.MessagesSlice(
            count=response.total, messages=list(response), topics=[], users=[], chats=[]
        )

    async def get_entity(self, peer: object) -> object:
        if self._get_entity is None:
            raise AssertionError("unexpected entity lookup")
        return await self._get_entity(peer)


class _ForwardHistoryClient(_ProbeScope):
    def __init__(self, respond: Callable[[GetHistoryRequest], Awaitable[object]]) -> None:
        super().__init__()
        self._respond = respond
        self.requests: list[GetHistoryRequest] = []

    async def get_input_entity(self, peer: object) -> object:
        return peer

    async def __call__(self, request: object, **_kwargs: object) -> object:
        history_request = cast(GetHistoryRequest, request)
        self.requests.append(history_request)
        return await self._respond(history_request)


@pytest.mark.asyncio
async def test_full_sync_adapter_status_is_read_only_and_slice_has_precise_scope(conn: sqlite3.Connection) -> None:
    dialog_id = 101
    _seed_history_dialog(conn, dialog_id, status="syncing")
    observed_scopes: list[TelegramRpcScope] = []

    class Client(_ProbeScope):
        async def get_input_entity(self, peer: object) -> object:
            return peer

        async def __call__(self, _request: object, **_kwargs: object) -> object:
            observed_scopes.append(current_rpc_scope())
            return types.messages.Messages(messages=[], topics=[], users=[], chats=[])

    worker = FullSyncWorker(TelethonFullHistoryPageAdapter(Client()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    changes_before = conn.total_changes

    assert adapter.status(500.0) is not None
    assert conn.total_changes == changes_before

    budget = _selected_budget(adapter)
    await adapter.run_slice(budget)
    scope = observed_scopes[0]
    assert scope.demand_kind is DemandKind.FULL_SYNC_PAGE
    assert scope.acquisition_kind is AcquisitionKind.MESSAGE_HISTORY_PAGE
    assert scope.attempt_budget is budget
    assert adapter.status(500.0) is None


@pytest.mark.asyncio
async def test_recent_window_stores_only_requested_old_messages_without_enrollment(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (101,'group')")
    conn.execute("INSERT INTO dialog_listing_observations VALUES (123,101,'returned','completed_directory',1,1)")
    conn.commit()

    async def get_messages(**_kwargs: object) -> MockTotalList:
        messages = [build_mock_message(id=i) for i in range(100, 0, -1)]
        messages[0].fwd_from = SimpleNamespace(
            from_id=PeerChannel(channel_id=123), from_name=None, date=None, channel_post=None
        )
        return MockTotalList(messages, total=100)

    client = _RawHistoryClient(get_messages)
    port = TelethonFullHistoryPageAdapter(client, resolve_forward_names=False)
    worker = FullSyncWorker(
        port,
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
        recent_history=RecentHistoryConfig(min_messages=3, days=1),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    changes = conn.total_changes
    status = adapter.status(time.time())
    assert status is not None and status.selected is not None
    assert status.selected.key.target == "recent:101"
    assert conn.total_changes == changes
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
    assert outcome.kind is SliceOutcomeKind.PROGRESSED
    assert conn.execute("SELECT message_id FROM messages WHERE dialog_id=101 ORDER BY message_id DESC").fetchall() == [
        (100,),
        (99,),
        (98,),
    ]
    assert conn.execute("SELECT count(*) FROM full_history_enrollment WHERE dialog_id=101").fetchone() == (0,)
    assert conn.execute("SELECT status,sync_progress FROM synced_dialogs WHERE dialog_id=101").fetchone() == (
        "fragment",
        0,
    )
    assert adapter.status(time.time()) is None


@pytest.mark.asyncio
async def test_recent_window_retry_remains_scheduled_without_other_work(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (101,'group')")
    conn.execute("INSERT INTO dialog_listing_observations VALUES (123,101,'returned','completed_directory',1,1)")
    conn.commit()

    async def unavailable(**_kwargs: object) -> MockTotalList:
        raise TimeoutError

    port = TelethonFullHistoryPageAdapter(_RawHistoryClient(unavailable), resolve_forward_names=False)
    worker = FullSyncWorker(
        port,
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
        recent_history=RecentHistoryConfig(min_messages=3, days=1),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    status = adapter.status(time.time())
    assert status is not None and status.selected is not None
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
    assert outcome.kind is SliceOutcomeKind.RETRYABLE_FAILURE
    retry = adapter.status(time.time())
    assert retry is not None and retry.release_at > time.time()
    assert conn.execute("SELECT count(*) FROM full_history_enrollment WHERE dialog_id=101").fetchone() == (0,)


def test_recent_window_selection_skips_excluded_dialog(conn: sqlite3.Connection) -> None:
    conn.executemany("INSERT INTO dialogs(dialog_id,type) VALUES (?,'group')", [(101,), (102,)])
    conn.executemany(
        "INSERT INTO dialog_listing_observations VALUES (123,?,'returned','completed_directory',1,1)", [(101,), (102,)]
    )
    conn.commit()
    worker = FullSyncWorker(
        cast(FullHistoryPagePort, object()),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
        recent_history=RecentHistoryConfig(min_messages=3, days=1),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    first = adapter.status(time.time())
    assert first is not None and first.selected is not None
    second = adapter.status(time.time(), excluded=frozenset({first.selected}))
    assert second is not None and second.selected is not None
    assert first.selected.key.target != second.selected.key.target


@pytest.mark.asyncio
async def test_recent_window_rejects_page_after_account_scope_changes(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (101,'group')")
    conn.execute("INSERT INTO dialog_listing_observations VALUES (123,101,'returned','completed_directory',1,1)")
    conn.commit()
    client: _RawHistoryClient

    async def fetch(**_kwargs: object) -> MockTotalList:
        change = client.cell.begin_change()
        client.cell.end_change(change)
        return MockTotalList([build_mock_message(id=1)])

    client = _RawHistoryClient(fetch)
    port = TelethonFullHistoryPageAdapter(client, resolve_forward_names=False)
    worker = FullSyncWorker(
        port,
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
        recent_history=RecentHistoryConfig(min_messages=3, days=1),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    status = adapter.status(time.time())
    assert status is not None and status.selected is not None
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
    assert outcome.kind is SliceOutcomeKind.STALE
    assert conn.execute("SELECT count(*) FROM messages WHERE dialog_id=101").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM recent_history_windows WHERE dialog_id=101").fetchone() == (0,)


@pytest.mark.asyncio
async def test_full_history_forward_name_enrichment_keeps_entity_lookup_attribution(
    conn: sqlite3.Connection,
) -> None:
    dialog_id = 102
    _seed_history_dialog(conn, dialog_id, status="syncing")
    observed_scopes: list[TelegramRpcScope] = []
    message = build_mock_message(id=1)
    message.fwd_from = SimpleNamespace(
        from_id=PeerChannel(channel_id=123),
        from_name=None,
        date=None,
        channel_post=None,
    )

    async def get_messages(**_kwargs: object) -> MockTotalList:
        return MockTotalList([message], total=1)

    async def get_entity(_peer: object) -> object:
        observed_scopes.append(current_rpc_scope())
        return SimpleNamespace(title="Forwarded source")

    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(
            _RawHistoryClient(get_messages, get_entity=get_entity),
            entity_lookup_context=lambda: acquisition_context(AcquisitionKind.ENTITY_LOOKUP),
        ),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    budget = _selected_budget(adapter)
    await adapter.run_slice(budget)

    assert observed_scopes[0].demand_kind is DemandKind.FULL_SYNC_PAGE
    assert observed_scopes[0].acquisition_kind is AcquisitionKind.FORWARD_NAME_LOOKUP
    assert observed_scopes[0].attempt_budget is budget


def _publish_generation(conn: sqlite3.Connection, generation: int = 1) -> None:
    conn.execute("UPDATE dialog_directory_publication SET generation=?", (generation,))
    conn.commit()


def test_dm_enrollment_source_has_no_telegram_dialog_traversal() -> None:
    source = Path(__file__).parents[1].joinpath("src/mcp_telegram/sync_worker.py").read_text(encoding="utf-8")
    assert "iter_dialogs" not in source
    assert "GetDialogsRequest" not in source


@pytest.mark.asyncio
async def test_dm_enrollment_consumes_completed_publication_locally_and_idempotently(
    conn: sqlite3.Connection,
) -> None:
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,type,name,read_inbox_max_id,read_outbox_max_id,identity_complete) VALUES (?,?,?,?,?,1)",
        [(111, "user", "Alice", 17, None), (112, "bot", "Helper", None, 23), (113, "group", "Group", 99, 99)],
    )
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (114,'access_lost')")
    seed_full_history_enrollment(conn, 114, enabled=True)
    conn.execute(
        "INSERT INTO dialogs(dialog_id,type,name,read_inbox_max_id,read_outbox_max_id,identity_complete) VALUES (114,'user','Lost',31,41,1)"
    )
    seed_full_history_enrollment(conn, 112, enabled=False)
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (112,'not_synced')")
    conn.execute(
        "INSERT INTO entities(id,type,name,username,name_normalized,updated_at) VALUES (111,'user','Richer','richer','richer',100)"
    )
    _publish_generation(conn)

    class NoTelegramCalls:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"unexpected Telegram method: {name}")

    worker = FullSyncWorker(
        cast(FullHistoryPagePort, NoTelegramCalls()), conn, asyncio.Event(), writer=inline_writer(conn)
    )
    adapter = FullSyncDmEnrollmentDemandAdapter(worker, account_id=123)
    assert adapter.status(10.0) is not None
    budget = _selected_budget(adapter)
    await adapter.run_slice(budget)

    assert conn.execute(
        "SELECT dialog_id,status,read_inbox_max_id,read_outbox_max_id FROM synced_dialogs ORDER BY dialog_id"
    ).fetchall() == [
        (111, "syncing", 17, None),
        (112, "not_synced", None, 23),
        (114, "access_lost", 31, 41),
    ]
    assert conn.execute("SELECT dialog_id FROM full_history_enrollment ORDER BY dialog_id").fetchall() == [
        (111,),
        (112,),
        (114,),
    ]
    assert conn.execute("SELECT name,username FROM entities WHERE id=111").fetchone() == ("Richer", "richer")
    assert conn.execute("SELECT id,type,name FROM entities WHERE id IN (112,113,114) ORDER BY id").fetchall() == [
        (112, "bot", "Helper"),
        (114, "user", "Lost"),
    ]
    assert conn.execute(
        "SELECT value FROM daemon_state WHERE key='full_sync_dm_enrollment_last_publication_generation'"
    ).fetchone() == ("1",)
    assert adapter.status(10.0) is None
    await adapter.run_slice(RpcAttemptBudget(limit=1, selected=budget.selected))
    assert conn.execute(
        "SELECT value FROM daemon_state WHERE key='full_sync_dm_enrollment_last_publication_generation'"
    ).fetchone() == ("1",)


def test_dm_enrollment_waits_for_a_completed_publication(conn: sqlite3.Connection) -> None:
    worker = FullSyncWorker(cast(FullHistoryPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = FullSyncDmEnrollmentDemandAdapter(worker, account_id=123)
    assert adapter.status(10.0) is None
    conn.execute("UPDATE dialog_directory_state SET status='in_progress'")
    conn.commit()
    assert adapter.status(10.0) is None


@pytest.mark.asyncio
async def test_dm_enrollment_restarts_after_interruption_without_replaying_telegram(
    conn: sqlite3.Connection,
) -> None:
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,type,name,read_inbox_max_id,read_outbox_max_id,identity_complete) VALUES (?,?,?,?,?,1)",
        [(121, "user", "One", 1, 2), (122, "user", "Two", 3, 4)],
    )
    _publish_generation(conn, 7)
    worker = FullSyncWorker(cast(FullHistoryPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    original = worker._consume_one_canonical_dm
    calls = 0

    def fail_once(write_conn: sqlite3.Connection, row: tuple[object, ...], now: int) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted")
        return original(write_conn, row, now)

    worker._consume_one_canonical_dm = fail_once  # type: ignore[method-assign]
    adapter = FullSyncDmEnrollmentDemandAdapter(worker, account_id=123)
    with pytest.raises(RuntimeError, match="interrupted"):
        await adapter.run_slice(_selected_budget(adapter))
    assert (
        conn.execute(
            "SELECT value FROM daemon_state WHERE key='full_sync_dm_enrollment_last_publication_generation'"
        ).fetchone()
        is None
    )
    assert conn.execute("SELECT dialog_id FROM full_history_enrollment").fetchall() == []

    worker._consume_one_canonical_dm = original  # type: ignore[method-assign]
    await adapter.run_slice(_selected_budget(adapter))
    assert conn.execute("SELECT dialog_id FROM full_history_enrollment ORDER BY dialog_id").fetchall() == [
        (121,),
        (122,),
    ]
    assert conn.execute(
        "SELECT value FROM daemon_state WHERE key='full_sync_dm_enrollment_last_publication_generation'"
    ).fetchone() == ("7",)


def test_delta_gap_status_uses_two_hour_fallback_and_immediate_explicit_refresh(conn: sqlite3.Connection) -> None:
    _seed_history_dialog(conn, 201, status="synced", last_delta_checked_at=100)
    conn.execute("UPDATE synced_dialogs SET delta_message_id=0 WHERE dialog_id=201")
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (
            json.dumps(
                {
                    "status": "suspended",
                    "generation": 4,
                    "scan_started_at": 1,
                    "dialog_id_cursor": 201,
                    "message_cursor": 5,
                    "next_run_at": 0,
                    "policy_version": 1,
                    "reason": "account_throttle",
                    "state_changed_at": 10,
                }
            ),
        ),
    )
    conn.commit()
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            raise AssertionError("suspended DM maintenance must not run")

    dm_adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    assert dm_adapter.status(7_300.0) is None
    changes_before = conn.total_changes

    assert adapter.status(7299.0).release_at == 7300.0  # type: ignore[union-attr]
    assert not adapter.status(7299.0).is_ready(7299.0)  # type: ignore[union-attr]
    assert adapter.status(7300.0).is_ready(7300.0)  # type: ignore[union-attr]
    assert conn.total_changes == changes_before

    conn.execute("UPDATE synced_dialogs SET delta_refresh_requested_at = 75 WHERE dialog_id = 201")
    conn.commit()
    assert adapter.status(200.0).release_at == 75.0  # type: ignore[union-attr]
    assert adapter.status(200.0).is_ready(200.0)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_forward_placeholders_retry_without_advancing_cursor(conn: sqlite3.Connection) -> None:
    dialog_id = 299
    _seed_history_dialog(conn, dialog_id, status="synced", last_delta_checked_at=100)
    conn.execute("UPDATE synced_dialogs SET delta_message_id=10 WHERE dialog_id=?", (dialog_id,))
    conn.commit()

    async def send_history(request: GetHistoryRequest) -> object:
        del request
        return types.messages.Messages(messages=[types.MessageEmpty(11, None)], topics=[], chats=[], users=[])

    worker = DeltaSyncWorker(
        TelethonForwardGapPageAdapter(_ForwardHistoryClient(send_history)),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=10_000):
        outcome = await adapter.run_slice(_selected_budget(adapter))
    assert outcome.kind is SliceOutcomeKind.RETRYABLE_FAILURE
    assert conn.execute("SELECT delta_message_id FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        10,
    )


@pytest.mark.asyncio
async def test_legacy_delta_cursor_rescans_immediately_despite_recent_check(conn: sqlite3.Connection) -> None:
    dialog_id = 299
    _seed_history_dialog(conn, dialog_id, status="synced", last_delta_checked_at=100)
    conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES (?,999999,1)", (dialog_id,))
    conn.commit()
    requests: list[GetHistoryRequest] = []

    async def send_history(request: GetHistoryRequest) -> object:
        requests.append(request)
        return types.messages.Messages(messages=[], topics=[], chats=[], users=[])

    worker = DeltaSyncWorker(
        TelethonForwardGapPageAdapter(_ForwardHistoryClient(send_history)),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)
    changes_before = conn.total_changes
    assert adapter.status(101.0).is_ready(101.0)  # type: ignore[union-attr]
    assert conn.total_changes == changes_before
    with patch("mcp_telegram.delta_sync.time.time", return_value=101):
        await adapter.run_slice(_selected_budget(adapter))
    assert len(requests) == 1 and requests[0].min_id == 0
    assert conn.execute(
        "SELECT delta_message_id,last_delta_checked_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (0, 101)
    assert adapter.status(101.0).release_at == 7301.0  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_empty_delta_completion_persists_two_hour_cadence_across_restart(
    conn: sqlite3.Connection,
    db_path: Path,
) -> None:
    dialog_id = 207
    _seed_history_dialog(conn, dialog_id, status="synced", refresh_requested_at=1)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, 10, 1, 'baseline')", (dialog_id,)
    )
    conn.commit()

    async def send_history(_request: GetHistoryRequest) -> object:
        return types.messages.Messages(messages=[], topics=[], chats=[], users=[])

    worker = DeltaSyncWorker(
        TelethonForwardGapPageAdapter(_ForwardHistoryClient(send_history)),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute(
        "SELECT delta_refresh_requested_at, last_delta_checked_at FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone() == (None, 1000)

    restarted_conn = _open_sync_db(db_path)
    try:
        restarted = DeltaGapFillDemandAdapter(
            DeltaSyncWorker(
                cast(ForwardGapPagePort, object()),
                restarted_conn,
                asyncio.Event(),
                writer=inline_writer(restarted_conn),
            ),
            account_id=123,
        )
        assert restarted.status(8199.0).release_at == 8200.0  # type: ignore[union-attr]
        assert not restarted.status(8199.0).is_ready(8199.0)  # type: ignore[union-attr]
        assert restarted.status(8200.0).is_ready(8200.0)  # type: ignore[union-attr]
    finally:
        restarted_conn.close()


@pytest.mark.asyncio
async def test_delta_gap_slice_commits_one_page_and_keeps_durable_continuation(
    conn: sqlite3.Connection,
) -> None:
    dialog_id = 202
    _seed_history_dialog(conn, dialog_id, status="synced", refresh_requested_at=1)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, 100, 1, 'baseline')",
        (dialog_id,),
    )
    conn.commit()
    pages = [[build_mock_message(id=message_id, text=str(message_id)) for message_id in range(101, 201)], []]
    observed_scopes: list[TelegramRpcScope] = []
    observed_limits: list[object] = []

    async def send_history(request: GetHistoryRequest) -> object:
        observed_scopes.append(current_rpc_scope())
        observed_limits.append(request.limit)
        return types.messages.Messages(messages=pages.pop(0), topics=[], chats=[], users=[])

    worker = DeltaSyncWorker(
        TelethonForwardGapPageAdapter(_ForwardHistoryClient(send_history)),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)
    budget = _selected_budget(adapter)

    await adapter.run_slice(budget)

    assert conn.execute("SELECT MAX(message_id) FROM messages WHERE dialog_id = ?", (dialog_id,)).fetchone() == (200,)
    assert (
        conn.execute(
            "SELECT delta_refresh_requested_at, last_delta_checked_at FROM synced_dialogs WHERE dialog_id = ?",
            (dialog_id,),
        ).fetchone()[0]
        is not None
    )
    assert adapter.status(10_000.0).is_ready(10_000.0)  # type: ignore[union-attr]
    assert observed_limits == [100]
    assert observed_scopes[0].demand_kind is DemandKind.DELTA_GAP_FILL
    assert observed_scopes[0].acquisition_kind is AcquisitionKind.MESSAGE_HISTORY_PAGE
    assert observed_scopes[0].attempt_budget is budget

    await adapter.run_slice(_selected_budget(adapter))
    assert (
        conn.execute(
            "SELECT delta_refresh_requested_at, last_delta_checked_at FROM synced_dialogs WHERE dialog_id = ?",
            (dialog_id,),
        ).fetchone()[0]
        is None
    )


@pytest.mark.asyncio
async def test_delta_gap_adapter_resumes_dm_tombstone_cursor_after_restart(conn: sqlite3.Connection) -> None:
    dialog_id = 203
    _seed_history_dialog(conn, dialog_id, status="synced", last_delta_checked_at=100)
    conn.execute("INSERT INTO entities (id, type, updated_at) VALUES (?, 'user', 1)", (dialog_id,))
    conn.executemany(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, ?, 1, 'message')",
        ((dialog_id, message_id) for message_id in range(1, 102)),
    )
    conn.commit()

    class Scanner:
        def __init__(self) -> None:
            self.pages: list[tuple[int, ...]] = []

        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id
            self.pages.append(tuple(message_ids))
            return dm_scan_receipt()

    scanner = Scanner()
    adapter = DmDeletionReconciliationDemandAdapter(conn, scanner, writer=inline_writer(conn), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))
    assert len(scanner.pages) == 1
    assert scanner.pages[0] == tuple(range(1, 101))
    state = cast(
        tuple[str], conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone()
    )[0]
    assert '"message_cursor": 100' in state

    restarted = DmDeletionReconciliationDemandAdapter(conn, scanner, writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await restarted.run_slice(_selected_budget(restarted))
    assert scanner.pages[1] == (101,)


@pytest.mark.asyncio
async def test_dm_empty_and_terminal_scan_persists_weekly_completion(conn: sqlite3.Connection) -> None:
    dialog_id = 209
    _seed_history_dialog(conn, dialog_id, status="synced")
    conn.execute("INSERT INTO entities (id,type,updated_at) VALUES (?,'user',1)", (dialog_id,))
    conn.commit()

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            raise AssertionError("empty DM history must not dispatch a lookup")

    adapter = DmDeletionReconciliationDemandAdapter(
        conn, cast(DmGapScanPage, Scanner()), writer=inline_writer(conn), account_id=123
    )
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        await adapter.run_slice(_selected_budget(adapter))
        await adapter.run_slice(_selected_budget(adapter))

    completed = _dm_reconciliation_state(conn)
    assert completed["status"] == "idle"
    assert completed["generation"] == 1
    assert completed["next_run_at"] == 605_800
    restarted = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    assert restarted.status(605_799).release_at == 605_800  # type: ignore[union-attr]
    assert not restarted.status(605_799).is_ready(605_799)  # type: ignore[union-attr]
    assert restarted.status(605_800).is_ready(605_800)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_delta_gap_tombstone_cursor_does_not_skip_after_earlier_dialog_is_deleted(
    conn: sqlite3.Connection,
) -> None:
    for dialog_id in (203, 204, 205):
        _seed_history_dialog(conn, dialog_id, status="synced", last_delta_checked_at=100)
        conn.execute("INSERT INTO entities (id, type, updated_at) VALUES (?, 'user', 1)", (dialog_id,))
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, 1, 1, 'message')",
            (dialog_id,),
        )
    conn.commit()

    class Scanner:
        def __init__(self) -> None:
            self.dialog_ids: list[int] = []

        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            assert message_ids == (1,)
            self.dialog_ids.append(dialog_id)
            return dm_scan_receipt()

    scanner = Scanner()
    adapter = DmDeletionReconciliationDemandAdapter(conn, scanner, writer=inline_writer(conn), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))
        await adapter.run_slice(_selected_budget(adapter))
    assert scanner.dialog_ids == [203]

    conn.execute("DELETE FROM synced_dialogs WHERE dialog_id=203")
    conn.commit()
    restarted = DmDeletionReconciliationDemandAdapter(conn, scanner, writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await restarted.run_slice(_selected_budget(restarted))

    assert scanner.dialog_ids == [203, 204]
    raw_state = cast(
        tuple[str], conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone()
    )[0]
    state = cast(dict[str, object], json.loads(raw_state))
    assert state["dialog_id_cursor"] == 204
    assert "dialog_index" not in state


@pytest.mark.asyncio
async def test_dm_gap_scan_clears_removed_dialog_message_cursor_for_next_dialog(
    conn: sqlite3.Connection,
) -> None:
    next_dialog_id = 211
    _seed_history_dialog(conn, next_dialog_id, status="synced")
    conn.execute("INSERT INTO entities (id,type,updated_at) VALUES (?,'user',1)", (next_dialog_id,))
    conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES (?,1,1,'next')", (next_dialog_id,))
    checkpoint = {
        "status": "running",
        "generation": 5,
        "scan_started_at": 500,
        "dialog_id_cursor": 210,
        "message_cursor": 100,
        "next_run_at": 0,
        "policy_version": 1,
        "reason": None,
        "state_changed_at": 400,
    }
    conn.execute("INSERT INTO daemon_state(key,value) VALUES ('delta_dm_gap_scan_state',?)", (json.dumps(checkpoint),))
    conn.commit()
    observed: list[tuple[int, tuple[int, ...]]] = []

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            observed.append((dialog_id, tuple(message_ids)))
            return dm_scan_receipt()

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        await adapter.run_slice(_selected_budget(adapter))

    assert observed == [(next_dialog_id, (1,))]
    assert _dm_reconciliation_state(conn)["dialog_id_cursor"] == next_dialog_id
    assert _dm_reconciliation_state(conn)["message_cursor"] == 1


def _seed_dm_reconciliation_page(conn: sqlite3.Connection, dialog_id: int = 211) -> None:
    _seed_history_dialog(conn, dialog_id, status="synced")
    conn.execute("INSERT INTO entities (id, type, updated_at) VALUES (?, 'user', 1)", (dialog_id,))
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, 1, 1, 'kept locally')",
        (dialog_id,),
    )
    conn.commit()


def _dm_reconciliation_state(conn: sqlite3.Connection) -> dict[str, object]:
    row = cast(
        tuple[str], conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone()
    )
    return cast(dict[str, object], json.loads(row[0]))


@pytest.mark.asyncio
async def test_prepare_quarantines_legacy_running_checkpoint_without_advancing_it(conn: sqlite3.Connection) -> None:
    original = {
        "status": "running",
        "generation": 9,
        "scan_started_at": 100,
        "dialog_id_cursor": 211,
        "message_cursor": 1,
        "next_run_at": 0,
    }
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (json.dumps(original),),
    )
    conn.commit()
    _seed_dm_reconciliation_page(conn)
    calls: list[tuple[int, ...]] = []

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id
            calls.append(tuple(message_ids))
            return dm_scan_receipt()

    prepare_dm_deletion_reconciliation(conn, now=200)
    state = _dm_reconciliation_state(conn)
    assert state == {
        **original,
        "status": "suspended",
        "policy_version": 1,
        "reason": "legacy_generation_review",
        "state_changed_at": 200,
    }

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    for now in (200, 1_000, 1_000_000):
        assert adapter.status(float(now)) is None
        with patch("mcp_telegram.delta_sync.time.time", return_value=now):
            await adapter.run_slice(_selected_budget(adapter))
        prepare_dm_deletion_reconciliation(conn, now=now + 1)
    assert calls == []
    assert _dm_reconciliation_state(conn)["message_cursor"] == original["message_cursor"]


@pytest.mark.asyncio
async def test_dm_throttle_suspends_generation_and_never_retries_page(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    calls: list[tuple[int, ...]] = []

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id
            calls.append(tuple(message_ids))
            raise TelegramRpcThrottled(retry_after_seconds=22)

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(TelegramRpcThrottled):
            await adapter.run_slice(_selected_budget(adapter))
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "account_throttle"
    assert _dm_reconciliation_state(conn)["message_cursor"] == 0
    for now in (1_023, 1_000_000):
        assert adapter.status(float(now)) is None
        with patch("mcp_telegram.delta_sync.time.time", return_value=now):
            await adapter.run_slice(_selected_budget(adapter))
    prepare_dm_deletion_reconciliation(conn, now=2_000_000)
    assert calls == [(1,)]
    assert conn.execute("SELECT is_deleted FROM messages WHERE dialog_id=211 AND message_id=1").fetchone() == (0,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_type",
    [
        TelegramRpcAdmissionDeferred,
        RpcAdmissionClosedError,
        RpcAdmissionExpiredError,
        RpcAdmissionSaturatedError,
        RpcAttemptBudgetExhaustedError,
    ],
)
@pytest.mark.parametrize("attempt_evidence", ["none", "budget", "token"])
async def test_dm_typed_deferrals_restore_only_with_zero_dispatch_evidence(
    conn: sqlite3.Connection,
    failure_type: type[BaseException],
    attempt_evidence: str,
) -> None:
    _seed_dm_reconciliation_page(conn)
    token_attempt_counts: list[int] = []

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            token = current_demand_token()
            with rpc_scope(TelegramRpcSource.DELTA_SYNC):
                scope = current_rpc_scope()
                if attempt_evidence == "budget":
                    assert scope.attempt_budget is not None
                    scope.attempt_budget.debit()
                elif attempt_evidence == "token":
                    token.attempt_evidence.record_dispatch()
                token_attempt_counts.append(token.attempt_evidence.actual_attempts)
                if failure_type is TelegramRpcAdmissionDeferred:
                    raise TelegramRpcAdmissionDeferred(retry_after_seconds=3)
                if failure_type is RpcAttemptBudgetExhaustedError:
                    raise RpcAttemptBudgetExhaustedError("slice budget exhausted")
                if failure_type is RpcAdmissionClosedError:
                    raise RpcAdmissionClosedError(scope, "closed")
                if failure_type is RpcAdmissionExpiredError:
                    raise RpcAdmissionExpiredError(scope, "expired")
                raise RpcAdmissionSaturatedError(scope, "saturated")

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    budget = _selected_budget(adapter)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(failure_type):
            await adapter.run_slice(budget)
    state = _dm_reconciliation_state(conn)
    assert state["message_cursor"] == 0
    assert budget.limit == 1
    assert budget.attempts == (1 if attempt_evidence == "budget" else 0)
    assert token_attempt_counts == [1 if attempt_evidence == "token" else 0]
    if attempt_evidence == "none":
        assert state["status"] == "running"
        assert adapter.status(1_000.0).is_ready(1_000.0)  # type: ignore[union-attr]
    else:
        assert state["status"] == "verifying"
        assert adapter.status(1_000.0) is None


@pytest.mark.asyncio
async def test_dm_restore_write_failure_keeps_claim_blocked(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    conn.execute(
        "INSERT INTO daemon_state(key,value) VALUES ('delta_dm_gap_scan_state',?)",
        (
            json.dumps(
                {
                    "status": "running",
                    "generation": 1,
                    "scan_started_at": 900,
                    "dialog_id_cursor": None,
                    "message_cursor": 0,
                    "next_run_at": 0,
                    "policy_version": 1,
                    "reason": None,
                    "state_changed_at": 900,
                }
            ),
        ),
    )
    conn.commit()

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            raise TelegramRpcAdmissionDeferred(retry_after_seconds=3)

    conn.execute(
        """CREATE TRIGGER fail_dm_restore
           BEFORE INSERT ON daemon_state
           WHEN NEW.key='delta_dm_gap_scan_state'
            AND NEW.value LIKE '%\"status\": \"running\"%'
            AND NEW.value LIKE '%\"dialog_id_cursor\": null%'
           BEGIN SELECT RAISE(ABORT, 'injected DM restore failure'); END"""
    )
    conn.commit()
    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(TelegramRpcAdmissionDeferred):
            await adapter.run_slice(_selected_budget(adapter))

    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert adapter.status(1_000_000) is None
    conn.execute("DROP TRIGGER fail_dm_restore")
    conn.commit()
    prepare_dm_deletion_reconciliation(conn, now=2_000)
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "interrupted"


@pytest.mark.asyncio
async def test_dm_admission_deferral_after_nested_dispatch_stays_claimed(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            current_demand_token().attempt_evidence.record_dispatch()
            raise TelegramRpcAdmissionDeferred(retry_after_seconds=3)

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    budget = _selected_budget(adapter)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(TelegramRpcAdmissionDeferred):
            await adapter.run_slice(budget)
    assert budget.attempts == 0
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert adapter.status(1_000.0) is None
    prepare_dm_deletion_reconciliation(conn, now=1_001)
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["missing", "wrong"])
async def test_dm_missing_or_wrong_demand_identity_stays_claimed(
    conn: sqlite3.Connection,
    identity: str,
) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            return dm_scan_receipt()

    @contextmanager
    def invalid_identity(_kind: DemandKind) -> Iterator[object | None]:
        if identity == "missing":
            yield None
        else:
            with task_demand_context(DemandKind.DELTA_GAP_FILL) as token:
                yield token

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.durable_demand_context", invalid_identity):
        with pytest.raises(DmGapScanStateError):
            await adapter.run_slice(_selected_budget(adapter))

    assert calls == 0
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert adapter.status(1_000_000) is None


@pytest.mark.asyncio
async def test_dm_claim_write_failure_prevents_scanner_dispatch(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            assert _dm_reconciliation_state(conn)["status"] == "verifying"
            return dm_scan_receipt()

    conn.execute(
        """CREATE TRIGGER fail_dm_claim
           BEFORE INSERT ON daemon_state
           WHEN NEW.key='delta_dm_gap_scan_state' AND NEW.value LIKE '%\"status\": \"verifying\"%'
           BEGIN SELECT RAISE(ABORT, 'injected DM claim failure'); END"""
    )
    conn.commit()
    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)

    for now in (1_000, 1_001):
        with patch("mcp_telegram.delta_sync.time.time", return_value=now):
            with pytest.raises(sqlite3.IntegrityError, match="injected DM claim failure"):
                await adapter.run_slice(_selected_budget(adapter))

    assert calls == 0
    assert _dm_reconciliation_state(conn)["status"] == "running"
    conn.execute("DROP TRIGGER fail_dm_claim")
    conn.commit()
    restarted = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_001):
        await restarted.run_slice(_selected_budget(restarted))
    assert calls == 1
    assert _dm_reconciliation_state(conn)["status"] == "running"
    assert _dm_reconciliation_state(conn)["message_cursor"] == 1


@pytest.mark.asyncio
async def test_dm_claim_commit_then_error_remains_blocked_after_reconstruction(
    conn: sqlite3.Connection,
) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            return dm_scan_receipt()

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    claim = adapter._claim_page

    def commit_then_error(write_conn: sqlite3.Connection, state: object, now: int) -> object:
        claimed = claim(write_conn, state, now)  # type: ignore[arg-type]
        raise sqlite3.OperationalError("injected post-claim error")

    with patch.object(adapter, "_claim_page", side_effect=commit_then_error):
        with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
            with pytest.raises(sqlite3.OperationalError, match="injected post-claim error"):
                await adapter.run_slice(_selected_budget(adapter))

    assert calls == 0
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    reconstructed = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    assert reconstructed.status(1_000_000) is None
    prepare_dm_deletion_reconciliation(conn, now=2_000)
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "interrupted"
    await reconstructed.run_slice(_selected_budget(reconstructed))
    assert calls == 0


@pytest.mark.asyncio
async def test_dm_throttle_remains_claimed_when_suspension_write_fails(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            raise TelegramRpcThrottled(retry_after_seconds=22)

    conn.execute(
        """CREATE TRIGGER fail_dm_suspend
           BEFORE INSERT ON daemon_state
           WHEN NEW.key='delta_dm_gap_scan_state' AND NEW.value LIKE '%\"reason\": \"account_throttle\"%'
           BEGIN SELECT RAISE(ABORT, 'injected DM suspend failure'); END"""
    )
    conn.commit()
    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(TelegramRpcThrottled):
            await adapter.run_slice(_selected_budget(adapter))

    assert calls == 1
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert adapter.status(1_000_000) is None
    prepare_dm_deletion_reconciliation(conn, now=2_000)
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "interrupted"
    assert calls == 1


@pytest.mark.asyncio
async def test_dm_unknown_failure_stays_verifying_until_startup_quarantines_it(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            raise RuntimeError("unknown page outcome")

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(RuntimeError, match="unknown page outcome"):
            await adapter.run_slice(_selected_budget(adapter))
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert adapter.status(1_000.0) is None
    with patch("mcp_telegram.delta_sync.time.time", return_value=2_000):
        await adapter.run_slice(_selected_budget(adapter))
    prepare_dm_deletion_reconciliation(conn, now=2_001)
    assert _dm_reconciliation_state(conn)["status"] == "suspended"
    assert _dm_reconciliation_state(conn)["reason"] == "interrupted"
    assert calls == 1


@pytest.mark.asyncio
async def test_dm_success_before_cursor_commit_failure_stays_claimed(conn: sqlite3.Connection) -> None:
    _seed_dm_reconciliation_page(conn)
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            return dm_scan_receipt()

    conn.execute(
        """CREATE TRIGGER fail_dm_cursor_commit
           BEFORE INSERT ON daemon_state
           WHEN NEW.key='delta_dm_gap_scan_state' AND NEW.value LIKE '%\"message_cursor\": 1%'
           BEGIN SELECT RAISE(ABORT, 'injected cursor commit failure'); END"""
    )
    conn.commit()
    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1_000):
        with pytest.raises(sqlite3.IntegrityError, match="injected cursor commit failure"):
            await adapter.run_slice(_selected_budget(adapter))
    assert calls == 1
    assert _dm_reconciliation_state(conn)["status"] == "verifying"
    assert _dm_reconciliation_state(conn)["message_cursor"] == 0
    assert adapter.status(1_000_000) is None
    prepare_dm_deletion_reconciliation(conn, now=2_000)
    state = _dm_reconciliation_state(conn)
    assert state["status"] == "suspended"
    assert state["reason"] == "interrupted"
    assert state["message_cursor"] == 0
    assert conn.execute("SELECT is_deleted FROM messages WHERE dialog_id=211 AND message_id=1").fetchone() == (0,)


def test_prepare_fails_closed_on_corrupt_dm_scan_state(conn: sqlite3.Connection) -> None:
    original = "{invalid"
    conn.execute("INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)", (original,))
    conn.commit()
    prepare_dm_deletion_reconciliation(conn, now=100)
    assert conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone() == (original,)
    assert (
        DmDeletionReconciliationDemandAdapter(
            conn, cast(DmGapScanPage, None), writer=inline_writer(conn), account_id=123
        ).status(100.0)
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [None, "", "  ", "null", "[]", "{broken", "{}", '{"generation":' + "9" * 5_000 + "}"],
)
async def test_invalid_dm_checkpoint_stays_raw_and_blocks_all_pages(
    conn: sqlite3.Connection,
    payload: str | None,
) -> None:
    _seed_dm_reconciliation_page(conn)
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (payload,),
    )
    conn.commit()
    calls = 0

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            nonlocal calls
            del dialog_id, message_ids
            calls += 1
            return dm_scan_receipt()

    before = cast(
        tuple[object, ...] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone(),
    )
    prepare_dm_deletion_reconciliation(conn, now=500)
    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    assert adapter.status(10_000_000.0) is None
    assert calls == 0
    assert conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone() == before


def test_dm_checkpoint_sql_read_failure_is_not_contained_as_metadata(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE daemon_state")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        prepare_dm_deletion_reconciliation(conn, now=500)

    class Scanner:
        async def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> DmScanReceipt:
            del dialog_id, message_ids
            return dm_scan_receipt()

    adapter = DmDeletionReconciliationDemandAdapter(conn, Scanner(), writer=inline_writer(conn), account_id=123)
    with pytest.raises(sqlite3.OperationalError):
        adapter.status(500.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_type",
    [
        TelegramRpcAdmissionDeferred,
        TelegramRpcThrottled,
        RpcAdmissionClosedError,
        RpcAttemptBudgetExhaustedError,
        RPCError,
    ],
)
async def test_delta_gap_adapter_propagates_coordinator_outcomes_without_checkpoint(
    conn: sqlite3.Connection,
    failure_type: type[BaseException],
) -> None:
    dialog_id = 206
    _seed_history_dialog(conn, dialog_id, status="synced", refresh_requested_at=1)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text) VALUES (?, 10, 1, 'baseline')", (dialog_id,)
    )
    conn.commit()

    async def send_history(_request: GetHistoryRequest) -> object:
        if failure_type is TelegramRpcAdmissionDeferred:
            raise TelegramRpcAdmissionDeferred(retry_after_seconds=7)
        if failure_type is TelegramRpcThrottled:
            raise TelegramRpcThrottled(retry_after_seconds=11)
        if failure_type is RpcAdmissionClosedError:
            raise RpcAdmissionClosedError(current_rpc_scope(), "scheduler closed")
        if failure_type is RpcAttemptBudgetExhaustedError:
            raise RpcAttemptBudgetExhaustedError("slice attempt budget exhausted")
        raise RPCError(None, "delta failed")

    adapter = DeltaGapFillDemandAdapter(
        DeltaSyncWorker(
            TelethonForwardGapPageAdapter(_ForwardHistoryClient(send_history)),
            conn,
            asyncio.Event(),
            writer=inline_writer(conn),
        ),
        account_id=123,
    )

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        if failure_type is RPCError:
            await adapter.run_slice(_selected_budget(adapter))
        else:
            with pytest.raises(failure_type):
                await adapter.run_slice(_selected_budget(adapter))
    assert conn.execute(
        "SELECT delta_refresh_requested_at, last_delta_checked_at FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone() == (1, None)
    if failure_type is RPCError:
        assert conn.execute("SELECT delta_retry_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
            None,
        )
        assert adapter.status(1000.0).is_ready(1000.0)  # type: ignore[union-attr]
    else:
        assert conn.execute("SELECT delta_retry_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
            None,
        )
        assert adapter.status(1000.0).is_ready(1000.0)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_selected_total_repair_stops_after_access_loss(conn: sqlite3.Connection) -> None:
    dialog_id = 204
    _seed_history_dialog(conn, dialog_id, status="synced")
    client = _RawHistoryClient(AsyncMock(return_value=MockTotalList([], total=17)))
    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(client),
        conn,
        asyncio.Event(),
        total_messages_probe=TelethonHistoryAccessProbe(client),
        writer=inline_writer(conn),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    budget = _selected_budget(adapter)
    conn.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=?", (dialog_id,))
    conn.commit()
    outcome = await adapter.run_slice(budget)
    assert outcome.kind is SliceOutcomeKind.STALE
    assert conn.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        None,
    )


@pytest.mark.asyncio
async def test_full_sync_total_repair_uses_durable_retry_boundary(conn: sqlite3.Connection) -> None:
    dialog_id = 204
    _seed_history_dialog(conn, dialog_id, status="synced")
    conn.execute("UPDATE synced_dialogs SET total_messages=NULL WHERE dialog_id=?", (dialog_id,))
    conn.commit()

    calls = 0

    async def get_messages(**_kwargs: object) -> MockTotalList:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary Telegram failure")
        return MockTotalList([], total=17)

    client = _RawHistoryClient(get_messages)
    worker = FullSyncWorker(
        TelethonFullHistoryPageAdapter(client),
        conn,
        asyncio.Event(),
        total_messages_probe=TelethonHistoryAccessProbe(client),
        writer=inline_writer(conn),
    )
    adapter = FullSyncDemandAdapter(worker, account_id=123)
    with patch("mcp_telegram.sync_worker.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))
    assert calls == 1
    assert conn.execute(
        "SELECT full_sync_retry_at,total_messages FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (None, None)
    assert (
        conn.execute("SELECT value FROM daemon_state WHERE key='full_sync_total_messages_repair_retry_at'").fetchone()
        is None
    )

    with patch("mcp_telegram.sync_worker.time.time", return_value=1001):
        assert adapter.status(1001.0).is_ready(1001.0)  # type: ignore[union-attr]
        await adapter.run_slice(_selected_budget(adapter))
    assert calls == 2

    assert calls == 2
    assert conn.execute("SELECT total_messages FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (17,)


@pytest.mark.asyncio
async def test_full_sync_total_repair_persists_access_loss_reason(conn: sqlite3.Connection) -> None:
    dialog_id = 205
    _seed_history_dialog(conn, dialog_id, status="synced")

    class AccessLostProbe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            del dialog_id
            raise MessageHistoryAccessLostError("history access lost", reason_code="ChannelPrivateError")

    worker = FullSyncWorker(
        cast(FullHistoryPagePort, object()),
        conn,
        asyncio.Event(),
        total_messages_probe=AccessLostProbe(),
        writer=inline_writer(conn),
    )

    adapter = FullSyncDemandAdapter(worker, account_id=123)
    await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "access_lost",
    )
    assert conn.execute(
        "SELECT reason_code FROM conversation_history_events WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == ("ChannelPrivateError",)


@pytest.mark.asyncio
async def test_full_sync_page_adapter_defers_failed_peer_and_preserves_progress(conn: sqlite3.Connection) -> None:
    dialog_id = 207
    _seed_history_dialog(conn, dialog_id, status="syncing")
    conn.execute("UPDATE synced_dialogs SET sync_progress=77 WHERE dialog_id=?", (dialog_id,))
    conn.commit()

    async def get_messages(**_kwargs: object) -> MockTotalList:
        raise RPCError(None, "history failed")

    client = _RawHistoryClient(get_messages)
    adapter = FullSyncDemandAdapter(
        FullSyncWorker(TelethonFullHistoryPageAdapter(client), conn, asyncio.Event(), writer=inline_writer(conn)),
        account_id=123,
    )
    with patch("mcp_telegram.sync_worker.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))
    assert conn.execute("SELECT full_sync_retry_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        None,
    )
    with patch("mcp_telegram.sync_worker.time.time", return_value=1001):
        assert adapter.status(1001.0).is_ready(1001.0)  # type: ignore[union-attr]
    assert conn.execute(
        "SELECT status, sync_progress FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (
        "syncing",
        77,
    )


@pytest.mark.asyncio
async def test_full_sync_page_adapter_defers_to_coordinator_without_local_sleep(conn: sqlite3.Connection) -> None:
    dialog_id = 208
    _seed_history_dialog(conn, dialog_id, status="syncing")

    async def get_messages(**_kwargs: object) -> MockTotalList:
        raise TelegramRpcAdmissionDeferred(retry_after_seconds=9)

    client = _RawHistoryClient(get_messages)
    adapter = FullSyncDemandAdapter(
        FullSyncWorker(TelethonFullHistoryPageAdapter(client), conn, asyncio.Event(), writer=inline_writer(conn)),
        account_id=123,
    )
    with pytest.raises(TelegramRpcAdmissionDeferred):
        await adapter.run_slice(_selected_budget(adapter))


@pytest.mark.parametrize(
    ("configured", "environ", "enabled"),
    [
        (True, {}, True),
        (False, {}, False),
        (True, {"ACCESS_PROBE_ENABLED": "false"}, False),
        (False, {"ACCESS_PROBE_ENABLED": "yes"}, True),
    ],
)
def test_access_probe_configuration_controls_adapter_selection(
    conn: sqlite3.Connection, configured: bool, environ: dict[str, str], enabled: bool
) -> None:
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (987, 'access_lost', 1)")
    conn.commit()
    scheduling = resolve_scheduling_config(SchedulingConfig(access_probe_enabled=configured), environ)
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(
        worker, _access_probe_policy_from_scheduling(scheduling), _ProbeScope(), account_id=123
    )
    assert (adapter.status(0) is not None) is enabled


@pytest.mark.asyncio
async def test_access_probe_adapter_restores_non_enrolled_peer_with_precise_scope(conn: sqlite3.Connection) -> None:
    dialog_id = 301
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at) VALUES (?, 'access_lost', 1)",
        (dialog_id,),
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=False)
    conn.commit()
    observed_scopes: list[TelegramRpcScope] = []

    async def get_messages(**_kwargs: object) -> MockTotalList:
        observed_scopes.append(current_rpc_scope())
        return MockTotalList([], total=0)

    client = _RawHistoryClient(get_messages)
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), TelethonHistoryAccessProbe(client), account_id=123)
    changes_before = conn.total_changes

    assert adapter.status(500.0).release_at == 101.0  # type: ignore[union-attr]
    assert conn.total_changes == changes_before
    budget = _selected_budget(adapter)
    await adapter.run_slice(budget)

    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone() != (
        "access_lost",
    )
    assert observed_scopes[0].demand_kind is DemandKind.DELTA_ACCESS_PROBE
    assert observed_scopes[0].acquisition_kind is AcquisitionKind.MESSAGE_LOOKUP
    assert observed_scopes[0].attempt_budget is budget


@pytest.mark.asyncio
async def test_access_probe_adapter_persists_probe_to_gap_fill_handoff(conn: sqlite3.Connection) -> None:  # noqa: PLR0914
    dialog_id = 302
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at) VALUES (?, 'access_lost', 1)",
        (dialog_id,),
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=True)
    conn.commit()
    get_messages = AsyncMock(return_value=MockTotalList([], total=12))
    observed_roots: list[tuple[DemandKind, float]] = []

    async def send_history(_request: GetHistoryRequest) -> object:
        token = current_demand_token()
        observed_roots.append((token.kind, token.admission_deadline))
        return types.messages.Messages(messages=[], topics=[], chats=[], users=[])

    client = _ForwardHistoryClient(send_history)
    client.get_messages = get_messages  # type: ignore[method-assign]
    worker = DeltaSyncWorker(TelethonForwardGapPageAdapter(client), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), TelethonHistoryAccessProbe(client), account_id=123)

    await adapter.run_slice(_selected_budget(adapter))

    get_messages.assert_awaited_once()
    assert conn.execute(
        "SELECT stage, total_messages FROM delta_access_recovery_state WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == ("gap_fill", 12)
    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "access_lost",
    )

    class Observer:
        def __init__(self) -> None:
            self.rows: list[tuple[Mapping[str, int], str]] = []

        def observe_delta_gap_fill(self, metrics: Mapping[str, int], *, reason: str) -> None:
            self.rows.append((metrics, reason))

    observer = Observer()
    original_gap_slice = worker.fetch_delta_slice_for_dialog
    recovery_root: list[tuple[DemandKind, float, DemandKind, float]] = []

    async def observe_recovery_root(  # noqa: PLR0913
        dialog_id: int,
        *,
        expected_completion_generation: int | None = None,
        expected_revision: str | None = None,
        profile_owner_account_id: int | None = None,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        access_loss_observer: Callable[[MembershipSignalCounts], None] | None = None,
        recovery: _DurableAccessRecovery | None = None,
    ) -> int:
        before = current_demand_token()
        result = await original_gap_slice(
            dialog_id,
            expected_completion_generation=expected_completion_generation,
            expected_revision=expected_revision,
            profile_owner_account_id=profile_owner_account_id,
            membership_observer=membership_observer,
            access_loss_observer=access_loss_observer,
            recovery=recovery,
        )
        after = current_demand_token()
        recovery_root.append((before.kind, before.admission_deadline, after.kind, after.admission_deadline))
        return result

    worker.fetch_delta_slice_for_dialog = observe_recovery_root
    restarted = DeltaAccessProbeDemandAdapter(
        worker, _delta_policy(), TelethonHistoryAccessProbe(client), account_id=123, observer=observer
    )
    await restarted.run_slice(_selected_budget(restarted))

    assert observed_roots and all(kind is DemandKind.DELTA_ACCESS_PROBE for kind, _ in observed_roots)
    assert len(recovery_root) == 1
    before_kind, before_deadline, after_kind, after_deadline = recovery_root[0]
    assert (before_kind, after_kind) == (DemandKind.DELTA_ACCESS_PROBE, DemandKind.DELTA_ACCESS_PROBE)
    assert before_deadline == after_deadline
    assert len(observer.rows) == 1
    recovery_metrics, _ = observer.rows[0]
    assert recovery_metrics["recovery"] == recovery_metrics["recovery_completion_count"] == 1
    assert recovery_metrics["completed"] == 1
    assert (
        recovery_metrics["slice_count"]
        == recovery_metrics["completed"] + recovery_metrics["deferred"] + recovery_metrics["failed"]
    )
    assert recovery_metrics["fetched_count"] == sum(
        recovery_metrics[key]
        for key in ("new_key_count", "preexisting_key_count", "uncommitted_unique_count", "duplicate_count")
    )
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=?", (dialog_id,)).fetchone() is None
    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == ("syncing",)


@pytest.mark.asyncio
async def test_access_probe_runs_exact_excluded_sibling_and_rejects_its_stale_revision(
    conn: sqlite3.Connection,
) -> None:
    dialog_ids = (-1000000401, -402)
    for dialog_id in dialog_ids:
        conn.execute(
            "INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (?, 'access_lost', 1)",
            (dialog_id,),
        )
        seed_full_history_enrollment(conn, dialog_id, enabled=True)
    conn.commit()
    calls: list[int] = []

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            calls.append(dialog_id)
            return HistoryAccessProbeResult(10, ())

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        first = adapter.status(1000.0)
        assert first is not None and first.selected is not None
        selected = adapter.status(1000.0, excluded=frozenset({first.selected}))
        assert selected is not None and selected.selected is not None
        assert selected.selected.key.target == "probe:-402"
        conn.execute("UPDATE synced_dialogs SET access_lost_at=2 WHERE dialog_id=-402")
        conn.commit()
        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=selected.selected))
        assert outcome.kind is SliceOutcomeKind.STALE
        assert calls == []

        conn.execute("UPDATE synced_dialogs SET access_lost_at=1 WHERE dialog_id=-402")
        conn.commit()
        fresh = adapter.status(1000.0, excluded=frozenset({first.selected}))
        assert fresh is not None and fresh.selected is not None
        await adapter.run_slice(RpcAttemptBudget(limit=1, selected=fresh.selected))

    assert calls == [-402]
    assert conn.execute("SELECT total_messages FROM delta_access_recovery_state WHERE dialog_id=-402").fetchone() == (
        10,
    )
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=-1000000401").fetchone() is None


@pytest.mark.asyncio
async def test_access_recovery_runs_exact_excluded_sibling(conn: sqlite3.Connection) -> None:
    for dialog_id in (411, 412):
        conn.execute(
            "INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (?, 'access_lost', 1)",
            (dialog_id,),
        )
        seed_full_history_enrollment(conn, dialog_id, enabled=True)
        conn.execute(
            "INSERT INTO delta_access_recovery_state"
            "(dialog_id,stage,total_messages,probe_succeeded_at,retry_at,updated_at) "
            "VALUES (?, 'gap_fill', 5, 10, NULL, 10)",
            (dialog_id,),
        )
    conn.executemany(
        "INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (?, ?, 1)",
        [
            (row[0], field)
            for row in cast(
                list[tuple[int]], conn.execute("SELECT dialog_id FROM delta_access_recovery_state").fetchall()
            )
            for field in ("access_state", "access_recovery_witness")
        ],
    )
    conn.commit()
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            del dialog_id
            raise AssertionError("recovery slice must not probe")

    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123)
    recovered: list[int] = []

    async def run_exact_recovery(_budget: RpcAttemptBudget, recovery: _DurableAccessRecovery) -> str:
        recovered.append(recovery.dialog_id)
        return "successor"

    adapter._run_observed_recovery_slice = run_exact_recovery  # type: ignore[method-assign]
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        first = adapter.status(1000.0)
        assert first is not None and first.selected is not None
        selected = adapter.status(1000.0, excluded=frozenset({first.selected}))
        assert selected is not None and selected.selected is not None
        assert selected.selected.key.target == "recovery:412"
        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=selected.selected))

    assert outcome.kind is SliceOutcomeKind.PROGRESSED
    assert recovered == [412]


@pytest.mark.asyncio
async def test_recovery_query_failure_does_not_reuse_prior_slice_metrics(conn: sqlite3.Connection) -> None:
    dialog_id = 304
    _seed_history_dialog(conn, dialog_id, status="synced", refresh_requested_at=1)
    conn.execute("INSERT INTO messages(dialog_id, message_id, sent_at) VALUES (?, ?, 1)", (dialog_id, 10))
    conn.executemany(
        "INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (?, ?, 1)",
        [
            (row[0], field)
            for row in cast(
                list[tuple[int]], conn.execute("SELECT dialog_id FROM delta_access_recovery_state").fetchall()
            )
            for field in ("access_state", "access_recovery_witness")
        ],
    )
    conn.commit()

    async def send_history(_request: GetHistoryRequest) -> object:
        messages = cast(
            list[types.TypeMessage],
            [build_mock_message(id=message_id, text=f"message {message_id}") for message_id in range(11, 18)],
        )
        return types.messages.Messages(messages=messages, topics=[], chats=[], users=[])

    client = _ForwardHistoryClient(send_history)
    worker = DeltaSyncWorker(TelethonForwardGapPageAdapter(client), conn, asyncio.Event(), writer=inline_writer(conn))

    class Observer:
        def __init__(self) -> None:
            self.rows: list[tuple[Mapping[str, int], str]] = []

        def observe_delta_gap_fill(self, metrics: Mapping[str, int], *, reason: str) -> None:
            self.rows.append((metrics, reason))

    observer = Observer()
    scheduled = DeltaGapFillDemandAdapter(worker, observer=observer, account_id=123)
    await scheduled.run_slice(_selected_budget(scheduled))
    assert observer.rows[-1][0]["new_key_count"] == 7

    conn.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=?", (dialog_id,))
    conn.execute(
        "INSERT INTO delta_access_recovery_state(dialog_id,stage,total_messages,probe_succeeded_at,retry_at,updated_at) "
        "VALUES (?, 'gap_fill', 20, 1, NULL, 1)",
        (dialog_id,),
    )
    conn.executemany(
        "INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (?, ?, 1)",
        [
            (row[0], field)
            for row in cast(
                list[tuple[int]], conn.execute("SELECT dialog_id FROM delta_access_recovery_state").fetchall()
            )
            for field in ("access_state", "access_recovery_witness")
        ],
    )
    conn.commit()
    adapter = DeltaAccessProbeDemandAdapter(
        worker, _delta_policy(), TelethonHistoryAccessProbe(client), account_id=123, observer=observer
    )

    with patch("mcp_telegram.delta_sync.full_history_enabled", side_effect=RuntimeError("lookup failed")):
        with pytest.raises(RuntimeError, match="lookup failed"):
            await adapter.run_slice(_selected_budget(adapter))

    metrics, reason = observer.rows[-1]
    assert reason == "error"
    assert metrics["recovery"] == 1
    assert metrics["failed"] == 1
    assert metrics["fetched_count"] == metrics["new_key_count"] == 0
    assert metrics["page_count"] == 0


@pytest.mark.asyncio
async def test_non_enrolled_recovery_is_observed_as_skipped_not_terminal(conn: sqlite3.Connection) -> None:
    dialog_id = 306
    _seed_history_dialog(conn, dialog_id, status="access_lost")
    conn.execute("UPDATE full_history_enrollment SET enabled=0 WHERE dialog_id=?", (dialog_id,))
    conn.execute(
        "INSERT INTO delta_access_recovery_state(dialog_id,stage,total_messages,probe_succeeded_at,retry_at,updated_at) "
        "VALUES (?, 'gap_fill', 20, 1, NULL, 1)",
        (dialog_id,),
    )
    conn.executemany(
        "INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (?, ?, 1)",
        [
            (row[0], field)
            for row in cast(
                list[tuple[int]], conn.execute("SELECT dialog_id FROM delta_access_recovery_state").fetchall()
            )
            for field in ("access_state", "access_recovery_witness")
        ],
    )
    conn.commit()

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            raise AssertionError(f"unexpected probe for {dialog_id}")

    class Observer:
        def __init__(self) -> None:
            self.rows: list[tuple[Mapping[str, int], str]] = []

        def observe_delta_gap_fill(self, metrics: Mapping[str, int], *, reason: str) -> None:
            self.rows.append((metrics, reason))

    observer = Observer()
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123, observer=observer)

    await adapter.run_slice(_selected_budget(adapter))

    assert len(observer.rows) == 1
    metrics, reason = observer.rows[0]
    assert reason == "skipped"
    assert metrics["completed"] == metrics["recovery_completion_count"] == 1
    assert metrics["terminal_count"] == metrics["page_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_kind", "raises", "retry_at", "reason"),
    [
        ("flood", False, 1100, "flood_wait"),
        ("budget", True, None, "budget_exhausted"),
    ],
)
async def test_access_recovery_retains_local_flood_retry_and_observes_budget_deferral(
    conn: sqlite3.Connection,
    error_kind: str,
    raises: bool,
    retry_at: int | None,
    reason: str,
) -> None:
    dialog_id = 305
    _seed_history_dialog(conn, dialog_id, status="access_lost")
    conn.execute("INSERT INTO messages(dialog_id, message_id, sent_at) VALUES (?, ?, 1)", (dialog_id, 10))
    conn.execute(
        "INSERT INTO delta_access_recovery_state(dialog_id,stage,total_messages,probe_succeeded_at,retry_at,updated_at) "
        "VALUES (?, 'gap_fill', 10, 1, NULL, 1)",
        (dialog_id,),
    )
    conn.executemany(
        "INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (?, ?, 1)",
        [
            (row[0], field)
            for row in cast(
                list[tuple[int]], conn.execute("SELECT dialog_id FROM delta_access_recovery_state").fetchall()
            )
            for field in ("access_state", "access_recovery_witness")
        ],
    )
    conn.commit()

    class HistoryPort(_ProbeScope):
        async def fetch_page(
            self,
            _dialog_id: int,
            *,
            after_message_id: int,
            should_stop: object,
        ) -> object:
            del after_message_id, should_stop
            if error_kind == "flood":
                raise TelegramRpcThrottled(retry_after_seconds=600)
            raise RpcAttemptBudgetExhaustedError("budget exhausted")

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            del dialog_id
            return HistoryAccessProbeResult(10, ())

    class Observer:
        def __init__(self) -> None:
            self.rows: list[tuple[Mapping[str, int], str]] = []

        def observe_delta_gap_fill(self, metrics: Mapping[str, int], *, reason: str) -> None:
            self.rows.append((metrics, reason))

    observer = Observer()
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, HistoryPort()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123, observer=observer)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        if raises:
            with pytest.raises(RpcAttemptBudgetExhaustedError):
                await adapter.run_slice(_selected_budget(adapter))
        else:
            await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute(
        "SELECT retry_at FROM delta_access_recovery_state WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (retry_at,)
    assert len(observer.rows) == 1
    metrics, observed_reason = observer.rows[0]
    assert observed_reason == reason
    assert metrics["deferred"] == 1
    assert metrics["completed"] == metrics["failed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_kind", "expected_retry"),
    [
        ("deferred", 1007),
        ("access", 1100),
        ("flood", 1200),
        ("network", 1100),
        ("rpc", 1100),
    ],
)
async def test_access_probe_slice_records_retry_policy_for_probe_outcomes(
    conn: sqlite3.Connection,
    error_kind: str,
    expected_retry: int | None,
) -> None:
    """Probe failures preserve access_lost and apply their documented retry policy."""
    dialog_id = 303
    _seed_history_dialog(conn, dialog_id, status="access_lost")
    get_messages = AsyncMock()

    async def fail(**_kwargs: object) -> object:
        if error_kind == "deferred":
            raise TelegramRpcAdmissionDeferred(retry_after_seconds=7)
        if error_kind == "saturated":
            raise RpcAdmissionSaturatedError(current_rpc_scope(), "probe capacity is full")
        if error_kind == "expired":
            raise RpcAdmissionExpiredError(current_rpc_scope(), "probe deadline elapsed")
        if error_kind == "access":
            raise ChannelPrivateError(request=None)
        if error_kind == "flood":
            raise TelegramRpcThrottled(retry_after_seconds=200)
        if error_kind == "network":
            raise OSError("probe connection reset")
        raise RPCError(None, "probe RPC failed")

    get_messages.side_effect = fail
    client = _RawHistoryClient(get_messages)
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), TelethonHistoryAccessProbe(client), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "access_lost",
    )
    assert conn.execute(
        "SELECT access_next_revalidate_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (expected_retry,)
    assert conn.execute("SELECT access_loss_scope FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "history" if error_kind == "access" else None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error_kind", ["saturated", "expired"])
async def test_access_probe_propagates_admission_failure_without_retry_boundary(
    conn: sqlite3.Connection,
    error_kind: str,
) -> None:
    dialog_id = 304
    _seed_history_dialog(conn, dialog_id, status="access_lost")

    class AdmissionFailureProbe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            del dialog_id
            if error_kind == "saturated":
                raise RpcAdmissionSaturatedError(current_rpc_scope(), "probe capacity is full")
            raise RpcAdmissionExpiredError(current_rpc_scope(), "probe deadline elapsed")

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), AdmissionFailureProbe(), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        with pytest.raises((RpcAdmissionSaturatedError, RpcAdmissionExpiredError)):
            await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute(
        "SELECT access_next_revalidate_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (None,)


@pytest.mark.asyncio
async def test_access_probe_propagates_exhausted_slice_budget(conn: sqlite3.Connection) -> None:
    dialog_id = 304
    _seed_history_dialog(conn, dialog_id, status="access_lost")

    class ExhaustedProbe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            del dialog_id
            raise RpcAttemptBudgetExhaustedError("slice attempt budget exhausted")

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), ExhaustedProbe(), account_id=123)

    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        with pytest.raises(RpcAttemptBudgetExhaustedError):
            await adapter.run_slice(_selected_budget(adapter))

    assert conn.execute(
        "SELECT access_next_revalidate_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (None,)
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=?", (dialog_id,)).fetchone() is None


@pytest.mark.asyncio
async def test_dialog_light_adapter_clears_one_durable_dirty_flag(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type, needs_refresh, snapshot_at) VALUES (401, 'old', 'user', 1, 1)"
    )
    conn.commit()
    observed_scopes: list[TelegramRpcScope] = []

    async def get_entity(_dialog_id: int) -> object:
        observed_scopes.append(current_rpc_scope())
        return SimpleNamespace(
            id=401,
            first_name="new",
            last_name=None,
            title=None,
            username=None,
            access_hash=1,
            bot=False,
            broadcast=False,
            date=None,
            forum=False,
        )

    worker = DialogReconciliationWorker(
        SimpleNamespace(get_entity=get_entity), conn, asyncio.Event(), writer=inline_writer(conn)
    )
    adapter = DialogLightReconciliationDemandAdapter(worker, account_id=123)
    changes_before = conn.total_changes
    assert adapter.status(10.0) is not None
    assert conn.total_changes == changes_before
    budget = _selected_budget(adapter, limit=8)

    await adapter.run_slice(budget)

    assert adapter.status(10.0) is None
    assert observed_scopes[0].demand_kind is DemandKind.DIALOG_LIGHT_RECONCILIATION
    assert observed_scopes[0].acquisition_kind is AcquisitionKind.ENTITY_LOOKUP
    assert observed_scopes[0].attempt_budget is budget


@pytest.mark.asyncio
async def test_dialog_light_refresh_treats_deleted_row_as_stale(conn: sqlite3.Connection) -> None:
    worker = DialogReconciliationWorker(
        SimpleNamespace(get_entity=AsyncMock()), conn, asyncio.Event(), writer=inline_writer(conn)
    )

    assert await worker._refresh_light_dialog(999999) == (False, None)


@pytest.mark.parametrize(("retry_at", "expected"), [(None, 1100), (1050, 1050), (1200, 1200)])
def test_access_probe_scheduler_uses_explicit_deadline(
    conn: sqlite3.Connection, retry_at: int | None, expected: int
) -> None:
    conn.execute(
        "INSERT INTO synced_dialogs(dialog_id,status,access_lost_at,access_next_revalidate_at) "
        "VALUES (987, 'access_lost', 1000, ?)",
        (retry_at,),
    )
    conn.commit()
    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), _ProbeScope(), account_id=123)
    status = adapter.status(0)
    assert status is not None and status.release_at == expected


@pytest.mark.asyncio
async def test_later_access_loss_fences_pending_probe(conn: sqlite3.Connection) -> None:
    from mcp_telegram.access_lifecycle import set_access_lost
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.sync_transactions import write_transaction

    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (988, 'access_lost', 1)")
    seed_full_history_enrollment(conn, 988, enabled=False)
    conn.commit()

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            with write_transaction(conn):
                order = allocate_observation_order(conn)
                set_access_lost(conn, dialog_id, 2, profile_owner_account_id=123, observation_order=order)
            return HistoryAccessProbeResult(10, ())

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123)
    await adapter.run_slice(_selected_budget(adapter))
    assert conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=988").fetchone() == ("access_lost",)
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=988").fetchone() is None


@pytest.mark.asyncio
async def test_new_loss_invalidates_persisted_recovery(conn: sqlite3.Connection) -> None:
    from mcp_telegram.access_lifecycle import set_access_lost
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.sync_transactions import write_transaction

    conn.execute("INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (989, 'access_lost', 1)")
    seed_full_history_enrollment(conn, 989, enabled=True)
    conn.commit()

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            return HistoryAccessProbeResult(10, ())

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123)
    await adapter.run_slice(_selected_budget(adapter))
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=989").fetchone()
    with write_transaction(conn):
        order = allocate_observation_order(conn)
        set_access_lost(conn, 989, 2, profile_owner_account_id=123, observation_order=order)
    assert conn.execute("SELECT 1 FROM delta_access_recovery_state WHERE dialog_id=989").fetchone() is None
    status = adapter.status(1000)
    assert status is not None and status.selected is not None and status.selected.key.target == "probe:989"


@pytest.mark.asyncio
@pytest.mark.parametrize("crossing", ["account", "restored", "new_loss", "retry_floor"])
@pytest.mark.parametrize("failure", ["timeout", "deferred", "flood"])
async def test_delayed_probe_error_respects_new_state_and_retry_floor(
    conn: sqlite3.Connection, crossing: str, failure: str
) -> None:
    from mcp_telegram.access_lifecycle import (
        set_access_lost,
    )
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.sync_transactions import write_transaction

    dialog_id = 990
    conn.execute(
        "INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (?, 'access_lost', 1)", (dialog_id,)
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=False)
    conn.commit()
    started, release = asyncio.Event(), asyncio.Event()

    class DelayedProbe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            started.set()
            await release.wait()
            if failure == "deferred":
                raise TelegramRpcAdmissionDeferred(retry_after_seconds=7)
            if failure == "flood":
                raise TelegramRpcThrottled(retry_after_seconds=200)
            raise TimeoutError("late failure")

    worker = DeltaSyncWorker(cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=inline_writer(conn))
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), DelayedProbe(), account_id=123)
    observed_time = 1000
    with patch("mcp_telegram.delta_sync.time.time", side_effect=lambda: observed_time):
        task = asyncio.create_task(adapter.run_slice(_selected_budget(adapter)))
        await started.wait()
        with write_transaction(conn):
            if crossing == "account":
                conn.execute("UPDATE dialog_directory_state SET account_id=456 WHERE singleton=1")
            elif crossing == "new_loss":
                order = allocate_observation_order(conn)
                set_access_lost(conn, dialog_id, 1001, profile_owner_account_id=123, observation_order=order)
            elif crossing == "retry_floor":
                conn.execute("UPDATE synced_dialogs SET access_next_revalidate_at=2000 WHERE dialog_id=?", (dialog_id,))
        if crossing == "restored":

            class SuccessfulProbe(_ProbeScope):
                async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
                    return HistoryAccessProbeResult(10, ())

            successful = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), SuccessfulProbe(), account_id=123)
            await successful.run_slice(_selected_budget(successful))
        before = cast(
            tuple[str, int | None, int | None] | None,
            conn.execute(
                "SELECT status,access_last_revalidated_at,access_next_revalidate_at FROM synced_dialogs WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        facts_before = conn.execute("SELECT * FROM dialog_fact_observations ORDER BY dialog_id,field").fetchall()
        jobs_before = conn.execute("SELECT * FROM entity_profile_refresh_state ORDER BY entity_id").fetchall()
        observed_time = 1010
        release.set()
        await task
    after = cast(
        tuple[str, int | None, int | None] | None,
        conn.execute(
            "SELECT status,access_last_revalidated_at,access_next_revalidate_at FROM synced_dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    if crossing == "retry_floor":
        assert after == ("access_lost", 1010, 2000)
    else:
        assert after == before
    assert conn.execute("SELECT * FROM dialog_fact_observations ORDER BY dialog_id,field").fetchall() == facts_before
    assert conn.execute("SELECT * FROM entity_profile_refresh_state ORDER BY entity_id").fetchall() == jobs_before


@pytest.mark.asyncio
@pytest.mark.parametrize("crossing", ["new_loss", "same_second_loss", "retry_floor"])
async def test_probe_rechecks_selection_after_writer_queue(conn: sqlite3.Connection, crossing: str) -> None:
    from mcp_telegram.access_lifecycle import set_access_lost
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.sqlite_writer import SQLiteWriter
    from mcp_telegram.sync_transactions import write_transaction

    dialog_id = 991
    conn.execute(
        "INSERT INTO synced_dialogs(dialog_id,status,access_lost_at) VALUES (?, 'access_lost', 1)", (dialog_id,)
    )
    conn.commit()
    queued, release = asyncio.Event(), asyncio.Event()

    class DelayedWriter:
        async def run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
            queued.set()
            await release.wait()
            return operation(conn)

    class Probe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            raise AssertionError("stale selection must not call Telegram")

    worker = DeltaSyncWorker(
        cast(ForwardGapPagePort, object()), conn, asyncio.Event(), writer=cast(SQLiteWriter, DelayedWriter())
    )
    adapter = DeltaAccessProbeDemandAdapter(worker, _delta_policy(), Probe(), account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", return_value=1000):
        task = asyncio.create_task(adapter.run_slice(_selected_budget(adapter)))
        await queued.wait()
        with write_transaction(conn):
            if crossing == "retry_floor":
                conn.execute("UPDATE synced_dialogs SET access_next_revalidate_at=2000 WHERE dialog_id=?", (dialog_id,))
            else:
                order = allocate_observation_order(conn)
                lost_at = 1 if crossing == "same_second_loss" else 1000
                set_access_lost(conn, dialog_id, lost_at, profile_owner_account_id=123, observation_order=order)
        release.set()
        outcome = await task
    expected = SliceOutcomeKind.DEFERRED if crossing == "retry_floor" else SliceOutcomeKind.STALE
    assert outcome.kind is expected
    assert conn.execute(
        "SELECT access_last_revalidated_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (None,)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["full_total", "delta_page"])
async def test_delayed_access_loss_persists_rpc_error_time(conn: sqlite3.Connection, path: str) -> None:
    from mcp_telegram.message_history.contracts import MessageHistoryAccessLostError
    from mcp_telegram.sqlite_writer import SQLiteWriter

    dialog_id = 992
    _seed_history_dialog(conn, dialog_id, status="synced")
    queued, release = asyncio.Event(), asyncio.Event()
    clock = 1000

    class DelayedWriter:
        calls = 0

        async def run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
            self.calls += 1
            if self.calls == 2:
                queued.set()
                await release.wait()
            return operation(conn)

    class FailingProbe(_ProbeScope):
        async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
            nonlocal clock
            clock = 1001
            raise MessageHistoryAccessLostError("private", reason_code="private")

    class FailingHistory(_ProbeScope):
        async def fetch_page(self, dialog_id: int, *, after_message_id: int, should_stop: Callable[[], bool]) -> object:
            nonlocal clock
            clock = 1001
            raise MessageHistoryAccessLostError("private", reason_code="private")

    writer = cast(SQLiteWriter, DelayedWriter())
    if path == "full_total":
        probe = FailingProbe()
        full = FullSyncWorker(
            cast(FullHistoryPagePort, object()),
            conn,
            asyncio.Event(),
            writer=writer,
            total_messages_probe=probe,
        )
        work = full._probe_total_messages_for_repair(dialog_id, 123, probe)
    else:
        delta = DeltaSyncWorker(cast(ForwardGapPagePort, FailingHistory()), conn, asyncio.Event(), writer=writer)
        work = delta.fetch_delta_slice_for_dialog(dialog_id, profile_owner_account_id=123)
    with patch("mcp_telegram.delta_sync.time.time", side_effect=lambda: clock):
        task = asyncio.ensure_future(work)
        await queued.wait()
        clock = 2000
        release.set()
        await task
    assert conn.execute("SELECT access_lost_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        1001,
    )
    assert conn.execute(
        "SELECT occurred_at FROM conversation_history_events WHERE dialog_id=? AND kind='access_lost'", (dialog_id,)
    ).fetchone() == (1001,)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["status", "account", "generation"])
async def test_delta_rechecks_selected_scope_before_rpc(conn: sqlite3.Connection, change: str) -> None:
    dialog_id = 299
    _seed_history_dialog(conn, dialog_id, status="synced", last_delta_checked_at=100)
    conn.execute("UPDATE synced_dialogs SET delta_message_id=10 WHERE dialog_id=?", (dialog_id,))
    conn.commit()

    async def forbidden_rpc(request: GetHistoryRequest) -> object:
        raise AssertionError(f"stale selection dispatched {request}")

    worker = DeltaSyncWorker(
        TelethonForwardGapPageAdapter(_ForwardHistoryClient(forbidden_rpc)),
        conn,
        asyncio.Event(),
        writer=inline_writer(conn),
    )
    adapter = DeltaGapFillDemandAdapter(worker, account_id=123)
    selected = _selected_budget(adapter)
    persist = adapter._persist_peer_cursor

    def change_after_validation(db: sqlite3.Connection, peer: int) -> None:
        persist(db, peer)
        if change == "status":
            db.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=?", (peer,))
        elif change == "account":
            db.execute("UPDATE dialog_directory_state SET account_id=456 WHERE singleton=1")
        else:
            db.execute(
                "UPDATE synced_dialogs SET delta_refresh_generation=delta_refresh_generation+1 WHERE dialog_id=?",
                (peer,),
            )
        db.commit()

    with patch.object(adapter, "_persist_peer_cursor", side_effect=change_after_validation):
        with patch("mcp_telegram.delta_sync.time.time", return_value=10_000):
            outcome = await adapter.run_slice(selected)
    assert outcome.kind is SliceOutcomeKind.STALE
