"""The production gate owns actual vendor writes and SQLite safety receipts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from telethon.crypto import AuthKey
from telethon.errors import FloodWaitError, ServerError
from telethon.network.connection.tcpfull import FullPacketCodec
from telethon.network.requeststate import RequestState
from telethon.sessions import MemorySession
from telethon.tl import functions, types
from telethon.tl.core import RpcResult, TLMessage
from telethon.tl.functions import channels, messages
from telethon.tl.functions.updates import GetStateRequest
from telethon.tl.tlobject import TLObject

from mcp_telegram import telegram_rpc
from mcp_telegram.config import RuntimeObservationConfig, TelegramRpcSchedulerConfig
from mcp_telegram.peer_access import PeerAccess
from mcp_telegram.rpc_admission_observations import RpcAdmissionObservationAggregator
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import (
    ensure_sync_schema,
    load_account_cooldown_until_utc,
    load_rpc_safety_owners,
    load_rpc_safety_record,
    open_sync_db_reader,
    save_rpc_safety_record,
)
from mcp_telegram.telegram_demand import (
    AcquisitionKind,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    RpcAttemptEvidence,
    RpcReadTimeoutError,
)
from mcp_telegram.telegram_demand_progress import WorkKey, WorkRevision
from mcp_telegram.telegram_rpc import (
    TelegramRpcBudget,
    TelegramRpcGate,
    TelegramRpcSafetyLedger,
    TelegramRpcSafetyStore,
    _AdmissionAwareSender,
    _AuxPhotoAuthority,
    _AuxPhotoLease,
    _TransportBoundaryState,
)
from mcp_telegram.telegram_rpc_consumers import DemandKind, demand_contract
from mcp_telegram.telegram_rpc_scheduler import (
    RpcAdmissionClosedError,
    RpcAdmissionExpiredError,
    RpcAdmissionSaturatedError,
    RpcServiceClass,
    TelegramRpcScope,
    TelegramRpcSource,
)
from mcp_telegram.telegram_transport import (
    GuardedConnectionTcpFull,
    GuardedMTProtoPlainSender,
    GuardedMTProtoSender,
    TransportWriteError,
    _RequestState,
)
from tests.helpers import reset_rpc_process_policy
from tests.test_rpc_admission_observations import _Recorder
from tests.test_telegram_transport import _Writer


@dataclass(frozen=True)
class _Circuit:
    open: bool = False

    def detail(self) -> str:
        return "test_hold"


type _WireHarness = tuple[TelegramRpcGate, GuardedMTProtoSender, GuardedConnectionTcpFull, _Writer]


def _enqueue_ack_snapshot(sender: GuardedMTProtoSender, message_ids: list[int]) -> _RequestState:
    token = sender._control_origin.set((asyncio.current_task(), "ack"))
    try:
        sender._send_queue.append(cast(_RequestState, RequestState(types.MsgsAck(message_ids))))
        sender._snapshot_ack()
        assert sender._fresh_ack is not None
        state = sender._fresh_ack
    finally:
        sender._control_origin.reset(token)
    return state


@pytest.fixture
async def wire(
    tmp_path: Path,
) -> AsyncIterator[_WireHarness]:
    reset_rpc_process_policy()
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    reader = open_sync_db_reader(path)
    writer = await SQLiteWriter.open(path)

    async def save(expected: str | None, encoded: str) -> None:
        await writer.run(lambda conn: save_rpc_safety_record(conn, expected, encoded))

    store = TelegramRpcSafetyStore(
        lambda: load_rpc_safety_record(reader),
        save,
        lambda: load_account_cooldown_until_utc(reader),
        lambda: load_rpc_safety_owners(reader),
    )
    session = MemorySession()
    session.set_dc(2, "127.0.0.1", 443)
    session.auth_key = AuthKey(bytes(range(256)))
    gate = TelegramRpcGate(
        session,
        1,
        "test",
        rpc_budget=TelegramRpcBudget(30, 60),
        circuit_status=_Circuit,
        fallback_wait_seconds=1,
        cooldown_buffer_seconds=0,
        transient_retry_delays_seconds=(),
        scheduler_policy=TelegramRpcSchedulerConfig(),
        safety_store=store,
    )
    await gate.verify_startup_account(42)
    auth = gate.retained_auth_scope()
    assert auth is not None
    access = PeerAccess(auth)
    await writer.run(access.bind)
    gate.bind_peer_access(access)
    sender = cast(GuardedMTProtoSender, gate._main_sender)
    connection = GuardedConnectionTcpFull("127.0.0.1", 443, 2, loggers=gate._log)
    connection.bind_owner(sender)
    connection._connected = True
    sink = _Writer()
    connection._writer = cast(asyncio.StreamWriter, sink)
    connection._codec = FullPacketCodec(connection)
    sender._connection = connection
    sender._user_connected = True
    gate._transport_state = _TransportBoundaryState.READY
    try:
        yield gate, sender, connection, sink
    finally:
        for state in tuple(sender._owned_states):
            if not state.future.done():
                state.future.cancel()
        await asyncio.sleep(0)
        await asyncio.gather(*sender._observing, return_exceptions=True)
        await gate._admission_scheduler.close()
        await connection.disconnect()
        await writer.run(access.unbind)
        await writer.aclose()
        reader.close()
        reset_rpc_process_policy()


async def test_actual_write_has_durable_intent_before_bytes_and_settles_after_result(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    budget = RpcAttemptBudget(2)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    assert len(cast(dict[str, object], record["intents"])) == 1
    assert sink.frames == [] and budget.attempts == 0 and state.msg_id is None
    assert sender.write_packet(packet, connection._send)
    assert len(sink.frames) == 1 and budget.attempts == 1 and state.msg_id is not None
    state.future.set_result("complete")
    assert await result == "complete"
    settled = gate._safety_store.load_record()
    assert settled is not None
    assert cast(dict[str, object], json.loads(settled))["intents"] == {}


async def test_queued_peer_loss_rejects_physical_write_and_restoration_does_not_revive_token(
    wire: _WireHarness,
) -> None:
    from mcp_telegram.peer_access import PeerAccessRejectedError

    gate, sender, connection, sink = wire
    auth = gate.retained_auth_scope()
    assert auth is not None
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE synced_dialogs (dialog_id INTEGER, status TEXT)")
    access = gate._peer_access
    assert access is not None
    budget = RpcAttemptBudget(2)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    future = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    access.revoke(11)
    conn.execute("INSERT INTO synced_dialogs VALUES (11, 'access_lost')")
    conn.commit()
    access.reconcile(conn)
    access.revoke(11)
    conn.execute("UPDATE synced_dialogs SET status='active' WHERE dialog_id=11")
    conn.commit()
    access.reconcile(conn)
    assert not sender.write_packet(packet, connection._send)
    with pytest.raises(PeerAccessRejectedError):
        await future
    assert sink.frames == [] and budget.attempts == 0
    assert access.claim(access.capture(auth, (11,), None))
    conn.close()


async def test_peer_loss_after_claim_never_replays_or_erases_uncertain_outcome(wire: _WireHarness) -> None:
    from mcp_telegram.peer_access import PeerAccessRejectedError

    gate, sender, connection, sink = wire
    access = gate._peer_access
    assert access is not None
    budget = RpcAttemptBudget(2)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    future = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    access.revoke(11)
    gate._admission_scheduler._next_write_at = 0
    await sender._prepare_state(state)
    assert not sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    with pytest.raises(PeerAccessRejectedError) as rejected:
        await future
    assert rejected.value.was_claimed
    assert len(sink.frames) == 1 and budget.attempts == 1
    status = gate.account_safety_status()
    assert status is not None and status["unresolved_request_count"] == 1


async def test_only_selected_access_probe_can_write_to_lost_peer(wire: _WireHarness) -> None:
    from mcp_telegram.peer_access import PeerAccessRejectedError

    gate, sender, connection, sink = wire
    access = gate._peer_access
    assert access is not None
    access.revoke(11)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE synced_dialogs(dialog_id INTEGER, status TEXT)")
    conn.execute("INSERT INTO synced_dialogs VALUES (11, 'access_lost')")
    access.reconcile(conn)
    selected = WorkRevision(WorkKey(DemandKind.DELTA_ACCESS_PROBE, 42, "probe:11"), "1")
    budget = RpcAttemptBudget(1, selected=selected)
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(DemandKind.DELTA_ACCESS_PROBE).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=DemandKind.DELTA_ACCESS_PROBE,
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    wrong = replace(scope, demand_kind=DemandKind.DELTA_GAP_FILL)
    with pytest.raises(PeerAccessRejectedError):
        sender.send_owned(request, wrong)
    future = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    assert sender.write_packet(packet, connection._send)
    access.revoke(11)
    state.future.set_result(True)
    assert await future is True
    assert len(sink.frames) == 1 and budget.attempts == 1
    conn.close()


def test_canonical_method_identity_distinguishes_namespaces() -> None:
    from mcp_telegram.telegram_rpc import _canonical_wire_method

    assert _canonical_wire_method(messages.GetMessagesRequest([])) != _canonical_wire_method(
        channels.GetMessagesRequest(types.InputChannelEmpty(), [])
    )


async def test_raw_flood_revokes_a_pregranted_write_before_any_receipt_task_runs(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    now = [time.monotonic()]
    monkeypatch.setattr(telegram_rpc, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    gate._admission_scheduler._clock = lambda: now[0]
    futures: list[asyncio.Future[object]] = []
    packets = []
    budgets = [RpcAttemptBudget(2), RpcAttemptBudget(2)]
    for budget in budgets:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            now[0] + 10,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
        )
        futures.append(sender.send_owned(GetStateRequest(), scope))
        state = await sender._send_queue.next_state()
        await sender._prepare_state(state)
        packets.append(connection._send_queue.get_nowait())
    assert sender.write_packet(packets[0], connection._send)
    now[0] += 2
    assert gate._admission_scheduler._next_write_at <= now[0]
    packets[0].state.state.future.set_exception(FloodWaitError(GetStateRequest(), capture=7))
    # No event-loop yield: the durable receipt and async observer have not run.
    assert not sender.write_packet(packets[1], connection._send)
    assert len(sink.frames) == 1
    assert [budget.attempts for budget in budgets] == [1, 0]
    with pytest.raises(FloodWaitError):
        await futures[0]
    assert gate._ensure_safety_ledger().floor_deadline > now[0]


@pytest.mark.parametrize(
    "error_name", ["FLOOD_WAIT", "FLOOD_PREMIUM_WAIT", "FLOOD_TEST_PHONE_WAIT", "success", "save_failure"]
)
async def test_flood_after_finished_timeout_blocks_pregranted_write(  # noqa: PLR0914, PLR0915 - real wire and storage
    wire: _WireHarness, error_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    kind = DemandKind.DELTA_GAP_FILL
    selected = WorkRevision(WorkKey(kind, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(kind).service_class,
        time.monotonic() + 100,
        asyncio.current_task(),
        demand_kind=kind,
        acquisition_kind=AcquisitionKind.MESSAGE_HISTORY_PAGE,
        attempt_budget=RpcAttemptBudget(2, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    result = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    owner = sender.require_owned(state).owner
    sender.retire_read_timeout(result, owner)
    with pytest.raises(RpcReadTimeoutError):
        await result
    assert state not in sender._owned_states and state.msg_id not in sender._pending_state
    second_result = sender.send_owned(GetStateRequest(), replace(scope, attempt_budget=RpcAttemptBudget(2)))
    second_state = await sender._send_queue.next_state()
    await sender._prepare_state(second_state)
    packet = connection._send_queue.get_nowait()
    before = cast(dict[str, object], json.loads(cast(str, gate._safety_store.load_record())))
    baseline = telegram_rpc._COOLDOWN_DEADLINE
    if error_name == "save_failure":

        async def fail_save(expected: str | None, encoded: str) -> None:
            raise OSError("receipt storage failed")

        monkeypatch.setattr(gate._ensure_safety_ledger(), "_store", replace(gate._safety_store, save_record=fail_save))
    response = (
        RpcResult(state.msg_id, bytes.fromhex("b5757299"), None)
        if error_name == "success"
        else RpcResult(
            state.msg_id,
            None,
            types.RpcError(420, f"{error_name if error_name != 'save_failure' else 'FLOOD_WAIT'}_60"),
        )
    )
    await sender._handle_rpc_result(TLMessage(123, 0, response))
    assert state not in sender._owned_states and state.msg_id not in sender._pending_state
    assert isinstance(result.exception(), RpcReadTimeoutError)
    if error_name == "success":
        assert baseline == telegram_rpc._COOLDOWN_DEADLINE
        assert sender.write_packet(packet, connection._send)
        second_state.future.set_result("complete")
        assert await second_result == "complete"
        return
    assert time.monotonic() + 59 < telegram_rpc._COOLDOWN_DEADLINE
    assert not sender.write_packet(packet, connection._send)
    assert len(sink.frames) == 1
    if error_name == "save_failure":
        receipt = next(iter(gate._cooldown_save_tasks.values()))
        with pytest.raises(OSError, match="receipt storage failed"):
            await receipt
        assert gate._ensure_safety_ledger().protection_reason == "safety_storage_failure"
        assert time.monotonic() + 59 < telegram_rpc._COOLDOWN_DEADLINE
        second_state.future.cancel()
        await asyncio.gather(second_result, return_exceptions=True)
        return
    await gate._drain_cooldown_saves()
    record = cast(dict[str, object], json.loads(cast(str, gate._safety_store.load_record())))
    assert cast(dict[str, float], record["floor"])["until_utc"] > time.time() + 59
    assert record["intents"] == before["intents"] and record["methods"] == before["methods"]
    dc_id, key_id = gate._offline_wire_identity()
    reloaded = TelegramRpcSafetyLedger(gate._safety_store, dc_id=dc_id, key_id=key_id)
    assert time.monotonic() + 59 < reloaded.floor_deadline
    second_state.future.cancel()
    await asyncio.gather(second_result, return_exceptions=True)


async def test_orphan_errors_respect_sender_identity_and_bootstrap(wire: _WireHarness) -> None:
    gate, sender, _, _ = wire
    ledger = gate._ensure_safety_ledger()
    scope = cast(dict[str, object], ledger._record["scope"])
    baseline = telegram_rpc._COOLDOWN_DEADLINE
    error = types.RpcError(420, "FLOOD_WAIT_60")
    scope["key_id"] = 123
    await sender._handle_rpc_result(TLMessage(1, 0, RpcResult(999, None, error)))
    assert baseline == telegram_rpc._COOLDOWN_DEADLINE
    scope["key_id"] = gate._offline_wire_identity()[1]
    scope["stage"] = "transport_only"
    scope["account_id"] = None
    await sender._handle_rpc_result(TLMessage(1, 0, RpcResult(999, None, types.RpcError(400, "BAD"))))
    assert baseline == telegram_rpc._COOLDOWN_DEADLINE
    await sender._handle_rpc_result(TLMessage(1, 0, RpcResult(999, None, error)))
    assert time.monotonic() + 59 < telegram_rpc._COOLDOWN_DEADLINE
    await gate._drain_cooldown_saves()


async def test_revoked_auxiliary_flood_keeps_same_account_only(wire: _WireHarness) -> None:
    gate, sender, _, _ = wire
    scope = gate.retained_auth_scope()
    assert scope is not None
    lease = cast(_AuxPhotoLease, SimpleNamespace(gate=gate, scope=scope, sender=sender, revoked=True))
    authority = _AuxPhotoAuthority(lease)
    error = FloodWaitError(None, capture=60)
    record_scope = cast(dict[str, object], gate._ensure_safety_ledger()._record["scope"])
    baseline = telegram_rpc._COOLDOWN_DEADLINE
    record_scope["account_id"] = scope.account_id + 1
    authority.observe_orphan_error_now(sender, error)
    assert baseline == telegram_rpc._COOLDOWN_DEADLINE
    record_scope["account_id"] = scope.account_id
    authority.observe_orphan_error_now(sender, error)
    assert time.monotonic() + 59 < telegram_rpc._COOLDOWN_DEADLINE
    await gate._drain_cooldown_saves()


async def test_late_flood_after_read_timeout_blocks_pregranted_write(  # noqa: PLR0914 - real gate and wire
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    now = [time.monotonic()]
    monkeypatch.setattr(telegram_rpc, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    gate._admission_scheduler._clock = lambda: now[0]
    kind = DemandKind.DELTA_GAP_FILL
    selected = WorkRevision(WorkKey(kind, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(kind).service_class,
        now[0] + 100,
        asyncio.current_task(),
        demand_kind=kind,
        acquisition_kind=AcquisitionKind.MESSAGE_HISTORY_PAGE,
        attempt_budget=RpcAttemptBudget(2, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    result = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    first = connection._send_queue.get_nowait()
    assert sender.write_packet(first, connection._send)
    now[0] += 2
    second_result = sender.send_owned(GetStateRequest(), replace(scope, attempt_budget=RpcAttemptBudget(2)))
    second_state = await sender._send_queue.next_state()
    await sender._prepare_state(second_state)
    second = connection._send_queue.get_nowait()
    entered, release = asyncio.Event(), asyncio.Event()
    observe = gate.observe_result

    async def hold(owner: object, error: BaseException | None, value: object = None) -> BaseException | None:
        entered.set()
        await release.wait()
        return await observe(owner, error, value)

    monkeypatch.setattr(gate, "observe_result", hold)
    owner = sender.require_owned(state).owner
    sender.retire_read_timeout(result, owner)
    await asyncio.wait_for(entered.wait(), 1)
    try:
        await sender._handle_rpc_result(
            TLMessage(123, 0, RpcResult(state.msg_id, None, types.RpcError(420, "FLOOD_WAIT_60")))
        )
        assert now[0] + 60 == telegram_rpc._COOLDOWN_DEADLINE
        assert not sender.write_packet(second, connection._send)
        assert len(sink.frames) == 1
        release.set()
        with pytest.raises(RpcReadTimeoutError):
            await result
        await gate._drain_cooldown_saves()
        assert gate._ensure_safety_ledger().floor_deadline > now[0] + 59
    finally:
        release.set()
        if not second_result.done():
            second_state.future.cancel()
        await asyncio.gather(result, second_result, return_exceptions=True)


async def test_cancelled_logical_owner_cannot_revive_after_task_uncancel(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    cancelled = asyncio.Event()
    release = asyncio.Event()
    budget = RpcAttemptBudget(1)

    async def caller() -> None:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 10,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
        )
        try:
            await _AdmissionAwareSender(gate, scope).send(GetStateRequest())
        except asyncio.CancelledError:
            task = asyncio.current_task()
            assert task is not None
            task.uncancel()
            cancelled.set()
            await release.wait()

    task = asyncio.create_task(caller())
    state = await sender._send_queue.next_state()
    try:
        task.cancel()
        await cancelled.wait()
        assert not task.done() and not task.cancelling()
        with pytest.raises(asyncio.CancelledError):
            await sender._prepare_state(state)
        assert sink.frames == [] and budget.attempts == 0
        assert connection._send_queue.empty()
        assert gate._wire_fault is None
    finally:
        release.set()
        await task


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_response_timeout_starts_at_claim_and_stops_before_receipt(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, cancel_caller: bool
) -> None:
    gate, sender, connection, _sink = wire
    started, release = asyncio.Event(), asyncio.Event()
    ledger = gate._ensure_safety_ledger()
    original = cast(Callable[..., Awaitable[object]], ledger.complete)

    async def held_complete(*args: object, **kwargs: object) -> object:
        started.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ledger, "complete", held_complete)
    budget = RpcAttemptBudget(2)

    async def call() -> object:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 5,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
            response_timeout_seconds=0.06,
        )
        return await _AdmissionAwareSender(gate, scope).send(GetStateRequest())

    task = asyncio.create_task(call())
    state = await sender._send_queue.next_state()
    try:
        await asyncio.sleep(0.09)
        assert not task.done() and budget.attempts == 0
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        state.future.set_result("complete")
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.09)
        assert not task.done() and budget.attempts == 1
        if cancel_caller:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.set()
        if cancel_caller:
            await asyncio.gather(*sender._observing)
            assert ledger._record["intents"] == {}
        else:
            assert await task == "complete"
    finally:
        release.set()


async def test_response_timeout_after_first_claim_does_not_renew_on_replay(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    budget = RpcAttemptBudget(2)

    async def call() -> object:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 5,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
            response_timeout_seconds=0.12,
        )
        return await _AdmissionAwareSender(gate, scope).send(GetStateRequest())

    task = asyncio.create_task(call())
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    await asyncio.sleep(0.07)
    gate._admission_scheduler._next_write_at = 0.0
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(task, 0.1)
    assert len(sink.frames) == 2 and budget.attempts == 2
    state.future.set_result("late")
    await asyncio.gather(*sender._observing)


@pytest.mark.parametrize("response_received", [False, True])
async def test_exhausted_replay_preserves_original_outcome(wire: _WireHarness, response_received: bool) -> None:
    gate, sender, connection, sink = wire
    budget = RpcAttemptBudget(1)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    if response_received:
        state.future.set_result("complete")
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await sender._prepare_state(state)
    if response_received:
        assert await result == "complete"
    else:
        with pytest.raises(RpcAttemptBudgetExhaustedError):
            await result
    await asyncio.gather(*sender._observing)
    assert len(sink.frames) == budget.attempts == 1
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    intents = cast(dict[str, dict[str, object]], record["intents"])
    if response_received:
        assert intents == {}
        assert gate.account_safety_status() is None
    else:
        assert [item["phase"] for item in intents.values()] == ["unknown"]
        status = gate.account_safety_status()
        assert status is not None and status["reason"] == "unresolved_outbound_outcome"


async def test_response_timeout_does_not_run_during_durable_intent_preparation(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, _sink = wire
    prepared, release = asyncio.Event(), asyncio.Event()
    ledger = gate._ensure_safety_ledger()
    original = cast(Callable[..., Awaitable[object]], ledger.prepare)

    async def held_prepare(*args: object, **kwargs: object) -> object:
        result = await original(*args, **kwargs)
        prepared.set()
        await release.wait()
        return result

    monkeypatch.setattr(ledger, "prepare", held_prepare)
    budget = RpcAttemptBudget(1)

    async def call() -> object:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 5,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
            response_timeout_seconds=0.06,
        )
        return await _AdmissionAwareSender(gate, scope).send(GetStateRequest())

    task = asyncio.create_task(call())
    state = await sender._send_queue.next_state()
    preparing = asyncio.create_task(sender._prepare_state(state))
    try:
        await asyncio.wait_for(prepared.wait(), 2)
        await asyncio.sleep(0.09)
        assert not task.done() and budget.attempts == 0
        release.set()
        await preparing
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        state.future.set_result("complete")
        assert await task == "complete"
    finally:
        release.set()


async def test_admission_expired_deferral_uses_scheduler_retry_policy(wire: _WireHarness) -> None:
    gate = wire[0]
    before = time.monotonic()
    result = gate.admission_expired_deferral("test.method")
    assert result.method_key == "test.method" and result.reason == "admission_expired"
    assert result.retry_after_seconds == gate._scheduler_policy.admission_retry_seconds
    delay = result.retry_after_seconds
    assert delay is not None and result.eligible_at is not None and result.eligible_at >= before + delay


async def test_expired_scheduler_outcome_uses_shared_deferral(wire: _WireHarness) -> None:
    gate = wire[0]
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 1,
        asyncio.current_task(),
        request_method="test.method",
    )
    from mcp_telegram.telegram_rpc_scheduler import TelegramRpcAdmissionDeferred

    with pytest.raises(TelegramRpcAdmissionDeferred) as caught:
        await gate._handle_admission_deferral(
            scope, RpcAdmissionExpiredError(scope, "expired"), request=GetStateRequest(), connection_owned=False
        )
    assert caught.value.reason == "admission_expired" and caught.value.method_key == "test.method"
    assert caught.value.eligible_at is not None


async def test_parent_deadline_before_claim_is_admission_expiry(wire: _WireHarness) -> None:
    gate, sender, _connection, sink = wire
    budget = RpcAttemptBudget(1)

    async def call() -> object:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 0.05,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=RpcAttemptEvidence(),
            response_timeout_seconds=0.01,
        )
        return await _AdmissionAwareSender(gate, scope).send(GetStateRequest())

    task = asyncio.create_task(call())
    state = await sender._send_queue.next_state()
    with pytest.raises(RpcAdmissionExpiredError):
        await task
    assert not sink.frames and budget.attempts == 0 and gate._wire_fault is None
    with pytest.raises(asyncio.CancelledError):
        await sender._prepare_state(state)


async def test_pregranted_shared_budget_exhaustion_does_not_drop_transport(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    now = [time.monotonic()]
    monkeypatch.setattr(telegram_rpc, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    gate._admission_scheduler._clock = lambda: now[0]
    budget = RpcAttemptBudget(1)
    evidence = RpcAttemptEvidence()
    futures: list[asyncio.Future[object]] = []
    packets = []
    for _ in range(2):
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            now[0] + 10,
            asyncio.current_task(),
            attempt_budget=budget,
            attempt_evidence=evidence,
        )
        futures.append(sender.send_owned(GetStateRequest(), scope))
        state = await sender._send_queue.next_state()
        await sender._prepare_state(state)
        packets.append(connection._send_queue.get_nowait())
    assert sender.write_packet(packets[0], connection._send)
    now[0] += 2
    assert not sender.write_packet(packets[1], connection._send)
    state = await sender._send_queue.next_state()
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await sender._prepare_state(state)
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await futures[1]
    packets[0].state.state.future.set_result("first")
    assert await futures[0] == "first"
    assert len(sink.frames) == 1 and budget.attempts == 1
    assert connection._connected and gate._wire_fault is None
    assert not any(gate._admission_scheduler.active_depths().values())


async def test_revoked_written_owner_keeps_its_late_flood_receipt(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def caller() -> None:
        scope = TelegramRpcScope(
            TelegramRpcSource.MCP_INTERACTIVE,
            RpcServiceClass.INTERACTIVE,
            time.monotonic() + 10,
            asyncio.current_task(),
            attempt_budget=RpcAttemptBudget(1),
            attempt_evidence=RpcAttemptEvidence(),
        )
        try:
            await _AdmissionAwareSender(gate, scope).send(GetStateRequest())
        except asyncio.CancelledError:
            task = asyncio.current_task()
            assert task is not None
            task.uncancel()
            cancelled.set()
            await release.wait()

    task = asyncio.create_task(caller())
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    public = sender._owned_states[state].result
    assert public is not None
    assert sender.write_packet(packet, connection._send)
    try:
        task.cancel()
        await cancelled.wait()
        assert not state.future.done() and len(sink.frames) == 1
        assert gate._wire_fault is None
        state.future.set_exception(FloodWaitError(GetStateRequest(), capture=7))
        with pytest.raises(FloodWaitError):
            await public
        assert gate._ensure_safety_ledger().floor_deadline > time.monotonic()
        assert not any(gate._admission_scheduler.active_depths().values())
    finally:
        release.set()
        await task


@pytest.mark.parametrize("reason", ["unresolved_outbound_outcome", "flood_wait_circuit_open"])
async def test_protocol_controls_remain_owned_during_application_protection(wire: _WireHarness, reason: str) -> None:
    gate, _, _, _ = wire
    ledger = gate._ensure_safety_ledger()
    ledger._record["protection"] = reason
    assert gate._control_scope_valid()
    for request, origin in (
        (types.MsgsAck([1]), "ack"),
        (functions.PingRequest(1), "ping"),
        (types.MsgsStateInfo(1, ""), "state_info"),
    ):
        owner = gate._require_wire_owner(
            gate.register_protocol(request, bytes(request), cast(telegram_rpc.ProtocolOrigin, origin))
        )
        assert owner.scope.transport_control and not owner.scope.transport_bootstrap
        assert owner.scope.attempt_budget is not None
        assert gate._wire_release_at(owner.scope) == 0
    with pytest.raises(RuntimeError, match="unclassified"):
        gate.register_protocol(GetStateRequest(), bytes(GetStateRequest()), "ack")
    request = functions.ReqPqMultiRequest(1)
    with pytest.raises(RuntimeError, match="lifecycle capability"):
        gate.register_protocol(request, bytes(request), "auth")
    gate._connection_capability = gate._capture_connection_capability()
    owner = gate._require_wire_owner(gate.register_protocol(request, bytes(request), "auth"))
    assert owner.scope.transport_bootstrap and not owner.scope.transport_control
    assert owner.scope.attempt_budget is gate._connection_capability.attempt_budget


@pytest.mark.parametrize(
    "reason", ["safety_auth_scope_mismatch", "safety_canonical_owner_mismatch", "authentication_account_mismatch"]
)
async def test_live_identity_rejection_denies_protocol_controls(wire: _WireHarness, reason: str) -> None:
    gate, _, _, _ = wire
    gate._ensure_safety_ledger()._record["protection"] = reason
    assert not gate._control_scope_valid()


async def test_protocol_controls_require_healthy_storage_and_current_transport(wire: _WireHarness) -> None:
    gate, _, _, _ = wire
    ledger = gate._ensure_safety_ledger()
    assert gate._control_scope_valid()
    ledger._storage_failed = True
    assert not gate._control_scope_valid()
    ledger._storage_failed = False
    gate._transport_state = _TransportBoundaryState.FAILED
    assert not gate._control_scope_valid()
    gate._transport_state = _TransportBoundaryState.READY
    scope = cast(dict[str, object], ledger._record["scope"])
    scope["key_id"] = None
    assert not gate._control_scope_valid()


async def test_account_safety_status_reports_protection_without_session_material(wire: _WireHarness) -> None:
    gate, _, _, _ = wire
    assert gate.account_safety_status() is None
    ledger = gate._ensure_safety_ledger()
    ledger._record["protection"] = "unresolved_outbound_outcome"
    status = gate.account_safety_status()
    assert status is not None and set(status) == {
        "generation",
        "reason",
        "known_retry_until_utc",
        "unresolved_request_count",
        "blocking_request_count",
        "historical_unknown_request_count",
        "unresolved_requests",
        "unresolved_requests_truncated",
        "automatic_resume",
    }
    assert status["unresolved_request_count"] == 0 and status["unresolved_requests"] == []
    assert status["blocking_request_count"] == 0 and status["historical_unknown_request_count"] == 0
    assert status["reason"] == "unresolved_outbound_outcome"
    gate._wire_fault = "storage_failure"
    status = gate.account_safety_status()
    assert status is not None and status["reason"] == "storage_failure"
    gate._wire_fault = None
    ledger._record["protection"] = None
    gate._transport_state = _TransportBoundaryState.FAILED
    status = gate.account_safety_status()
    assert status is not None and status["reason"] == "transport_terminated"
    gate._transport_state = _TransportBoundaryState.READY
    gate._logout_mode = True
    status = gate.account_safety_status()
    assert status is not None and status["reason"] == "operator_logout"


async def test_cancelled_receipt_drain_retains_storage_ownership_until_completion(wire: _WireHarness) -> None:
    gate, _, _, _ = wire
    entered = asyncio.Event()
    release = asyncio.Event()

    async def persist() -> None:
        entered.set()
        await release.wait()
        await gate._ensure_safety_ledger().record_floor(time.time() + 7)

    receipt = asyncio.create_task(persist())
    gate._cooldown_save_tasks[1] = receipt
    drain = asyncio.create_task(gate._drain_cooldown_saves())
    await entered.wait()
    drain.cancel()
    await asyncio.sleep(0)
    assert not drain.done() and not receipt.cancelled()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await drain
    assert receipt.done() and not gate._cooldown_save_tasks
    assert gate._ensure_safety_ledger().floor_deadline > time.monotonic()


@pytest.mark.parametrize("failure", ["expired", "closed"])
async def test_unsent_failed_ping_allows_fresh_keepalive_without_reconnect(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    gate, sender, connection, sink = wire
    reconnects: list[Exception | None] = []
    monkeypatch.setattr(sender, "_start_reconnect", lambda error: reconnects.append(error))
    before = gate._safety_store.load_record()
    sender._keepalive_ping(7)
    state = await sender._send_queue.next_state()
    owned = sender.require_owned(state)
    owner = gate._require_wire_owner(owned.owner)
    if failure == "expired":
        owner.scope = replace(owner.scope, deadline=time.monotonic() - 1)
        expected_error = RpcAdmissionExpiredError
    else:
        await gate._admission_scheduler.close()
        expected_error = RpcAdmissionClosedError
    with pytest.raises(expected_error):
        await sender._prepare_state(state)
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)
    assert owned.claims == 0 and sender._ping is None and sink.frames == []
    assert owner.scope.attempt_budget is not None and owner.scope.attempt_budget.attempts == 0
    assert gate._safety_store.load_record() == before
    sender._keepalive_ping(8)
    fresh = await asyncio.wait_for(sender._send_queue.next_state(), 0.2)
    assert isinstance(fresh.request, functions.PingRequest) and fresh.request.ping_id == 8
    assert sender._ping == 8 and reconnects == []
    if failure == "expired":
        await sender._prepare_state(fresh)
        packet = connection._send_queue.get_nowait()
        assert sender.write_packet(packet, connection._send)
        assert len(sink.frames) == 1


@pytest.mark.parametrize("claimed,newer_marker", [(True, False), (False, True)])
async def test_failed_ping_cleanup_preserves_claimed_or_newer_ping(
    wire: _WireHarness, claimed: bool, newer_marker: bool
) -> None:
    gate, sender, connection, sink = wire
    sender._keepalive_ping(7)
    state = await sender._send_queue.next_state()
    owned = sender.require_owned(state)
    if claimed:
        await sender._prepare_state(state)
        packet = connection._send_queue.get_nowait()
        assert sender.write_packet(packet, connection._send)
        assert owned.claims == 1 and len(sink.frames) == 1
    if newer_marker:
        sender._ping = 8
    state.future.set_exception(
        RpcAdmissionExpiredError(gate._require_wire_owner(owned.owner).scope, "terminal ping failure")
    )
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)
    assert sender._ping == (8 if newer_marker else 7)


@pytest.mark.parametrize("terminal", [False, True])
async def test_reconnect_retires_only_terminal_claimed_ping(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, terminal: bool
) -> None:
    from telethon.network.mtprotosender import MTProtoSender

    gate, sender, connection, _sink = wire
    reconnects: list[Exception | None] = []
    monkeypatch.setattr(sender, "_start_reconnect", lambda error: reconnects.append(error))
    sender._keepalive_ping(7)
    state = await sender._send_queue.next_state()
    owned = sender.require_owned(state)
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    if terminal:
        state.future.set_exception(
            RpcAdmissionExpiredError(gate._require_wire_owner(owned.owner).scope, "terminal ping failure")
        )
        await asyncio.sleep(0)
        await asyncio.gather(*sender._observing)
    assert sender._ping == 7
    if terminal:
        sender._keepalive_ping(8)
        assert reconnects == [None]
        reconnects.clear()

    async def connected(_sender: MTProtoSender) -> None:
        pass

    monkeypatch.setattr(MTProtoSender, "_connect", connected)
    await sender._connect()
    sender._keepalive_ping(8)
    if terminal:
        fresh = await asyncio.wait_for(sender._send_queue.next_state(), 0.2)
        assert isinstance(fresh.request, functions.PingRequest) and fresh.request.ping_id == 8
        assert state.msg_id is not None
        await sender._handle_pong(SimpleNamespace(obj=types.Pong(msg_id=state.msg_id, ping_id=7)))
        assert sender._ping == 8 and reconnects == []
    else:
        assert sender._ping == 7 and reconnects == [None]


async def test_failed_reconnect_keeps_claimed_ping_marker(wire: _WireHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.network.mtprotosender import MTProtoSender

    _gate, sender, connection, _sink = wire
    sender._keepalive_ping(7)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    state.future.set_exception(ConnectionError("ping failed"))
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)

    async def failed(_sender: MTProtoSender) -> None:
        raise ConnectionError("reconnect failed")

    monkeypatch.setattr(MTProtoSender, "_connect", failed)
    with pytest.raises(ConnectionError):
        await sender._connect()
    assert sender._ping == 7


async def test_reconnect_preserves_newer_ping_marker(wire: _WireHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.network.mtprotosender import MTProtoSender

    _gate, sender, _connection, _sink = wire
    sender._ping = 7

    async def connected(_sender: MTProtoSender) -> None:
        sender._ping = 8

    monkeypatch.setattr(MTProtoSender, "_connect", connected)
    await sender._connect()
    assert sender._ping == 8


async def test_ack_burst_waits_for_first_receipt_before_successor(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    entered = asyncio.Event()
    release = asyncio.Event()
    observe = gate.observe_result

    async def hold_receipt(owner: object, error: BaseException | None, result: object = None) -> BaseException | None:
        entered.set()
        await release.wait()
        return await observe(owner, error, result)

    monkeypatch.setattr(gate, "observe_result", hold_receipt)
    first = _enqueue_ack_snapshot(sender, [1])
    assert await sender._send_queue.next_state() is first
    await sender._prepare_state(first)
    frozen = first.data
    token = sender._control_origin.set((asyncio.current_task(), "ack"))
    try:
        for message_id in range(2, 100):
            sender._send_queue.append(cast(_RequestState, RequestState(types.MsgsAck([message_id]))))
    finally:
        sender._control_origin.reset(token)
    assert sender._fresh_ack is first and len(sender._owned_states) == 1
    assert first.data == frozen and sender._pending_ack == set(range(2, 100))
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    await asyncio.wait_for(entered.wait(), 1)
    assert sender._fresh_ack is first and len(sender._owned_states) == 1
    release.set()
    await asyncio.gather(*sender._observing)
    second = await asyncio.wait_for(sender._send_queue.next_state(), 1)
    assert set(cast(types.MsgsAck, second.request).msg_ids) == set(range(2, 100))
    await sender._prepare_state(second)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    await asyncio.gather(*sender._observing)
    assert len(sink.frames) == 2


async def test_unsent_terminal_ack_retains_ids_for_next_natural_snapshot(wire: _WireHarness) -> None:  # noqa: PLR0915
    gate, sender, connection, sink = wire
    state = _enqueue_ack_snapshot(sender, [99, 100])
    assert await sender._send_queue.next_state() is state
    owned = sender.require_owned(state)
    owner = gate._require_wire_owner(owned.owner)
    old_budget = owner.scope.attempt_budget
    expired_deadline = time.monotonic() - 1
    owner.scope = replace(owner.scope, deadline=expired_deadline)
    sender._pending_ack.update({100, 101})
    waiting = asyncio.create_task(sender._send_loop())
    await asyncio.sleep(0)
    with pytest.raises(RpcAdmissionExpiredError):
        await sender._prepare_state(state)
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)
    assert owned.claims == 0 and sink.frames == []
    assert sender._pending_ack == {99, 100, 101}
    assert not sender._last_acks and state not in sender._owned_states
    assert owner.scope.deadline == expired_deadline
    assert owner.scope.attempt_budget is old_budget and old_budget is not None and old_budget.attempts == 0
    assert not sender._preparing and not sender._observing
    assert connection._send_queue.empty()
    await asyncio.sleep(0)
    assert sender._fresh_ack is None and sender._pending_ack == {99, 100, 101}
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)

    # Only an already-existing natural sender turn may give the retained IDs a
    # fresh bounded snapshot; cleanup above creates no replacement owner/task.
    send_loop = asyncio.create_task(sender._send_loop())
    try:
        packet = await asyncio.wait_for(connection._send_queue.get(), 1)
        fresh_state = packet.state.state
        fresh_owned = sender.require_owned(fresh_state)
        fresh_owner = gate._require_wire_owner(fresh_owned.owner)
        assert fresh_state is not state and isinstance(fresh_state.request, types.MsgsAck)
        assert set(fresh_state.request.msg_ids) == {99, 100, 101}
        assert fresh_owned.owner is not owned.owner
        assert fresh_owner.scope.deadline is not None and fresh_owner.scope.deadline > time.monotonic()
        assert fresh_owner.scope.attempt_budget is not old_budget
        assert fresh_owner.scope.attempt_budget is not None
        assert fresh_owner.scope.attempt_budget.limit == old_budget.limit
        assert gate._limiter.max_rate == 30 and gate._limiter.time_period == 60
        assert not sender._pending_ack and sink.frames == []
        assert sender.write_packet(packet, connection._send)
        assert fresh_owned.claims == 1
        assert fresh_owner.scope.attempt_budget.attempts == 1 and len(sink.frames) == 1
    finally:
        send_loop.cancel()
        await asyncio.gather(send_loop, return_exceptions=True)


async def test_stale_ready_after_ack_rejection_does_not_retry(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, _connection, _sink = wire
    state = _enqueue_ack_snapshot(sender, [99])
    assert await sender._send_queue.next_state() is state
    owned = sender.require_owned(state)
    owner = gate._require_wire_owner(owned.owner)
    owner.scope = replace(owner.scope, deadline=time.monotonic() - 1)
    ready = sender._send_queue._ready
    original_wait = ready.wait
    awakened = asyncio.Event()
    release = asyncio.Event()

    async def held_wait() -> bool:
        result = await original_wait()
        awakened.set()
        await release.wait()
        return result

    monkeypatch.setattr(ready, "wait", held_wait)
    waiting = asyncio.create_task(sender._send_loop())
    try:
        await asyncio.sleep(0)
        ready.set()
        await asyncio.wait_for(awakened.wait(), 1)
        with pytest.raises(RpcAdmissionExpiredError):
            await sender._prepare_state(state)
        await asyncio.sleep(0)
        await asyncio.gather(*sender._observing)
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert sender._fresh_ack is None and sender._pending_ack == {99}
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_ack_admission_burst_does_not_block_probe_or_data(  # noqa: PLR0914, PLR0915
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    admitted = asyncio.Event()
    release = asyncio.Event()
    prepare = gate.prepare_write

    async def hold_ack(owner: object) -> object:
        permit = await prepare(owner)
        if sender._fresh_ack is not None and sender.require_owned(sender._fresh_ack).owner is owner:
            admitted.set()
            await release.wait()
        return permit

    monkeypatch.setattr(gate, "prepare_write", hold_ack)
    sender._pending_ack.add(1)
    loop = asyncio.create_task(sender._send_loop())
    try:
        await asyncio.wait_for(admitted.wait(), 5)
        first = sender._fresh_ack
        assert first is not None
        first_owner = gate._require_wire_owner(sender.require_owned(first).owner)
        deadline, budget = first_owner.scope.deadline, first_owner.scope.attempt_budget
        token = sender._control_origin.set((asyncio.current_task(), "ack"))
        try:
            for message_id in range(2, 100):
                sender._send_queue.append(cast(_RequestState, RequestState(types.MsgsAck([message_id]))))
        finally:
            sender._control_origin.reset(token)
        assert sender._fresh_ack is first and len(sender._preparing) == 1
        assert first_owner.scope.deadline == deadline and first_owner.scope.attempt_budget is budget
        assert gate._admission_scheduler._source_outstanding_depth(TelegramRpcSource.TELETHON_RECONNECT_PROBE) <= 1
        results = []
        for request, source, service_class in (
            (
                functions.users.GetUsersRequest([types.InputUserSelf()]),
                TelegramRpcSource.TELETHON_RECONNECT_PROBE,
                RpcServiceClass.LIVE_SYNC,
            ),
            (GetStateRequest(), TelegramRpcSource.MCP_INTERACTIVE, RpcServiceClass.INTERACTIVE),
        ):
            scope = TelegramRpcScope(
                source,
                service_class,
                time.monotonic() + 20,
                asyncio.current_task(),
                attempt_budget=RpcAttemptBudget(2),
            )
            results.append(sender.send_owned(request, scope))
        for result, response in zip(results, ([types.User(id=42)], "ok"), strict=True):
            packet = await asyncio.wait_for(connection._send_queue.get(), 12)
            assert sender.write_packet(packet, connection._send)
            packet.state.state.future.set_result(response)
            assert await result == response
        assert len(sink.frames) == 2 and sender._fresh_ack is first
        release.set()
        while True:
            packet = await asyncio.wait_for(connection._send_queue.get(), 12)
            if sender.write_packet(packet, connection._send):
                break
        await asyncio.gather(*sender._observing)
        packet = await asyncio.wait_for(connection._send_queue.get(), 12)
        assert sender.write_packet(packet, connection._send)
        await asyncio.gather(*sender._observing)
        assert set(cast(types.MsgsAck, first.request).msg_ids) | set(
            cast(types.MsgsAck, packet.state.state.request).msg_ids
        ) == set(range(1, 100))
    finally:
        release.set()
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


async def test_unsent_terminal_ack_capacity_rejection_retains_without_new_owner_or_task(
    wire: _WireHarness,
) -> None:
    gate, sender, connection, sink = wire
    source_limit = demand_contract(DemandKind.TELETHON_RECONNECT_PROBE).source_outstanding_limit
    states: list[_RequestState] = []
    for message_id in range(source_limit):
        token = sender._control_origin.set((asyncio.current_task(), "ping"))
        try:
            state = cast(_RequestState, RequestState(functions.PingRequest(message_id)))
            sender._send_queue.append(state)
        finally:
            sender._control_origin.reset(token)
        assert await sender._send_queue.next_state() is state
        states.append(state)
        sender._offer_state(state)
    for _ in range(source_limit):
        await asyncio.sleep(0)
        if (
            gate._admission_scheduler._source_outstanding_depth(TelegramRpcSource.TELETHON_RECONNECT_PROBE)
            == source_limit
        ):
            break
    assert (
        gate._admission_scheduler._source_outstanding_depth(TelegramRpcSource.TELETHON_RECONNECT_PROBE) == source_limit
    )
    preparing_before = len(sender._preparing)

    rejected = _enqueue_ack_snapshot(sender, [99, 100])
    assert await sender._send_queue.next_state() is rejected
    rejected_owned = sender.require_owned(rejected)
    rejected_owner = gate._require_wire_owner(rejected_owned.owner)
    rejected_budget = rejected_owner.scope.attempt_budget
    sender._pending_ack.update({100, 101})
    sender._offer_state(rejected)
    for _ in range(10):
        await asyncio.sleep(0)
        if rejected.future.done():
            break
    assert rejected.future.done()
    assert isinstance(rejected.future.exception(), RpcAdmissionSaturatedError)
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)

    assert rejected_owned.claims == 0 and sink.frames == []
    assert rejected_budget is not None and rejected_budget.attempts == 0
    assert sender._pending_ack == {99, 100, 101}
    assert rejected not in sender._owned_states and not sender._last_acks
    assert len(sender._preparing) == preparing_before - 1
    assert (
        gate._admission_scheduler._source_outstanding_depth(TelegramRpcSource.TELETHON_RECONNECT_PROBE) == source_limit
    )
    assert connection._send_queue.qsize() <= 1

    # Release the real outstanding capacity tickets without creating writes.
    for state in states:
        if not state.future.done():
            state.future.cancel()
    await gate._admission_scheduler.close()
    await asyncio.gather(*tuple(sender._preparing), return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing, return_exceptions=True)


async def test_claimed_ack_replay_expiry_does_not_restore_fresh_ids(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    state = _enqueue_ack_snapshot(sender, [99])
    assert await sender._send_queue.next_state() is state
    owned = sender.require_owned(state)
    owner = gate._require_wire_owner(owned.owner)
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert owned.claims == 1 and len(sender._last_acks) == 1

    expired_deadline = time.monotonic() - 1
    owner.scope = replace(owner.scope, deadline=expired_deadline)
    with pytest.raises(RpcAdmissionExpiredError):
        await sender._prepare_state(state)
    await asyncio.gather(*sender._observing)
    assert owned.claims == 1 and owner.scope.deadline == expired_deadline
    assert state in sender._last_acks and state in sender._owned_states
    assert not sender._pending_ack and len(sink.frames) == 1


async def test_claimed_ack_unknown_write_failure_does_not_restore_fresh_ids(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    state = _enqueue_ack_snapshot(sender, [99])
    assert await sender._send_queue.next_state() is state
    owned = sender.require_owned(state)
    owner = gate._require_wire_owner(owned.owner)
    await sender._prepare_state(state)

    def fail_write(_data: bytes) -> None:
        raise OSError("indeterminate test write")

    with pytest.raises(TransportWriteError, match="Telegram connection writer failed") as failure:
        sender.write_packet(connection._send_queue.get_nowait(), fail_write)
    assert isinstance(failure.value.__cause__, OSError)
    assert str(failure.value.__cause__) == "indeterminate test write"
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)
    assert owned.claims == 1 and owner.scope.attempt_budget is not None
    assert owner.scope.attempt_budget.attempts == 1
    assert not sender._pending_ack and not sender._last_acks and state not in sender._owned_states
    assert sink.frames == [] and connection._send_queue.empty()


@pytest.mark.parametrize("terminal", ["cancelled", "closed"])
async def test_unsent_ack_cancel_or_closed_admission_does_not_promote_ids(wire: _WireHarness, terminal: str) -> None:
    gate, sender, connection, sink = wire
    state = _enqueue_ack_snapshot(sender, [99])
    assert await sender._send_queue.next_state() is state
    owned = sender.require_owned(state)
    if terminal == "cancelled":
        state.future.cancel()
    else:
        await gate._admission_scheduler.close()
        with pytest.raises(RpcAdmissionClosedError):
            await sender._prepare_state(state)
    await asyncio.sleep(0)
    await asyncio.gather(*sender._observing)
    assert owned.claims == 0 and not sender._pending_ack
    assert not sender._last_acks and state not in sender._owned_states
    assert sink.frames == [] and connection._send_queue.empty()


@pytest.mark.parametrize("outcome", ["success", "rpc_error", "write_failure", "response_lost"])
async def test_rpc_observations_follow_writer_and_provider_boundaries(  # noqa: PLR0914, PLR0915 - four real transport outcomes share the owner fixture
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    gate, sender, connection, sink = wire
    recorder = _Recorder()
    observer = RpcAdmissionObservationAggregator(
        recorder, method_names=TelegramRpcGate.rpc_observation_methods(), policy=RuntimeObservationConfig()
    )
    gate.set_rpc_request_observer(observer.observe_rpc_event)
    budget = RpcAttemptBudget(2)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    owner = gate._require_wire_owner(packet.state.owner)
    if outcome == "write_failure":

        def fail_write(_data: bytes) -> None:
            raise OSError("private error text must not enter telemetry")

        monkeypatch.setattr(sink, "write", fail_write)
        with pytest.raises(OSError):
            sender.write_packet(packet, connection._send)
        with pytest.raises(OSError):
            await result
    else:
        assert sender.write_packet(packet, connection._send)
        gate.observe_write_return(owner)  # A duplicate callback is not a second local write.
        if outcome == "success":
            state.future.set_result("private result body")
            assert await result == "private result body"
            await gate.observe_result(owner, None, "private result body")
        elif outcome == "rpc_error":
            state.future.set_exception(ServerError(None, "private server error"))
            with pytest.raises(ServerError):
                await result
        else:
            state.future.cancel()
            with pytest.raises(asyncio.CancelledError):
                await result
    observer.flush()
    summaries = [cast(dict[str, object], row["payload"]) for row in recorder.rows if row["outcome"] == "method_summary"]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["write_claim"] == budget.attempts == 1
    assert summary["write_return"] == (0 if outcome == "write_failure" else 1)
    assert summary["known_response"] == (1 if outcome in {"success", "rpc_error"} else 0)
    assert summary["unknown_outcome"] == (1 if outcome in {"write_failure", "response_lost"} else 0)
    samples = [cast(dict[str, object], row["payload"]) for row in recorder.rows if row["outcome"] == "causal_sample"]
    terminal = [p for p in samples if p["phase"] in {"known_response", "unknown_outcome"}]
    assert len(terminal) == 1
    assert "attempt_ordinal" not in terminal[0] and "admission_sequence" not in terminal[0]
    assert "private" not in repr(recorder.rows)


async def test_rpc_replay_claims_keep_same_owner_and_distinct_physical_ordinals(
    wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = wire
    now = [time.monotonic()]
    monkeypatch.setattr(telegram_rpc, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    gate._admission_scheduler._clock = lambda: now[0]
    recorder = _Recorder()
    observer = RpcAdmissionObservationAggregator(
        recorder,
        method_names=TelegramRpcGate.rpc_observation_methods(),
        policy=RuntimeObservationConfig(),
        clock=lambda: now[0],
    )
    gate.set_rpc_request_observer(observer.observe_rpc_event)
    budget = RpcAttemptBudget(2)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        now[0] + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    for _ in range(2):
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        now[0] += 2
    state.future.set_result("complete")
    assert await result == "complete"
    observer.flush()
    samples = [cast(dict[str, object], row["payload"]) for row in recorder.rows if row["outcome"] == "causal_sample"]
    claims = [p for p in samples if p["phase"] == "write_claim"]
    assert len(sink.frames) == budget.attempts == 2
    assert [p["attempt_ordinal"] for p in claims] == [1, 2]
    assert [p["replay_ordinal"] for p in claims] == [1, 2]
    assert claims[0]["attempt_ref"] == claims[1]["attempt_ref"]
    assert claims[0]["admission_sequence"] != claims[1]["admission_sequence"]
    assert claims[1]["reason"] == "replay"
    assert len([p for p in samples if p["phase"] == "known_response"]) == 1


async def test_rpc_control_synthetic_success_is_not_a_provider_response(wire: _WireHarness) -> None:
    gate, sender, connection, _sink = wire
    recorder = _Recorder()
    observer = RpcAdmissionObservationAggregator(
        recorder, method_names=TelegramRpcGate.rpc_observation_methods(), policy=RuntimeObservationConfig()
    )
    gate.set_rpc_request_observer(observer.observe_rpc_event)
    state = _enqueue_ack_snapshot(sender, [99])
    assert await sender._send_queue.next_state() is state
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    await asyncio.gather(*sender._observing)
    observer.flush()
    summary = next(
        cast(dict[str, object], row["payload"]) for row in recorder.rows if row["outcome"] == "method_summary"
    )
    assert summary["write_claim"] == summary["write_return"] == 1
    assert summary["known_response"] == summary["unknown_outcome"] == 0


async def test_throwing_rpc_observer_cannot_change_write_receipt_or_returned_result(
    wire: _WireHarness, caplog: pytest.LogCaptureFixture
) -> None:
    gate, sender, connection, sink = wire

    def broken(**_values: object) -> None:
        raise RuntimeError("private observer error")

    gate.set_rpc_request_observer(broken)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=RpcAttemptBudget(1),
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    state.future.set_result("unchanged")
    assert await result == "unchanged"
    record = gate._safety_store.load_record()
    assert record is not None and json.loads(record)["intents"] == {}
    assert len(sink.frames) == 1 and gate._wire_fault is None
    assert "private observer error" not in caplog.text


async def test_due_flush_keeps_paired_admission_and_method_claim_in_one_window(wire: _WireHarness) -> None:
    gate, sender, connection, _sink = wire
    now = [0.0]
    recorder = _Recorder()
    observer = RpcAdmissionObservationAggregator(
        recorder,
        method_names=TelegramRpcGate.rpc_observation_methods(),
        policy=RuntimeObservationConfig(),
        clock=lambda: now[0],
    )
    gate.set_rpc_request_observer(observer.observe_rpc_event)
    gate.set_rpc_admission_observer(observer.observe)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=RpcAttemptBudget(1),
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    now[0] = 300.0
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    admission = [
        cast(dict[str, object], row["payload"]) for row in recorder.rows if row["kind"] == "telegram.rpc_admission"
    ]
    methods = [cast(dict[str, object], row["payload"]) for row in recorder.rows if row["outcome"] == "method_summary"]
    assert (
        sum(cast(int, p["dispatched_count"]) for p in admission)
        == sum(cast(int, p["write_claim"]) for p in methods)
        == 1
    )
    assert len([row for row in recorder.rows if row["outcome"] == "coverage"]) == 1
    state.future.set_result("complete")
    assert await result == "complete"


async def test_photo_methods_reject_unbound_physical_sender(wire: _WireHarness) -> None:
    gate, sender, connection, sink = wire
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=RpcAttemptBudget(2),
        attempt_evidence=RpcAttemptEvidence(),
    )
    location = types.InputPhotoFileLocation(id=1, access_hash=1, file_reference=b"ref", thumb_size="m")
    requests = (
        functions.upload.GetFileRequest(location, 0, 4096),
        functions.auth.ExportAuthorizationRequest(2),
        functions.auth.ImportAuthorizationRequest(id=12, bytes=b"private"),
    )
    for request in requests:
        with pytest.raises(RuntimeError, match="gate-owned capability"):
            sender.send_owned(request, scope)
    assert not sink.frames
    assert connection._send_queue.empty()
    assert scope.attempt_budget is not None and scope.attempt_budget.attempts == 0
    assert gate._ensure_safety_ledger()._record["intents"] == {}


@pytest.fixture
async def image_wire(wire: _WireHarness, tmp_path: Path) -> AsyncIterator[_WireHarness]:
    from mcp_telegram.state import telegram_session_lease

    gate = wire[0]
    with telegram_session_lease(tmp_path) as lease:
        gate.bind_session_lease(lease)
        try:
            yield wire
        finally:
            await gate.close_rpc_scheduler()


class _PhotoBudget:
    def __init__(self, debits: list[bool] | None = None) -> None:
        self.debits = debits

    async def reserve(self, *, setup: bool) -> None:
        if self.debits is not None:
            self.debits.append(setup)

    async def current_redirect(self) -> int | None:
        return None

    async def reserve_redirect(self, dc_id: int) -> None:
        del dc_id


class _PhotoFence:
    async def prepare(self) -> _PhotoFence:
        return self

    def is_current(self) -> bool:
        return True


def _photo_lease(gate: TelegramRpcGate, budget: _PhotoBudget, attempts: int) -> telegram_rpc._AuxPhotoLease:
    from mcp_telegram.telegram_image_download import PhotoLocator, PhotoWork

    binding = gate.retained_auth_scope()
    task = asyncio.current_task()
    assert binding is not None and task is not None
    scope = TelegramRpcScope(
        TelegramRpcSource.MESSAGE_MEDIA_ACQUISITION,
        RpcServiceClass.LIVE_SYNC,
        time.monotonic() + 10,
        task,
        demand_kind=DemandKind.MESSAGE_MEDIA_ACQUISITION,
        attempt_budget=RpcAttemptBudget(attempts),
        attempt_evidence=RpcAttemptEvidence(),
    )
    location = types.InputPhotoFileLocation(id=5, access_hash=3, file_reference=b"ref", thumb_size="m")
    lease = telegram_rpc._AuxPhotoLease(
        gate,
        binding,
        task,
        scope,
        budget,
        _PhotoFence(),
        3,
        "lease",
        PhotoWork("w", "a", "s"),
        PhotoLocator(5, "m", 3, 50, 8, 8, location),
    )
    gate._photo_aux_lease = lease
    return lease


def _photo_config(options: list[types.DcOption]) -> types.Config:
    return types.Config(
        date=None,
        expires=None,
        test_mode=False,
        this_dc=2,
        dc_options=options,
        dc_txt_domain_name="test",
        chat_size_max=1,
        megagroup_size_max=1,
        forwarded_count_max=1,
        online_update_period_ms=1,
        offline_blur_timeout_ms=1,
        offline_idle_timeout_ms=1,
        online_cloud_timeout_ms=1,
        notify_cloud_delay_ms=1,
        notify_default_delay_ms=1,
        push_chat_period_ms=1,
        push_chat_limit=1,
        edit_time_limit=1,
        revoke_time_limit=1,
        revoke_pm_time_limit=1,
        rating_e_decay=1,
        stickers_recent_limit=1,
        channels_read_media_period=1,
        call_receive_timeout_ms=1,
        call_ring_timeout_ms=1,
        call_connect_timeout_ms=1,
        call_packet_timeout_ms=1,
        me_url_prefix="test",
        caption_length_max=1,
        message_length_max=1,
        webfile_dc_id=2,
    )


def _dc_option_session(
    gate: TelegramRpcGate, budget: _PhotoBudget
) -> tuple[telegram_rpc._GuardedPhotoSession, telegram_rpc._AuxPhotoLease]:
    lease = _photo_lease(gate, budget, 4)
    session = telegram_rpc._GuardedPhotoSession(
        gate, lease.locator, lease.scope, lease.work, budget, lease.source_fence, lease.owner_task
    )
    session.dialog_id = 11
    gate._photo_session = session
    return session, lease


@pytest.mark.parametrize("prefer_ipv6", [False, True])
async def test_photo_dc_selection_prefers_ip_family_and_skips_wrong_dc_and_cdn(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, prefer_ipv6: bool
) -> None:
    gate, _sender, _connection, sink = image_wire
    ipv4 = types.DcOption(id=3, ip_address="192.0.2.3", port=443)
    ipv6 = types.DcOption(id=3, ip_address="2001:db8::3", port=443, ipv6=True)
    options = [
        types.DcOption(id=4, ip_address="192.0.2.4", port=443),
        types.DcOption(id=3, ip_address="192.0.2.5", port=443, cdn=True),
        ipv4,
        ipv6,
    ]
    monkeypatch.setattr(type(gate), "_config", _photo_config(options))
    monkeypatch.setattr(gate, "_use_ipv6", prefer_ipv6)
    session, lease = _dc_option_session(gate, _PhotoBudget())
    assert await gate._photo_dc_option(session, lease) is (ipv6 if prefer_ipv6 else ipv4)
    assert not sink.frames


async def test_photo_dc_selection_falls_back_to_first_available_family(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = image_wire[0]
    first = types.DcOption(id=3, ip_address="2001:db8::1", port=443, ipv6=True, media_only=True)
    second = types.DcOption(id=3, ip_address="2001:db8::2", port=80, ipv6=True)
    monkeypatch.setattr(type(gate), "_config", _photo_config([first, second]))
    monkeypatch.setattr(gate, "_use_ipv6", False)
    session, lease = _dc_option_session(gate, _PhotoBudget())
    assert await gate._photo_dc_option(session, lease) is first


@pytest.mark.parametrize("invalid_config", [False, True])
async def test_photo_dc_selection_rejects_no_eligible_or_non_config(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, invalid_config: bool
) -> None:
    gate = image_wire[0]
    config: object = _photo_config(
        [
            types.DcOption(id=3, ip_address="192.0.2.3", port=443, cdn=True),
            types.DcOption(id=4, ip_address="192.0.2.4", port=443),
        ]
    )
    if invalid_config:
        config = object()
    monkeypatch.setattr(type(gate), "_config", config)
    session, lease = _dc_option_session(gate, _PhotoBudget())
    with pytest.raises(
        RuntimeError, match="configuration is unavailable" if invalid_config else "media DC is unavailable"
    ):
        await gate._photo_dc_option(session, lease)


async def test_photo_dc_selection_fetches_uncached_config_through_guarded_main_sender(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.telegram_demand import durable_demand_context

    gate, sender, connection, sink = image_wire
    monkeypatch.setattr(type(gate), "_config", None)
    debits: list[bool] = []
    option = types.DcOption(id=3, ip_address="192.0.2.3", port=443)

    async def select() -> types.DcOption:
        with durable_demand_context(DemandKind.MESSAGE_MEDIA_ACQUISITION):
            session, lease = _dc_option_session(gate, _PhotoBudget(debits))
            return await gate._photo_dc_option(session, lease)

    task = asyncio.create_task(select())
    state = await asyncio.wait_for(sender._send_queue.next_state(), 2)
    assert type(state.request) is functions.help.GetConfigRequest
    await sender._prepare_state(state)
    assert debits == [True]
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    state.future.set_result(_photo_config([option]))
    assert await asyncio.wait_for(task, 2) is option
    assert len(sink.frames) == 1


def _connected_photo_sender(
    gate: TelegramRpcGate, lease: telegram_rpc._AuxPhotoLease
) -> tuple[GuardedMTProtoSender, GuardedConnectionTcpFull, _Writer]:
    sender = GuardedMTProtoSender(
        AuthKey(bytes(reversed(range(256)))), authority=telegram_rpc._AuxPhotoAuthority(lease), loggers=gate._log
    )
    lease.sender = sender
    connection = GuardedConnectionTcpFull("127.0.0.1", 443, 3, loggers=gate._log)
    connection.bind_owner(sender)
    connection._connected = True
    sink = _Writer()
    connection._writer = cast(asyncio.StreamWriter, sink)
    connection._codec = FullPacketCodec(connection)
    sender._connection = connection
    sender._user_connected = True
    return sender, connection, sink


async def _prepare_photo_request(
    sender: GuardedMTProtoSender,
    lease: telegram_rpc._AuxPhotoLease,
    request: TLObject,
    *,
    setup: bool,
    auxiliary: bool,
) -> tuple[telegram_rpc._PhotoWireCapability, asyncio.Future[object], _RequestState]:
    cap = telegram_rpc._PhotoWireCapability(
        lease.gate._photo_issuer,
        lease.scope,
        lease.owner_task,
        bytes(request),
        lease.budget,
        lease.source_fence,
        setup,
        lease=lease,
        use_auxiliary=auxiliary,
    )
    cap.dialog_id = 11
    if setup:
        cap.aux_bootstrap = lease.gate._photo_bootstrap_provenance(lease, not auxiliary)
    context = telegram_rpc._PHOTO_CAPABILITY.set(cap)
    try:
        future = sender.send_owned(request, lease.rpc_scope)
    finally:
        telegram_rpc._PHOTO_CAPABILITY.reset(context)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    return cap, future, state


async def test_photo_permit_reserves_before_physical_claim_and_checks_source(image_wire: _WireHarness) -> None:
    gate, sender, connection, sink = image_wire
    binding = gate.retained_auth_scope()
    assert binding is not None
    reserved: list[bool] = []

    class Token:
        current = True

        def is_current(self) -> bool:
            return self.current

    class Fence:
        def __init__(self) -> None:
            self.token = Token()

        async def prepare(self) -> Token:
            return self.token

    fence = Fence()
    task = asyncio.current_task()
    assert task is not None
    request = functions.upload.GetFileRequest(
        types.InputPhotoFileLocation(id=1, access_hash=1, file_reference=b"ref", thumb_size="m"), 0, 4096
    )
    capability = telegram_rpc._PhotoWireCapability(
        gate._photo_issuer, binding, task, bytes(request), _PhotoBudget(reserved), fence, False
    )
    capability.dialog_id = 11
    scope = TelegramRpcScope(
        TelegramRpcSource.MESSAGE_MEDIA_ACQUISITION,
        RpcServiceClass.LIVE_SYNC,
        time.monotonic() + 10,
        task,
        demand_kind=DemandKind.MESSAGE_MEDIA_ACQUISITION,
        attempt_budget=RpcAttemptBudget(2),
        attempt_evidence=RpcAttemptEvidence(),
    )
    context = telegram_rpc._PHOTO_CAPABILITY.set(capability)
    try:
        future = sender.send_owned(request, scope)
    finally:
        telegram_rpc._PHOTO_CAPABILITY.reset(context)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    assert reserved == [False]
    fence.token.current = False
    assert not sender.write_packet(packet, connection._send)
    assert not sink.frames
    assert scope.attempt_budget is not None and scope.attempt_budget.attempts == 0
    future.cancel()


@pytest.mark.parametrize("kind", ["photo", "unsupported", "empty", "service", "invalid_response"])
async def test_exact_photo_resolution_uses_guarded_wire_and_durable_budget(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from mcp_telegram.telegram_demand import durable_demand_context
    from mcp_telegram.telegram_image_download import PhotoObservation, PhotoTarget

    gate, sender, connection, sink = image_wire
    binding = gate.retained_auth_scope()
    assert binding is not None and gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _dialog_id: types.InputPeerUser(100, 9))
    debits: list[bool] = []

    async def acquire() -> PhotoObservation:
        with durable_demand_context(DemandKind.MESSAGE_MEDIA_ACQUISITION):
            return await gate.resolve_photo(
                PhotoTarget(100, 7),
                scope=binding,
                observation_order=1,
                budget=_PhotoBudget(debits),
                source_fence=_PhotoFence(),
            )

    task = asyncio.create_task(acquire())
    state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=2)
    await sender._prepare_state(state)
    packet = connection._send_queue.get_nowait()
    assert debits == [True]
    assert sender.write_packet(packet, connection._send)
    assert len(sink.frames) == 1
    photo = types.Photo(
        id=5, access_hash=3, file_reference=b"ref", date=None, dc_id=2, sizes=[types.PhotoSize("m", 8, 8, 50)]
    )
    message = types.Message(
        id=7,
        peer_id=types.PeerUser(100),
        date=None,
        message="caption",
        media=None if kind != "photo" else types.MessageMediaPhoto(photo=photo),
    )
    supplied: types.TypeMessage = message
    if kind == "empty":
        supplied = types.MessageEmpty(id=7, peer_id=types.PeerUser(100))
    elif kind == "service":
        supplied = types.MessageService(id=7, peer_id=types.PeerUser(100), date=None, action=types.MessageActionEmpty())
    response: object = types.messages.Messages(messages=[supplied], chats=[], users=[], topics=[])
    if kind == "invalid_response":
        response = SimpleNamespace(messages=[message])
    state.future.set_result(response)
    if kind == "invalid_response":
        with pytest.raises(ValueError, match="photo message response is invalid"):
            await asyncio.wait_for(task, timeout=2)
        return
    if kind in {"empty", "service"}:
        with pytest.raises(ValueError, match="photo message is unavailable"):
            await asyncio.wait_for(task, timeout=2)
        return
    result = await asyncio.wait_for(task, timeout=2)
    assert result.message is message
    if kind == "unsupported":
        assert result.locator is None
    else:
        assert result.locator is not None and result.locator.photo_id == 5


async def test_same_dc_photo_iterator_uses_guarded_physical_file_request(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.telegram_demand import durable_demand_context
    from mcp_telegram.telegram_image_download import PhotoTarget, PhotoWork

    gate, sender, connection, sink = image_wire
    binding = gate.retained_auth_scope()
    assert binding is not None and gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _dialog_id: types.InputPeerUser(100, 9))
    debits: list[bool] = []

    async def acquire() -> list[bytes]:
        with durable_demand_context(DemandKind.MESSAGE_MEDIA_ACQUISITION):
            budget = _PhotoBudget(debits)
            observation = await gate.resolve_photo(
                PhotoTarget(100, 7), scope=binding, observation_order=1, budget=budget, source_fence=_PhotoFence()
            )
            assert observation.locator is not None
            session = await gate.open_photo_download(
                observation.locator,
                scope=binding,
                work=PhotoWork("work", "attempt", "source"),
                budget=budget,
                source_fence=_PhotoFence(),
            )
            try:
                return [chunk async for chunk in session.chunks(offset=0)]
            finally:
                await session.close()

    task = asyncio.create_task(acquire())
    state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=2)
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    photo = types.Photo(
        id=5, access_hash=3, file_reference=b"ref", date=None, dc_id=2, sizes=[types.PhotoSize("m", 8, 8, 50)]
    )
    message = types.Message(
        id=7, peer_id=types.PeerUser(100), date=None, message="", media=types.MessageMediaPhoto(photo=photo)
    )
    state.future.set_result(types.messages.Messages(messages=[message], chats=[], users=[], topics=[]))
    state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=2)
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    state.future.set_result(types.upload.File(type=types.storage.FileJpeg(), mtime=0, bytes=b"x" * 50))
    assert await asyncio.wait_for(task, timeout=2) == [b"x" * 50]
    assert debits == [True, False]
    assert len(sink.frames) == 2


async def test_auxiliary_owned_file_claim_uses_auxiliary_identity_and_shared_gate(image_wire: _WireHarness) -> None:
    gate, main_sink = image_wire[0], image_wire[3]
    debits: list[bool] = []
    lease = _photo_lease(gate, _PhotoBudget(debits), 2)
    sender, connection, sink = _connected_photo_sender(gate, lease)
    request = functions.upload.GetFileRequest(cast(types.InputPhotoFileLocation, lease.locator.location), 0, 524288)
    cap, future, state = await _prepare_photo_request(sender, lease, request, setup=False, auxiliary=True)
    raw = gate._safety_store.load_record()
    assert raw is not None
    intent = next(iter(cast(dict[str, dict[str, object]], json.loads(raw)["intents"]).values()))
    assert intent["scope"] == {"dc_id": 3, "key_id": sender.auth_key.key_id, "account_id": 42}
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    state.future.set_result(types.upload.File(type=types.storage.FileJpeg(), mtime=0, bytes=b"x" * 50))
    await future
    assert debits == [False] and len(sink.frames) == 1 and not main_sink.frames
    await gate._close_photo_aux_lease()


async def _drive_foreign_photo_exchange(
    image_wire: _WireHarness,
    aux_sink: _Writer,
    connected: asyncio.Event,
    debits: list[bool],
    acquire: Callable[[], Coroutine[object, object, list[bytes]]],
) -> None:
    gate, main, main_conn, main_sink = image_wire
    task = asyncio.create_task(acquire())
    state = await asyncio.wait_for(main._send_queue.next_state(), 2)
    await main._prepare_state(state)
    assert main.write_packet(main_conn._send_queue.get_nowait(), main_conn._send)
    photo = types.Photo(
        id=5, access_hash=3, file_reference=b"ref", date=None, dc_id=3, sizes=[types.PhotoSize("m", 8, 8, 50)]
    )
    message = types.Message(
        id=7, peer_id=types.PeerUser(100), date=None, message="", media=types.MessageMediaPhoto(photo=photo)
    )
    state.future.set_result(types.messages.Messages(messages=[message], chats=[], users=[], topics=[]))
    await asyncio.wait_for(connected.wait(), 2)
    state = await asyncio.wait_for(main._send_queue.next_state(), 2)
    await main._prepare_state(state)
    assert main.write_packet(main_conn._send_queue.get_nowait(), main_conn._send)
    state.future.set_result(types.auth.ExportedAuthorization(id=12, bytes=b"secret"))
    lease = gate._photo_aux_lease
    assert lease is not None and lease.sender is not None
    aux = lease.sender
    assert aux._retries == 0 and aux._auto_reconnect is False
    aux_conn = cast(GuardedConnectionTcpFull, aux._connection)
    state = await asyncio.wait_for(aux._send_queue.next_state(), 2)
    await aux._prepare_state(state)
    assert aux.write_packet(aux_conn._send_queue.get_nowait(), aux_conn._send)
    state.future.set_result(types.auth.Authorization(user=types.User(id=42)))
    state = await asyncio.wait_for(aux._send_queue.next_state(), 2)
    await aux._prepare_state(state)
    assert aux.write_packet(aux_conn._send_queue.get_nowait(), aux_conn._send)
    state.future.set_result(types.upload.File(type=types.storage.FileJpeg(), mtime=0, bytes=b"x" * 50))
    assert await asyncio.wait_for(task, 2) == [b"x" * 50]
    assert debits == [True, True, True, False]
    assert len(main_sink.frames) == 2 and len(aux_sink.frames) == 2
    assert gate._photo_aux_lease is None and main.physical_connected()


async def test_foreign_dc_photo_bootstrap_and_download_use_guarded_senders(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.telegram_demand import durable_demand_context
    from mcp_telegram.telegram_image_download import PhotoTarget, PhotoWork

    gate, main, main_conn, main_sink = image_wire
    scope = gate.retained_auth_scope()
    assert scope is not None and gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _dialog_id: types.InputPeerUser(100, 9))
    aux_sink = _Writer()
    connected = asyncio.Event()
    debits: list[bool] = []

    async def fake_dc(_session: object, _lease: object) -> object:
        return SimpleNamespace(ip_address="127.0.0.1", port=443, id=3)

    async def fake_connect(sender: GuardedMTProtoSender, connection: GuardedConnectionTcpFull) -> bool:
        connection.bind_owner(sender)
        connection._connected = True
        connection._writer = cast(asyncio.StreamWriter, aux_sink)
        connection._codec = FullPacketCodec(connection)
        sender._connection = connection
        sender._user_connected = True
        sender.auth_key.key = bytes(reversed(range(256)))
        connected.set()
        return True

    monkeypatch.setattr(gate, "_photo_dc_option", fake_dc)
    monkeypatch.setattr(GuardedMTProtoSender, "connect", fake_connect)

    async def acquire() -> list[bytes]:
        with durable_demand_context(DemandKind.MESSAGE_MEDIA_ACQUISITION):
            budget = _PhotoBudget(debits)
            observation = await gate.resolve_photo(
                PhotoTarget(100, 7), scope=scope, observation_order=1, budget=budget, source_fence=_PhotoFence()
            )
            assert observation.locator is not None
            session = await gate.open_photo_download(
                observation.locator,
                scope=scope,
                work=PhotoWork("work", "attempt", "source"),
                budget=budget,
                source_fence=_PhotoFence(),
            )
            try:
                return [chunk async for chunk in session.chunks(offset=0)]
            finally:
                await session.close()

    await _drive_foreign_photo_exchange(image_wire, aux_sink, connected, debits, acquire)


async def test_image_scope_claim_rejects_identity_transition_aba(image_wire: _WireHarness) -> None:
    gate = image_wire[0]
    token = gate.capture_image_scope()
    assert token is not None and gate.claim_image_scope(token)
    with gate._image_identity_change():
        assert not gate.claim_image_scope(token)
        assert gate.capture_image_scope() is None
    replacement = gate.capture_image_scope()
    assert replacement is not None and gate.claim_image_scope(replacement)
    assert not gate.claim_image_scope(token)


@pytest.mark.parametrize("late_flood", [False, True])
async def test_unknown_photo_export_is_retired_without_replay_or_late_credentials(
    image_wire: _WireHarness, late_flood: bool
) -> None:
    gate, main, connection, sink = image_wire
    lease = _photo_lease(gate, _PhotoBudget(), 2)
    aux = GuardedMTProtoSender(
        AuthKey(bytes(reversed(range(256)))), authority=telegram_rpc._AuxPhotoAuthority(lease), loggers=gate._log
    )
    lease.sender = aux
    request = functions.auth.ExportAuthorizationRequest(3)
    cap, future, state = await _prepare_photo_request(main, lease, request, setup=True, auxiliary=False)
    assert main.write_packet(connection._send_queue.get_nowait(), connection._send)
    owner = cap.wire_owner
    assert owner is not None and owner.claimed == 1
    await gate._retire_uncertain_photo_bootstrap(cap, lease)
    intent = cast(dict[str, dict[str, object]], gate._ensure_safety_ledger()._record["intents"])[owner.attempt_id]
    assert intent["phase"] == "unknown"
    assert cast(dict[str, object], intent["aux_bootstrap"])["contained"] is True
    assert gate._wire_fault is None and main.physical_connected()
    with pytest.raises(asyncio.CancelledError):
        await main._prepare_state(state)
    if late_flood:
        state.future.set_exception(FloodWaitError(request, capture=7))
        with pytest.raises(FloodWaitError):
            await future
        assert gate._ensure_safety_ledger().floor_deadline > time.monotonic()
    else:
        state.future.set_result(types.auth.ExportedAuthorization(id=12, bytes=b"private"))
        with pytest.raises(RuntimeError, match="discarded"):
            await future
    assert len(sink.frames) == 1
    aux.auth_key.key = None
    gate._photo_aux_lease = None


async def test_actual_aux_sender_connect_authenticates_through_guarded_plain_frames(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    import struct

    from telethon.network import authenticator

    gate, main, _main_conn, main_sink = image_wire
    debits: list[bool] = []
    lease = _photo_lease(gate, _PhotoBudget(debits), 16)
    scope = lease.rpc_scope
    sender = GuardedMTProtoSender(
        None,
        authority=telegram_rpc._AuxPhotoAuthority(lease),
        loggers=gate._log,
        retries=0,
        delay=0,
        auto_reconnect=False,
    )
    lease.sender = sender
    connection = GuardedConnectionTcpFull("127.0.0.1", 443, 3, loggers=gate._log)
    sink = _Writer()

    async def socket_connect(*_args: object, **_kwargs: object) -> None:
        connection._owned_epoch += 1
        connection._connected = True
        connection._writer = cast(asyncio.StreamWriter, sink)
        connection._codec = FullPacketCodec(connection)
        connection._send_task = asyncio.create_task(connection._send_loop())

    async def scripted_auth(plain: object) -> tuple[AuthKey, int]:
        result = await cast(GuardedMTProtoPlainSender, plain).send(functions.ReqPqMultiRequest(1))
        assert isinstance(result, types.ResPQ)
        return AuthKey(bytes(reversed(range(256)))), 0

    monkeypatch.setattr(connection, "connect", socket_connect)
    monkeypatch.setattr(authenticator, "do_authentication", scripted_auth)
    connecting = asyncio.create_task(sender.connect(connection))
    frame = await asyncio.wait_for(sink.written.get(), 2)
    assert frame and debits == [True]
    response = bytes(types.ResPQ(1, 2, b"pq", []))
    connection._recv_queue.put_nowait((struct.pack("<qqi", 0, 4, len(response)) + response, None))
    assert await asyncio.wait_for(connecting, 2)
    assert sender.auth_key and sender._auto_reconnect is False
    assert scope.attempt_budget is not None and scope.attempt_budget.attempts == 1
    assert not main_sink.frames and main.physical_connected()
    await gate._close_photo_aux_lease()


@pytest.mark.parametrize("transport_failure", [False, True])
async def test_unknown_aux_import_requires_teardown_and_key_discard(
    image_wire: _WireHarness, transport_failure: bool
) -> None:
    gate, main, main_sink = image_wire[0], image_wire[1], image_wire[3]
    lease = _photo_lease(gate, _PhotoBudget(), 2)
    aux, connection, _sink = _connected_photo_sender(gate, lease)
    request = functions.auth.ImportAuthorizationRequest(id=12, bytes=b"private")
    cap, future, state = await _prepare_photo_request(aux, lease, request, setup=True, auxiliary=True)
    assert aux.write_packet(connection._send_queue.get_nowait(), connection._send)
    owner = cap.wire_owner
    assert owner is not None and owner.claimed == 1
    if transport_failure:
        error = ConnectionError("auxiliary receive failed")
        with pytest.raises(ConnectionError, match="auxiliary receive failed"):
            await aux._disconnect(error)
    await gate._retire_uncertain_photo_bootstrap(cap, lease)
    with pytest.raises((asyncio.CancelledError, ConnectionError)):
        await future
    intent = cast(dict[str, dict[str, object]], gate._ensure_safety_ledger()._record["intents"])[owner.attempt_id]
    assert intent["phase"] == "unknown" and cast(dict[str, object], intent["aux_bootstrap"])["contained"] is True
    assert aux.auth_key.key is None and gate._photo_aux_lease is None
    assert gate._wire_fault is None and main.physical_connected() and not main_sink.frames


async def test_failed_gate_teardown_keeps_session_flock_pinned(
    wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.state import telegram_session_lease

    gate, sender, connection, _sink = wire
    with telegram_session_lease(tmp_path) as lease:
        gate.bind_session_lease(lease)

        async def failed_disconnect() -> None:
            raise RuntimeError("test teardown failure")

        monkeypatch.setattr(sender, "disconnect", failed_disconnect)
        with pytest.raises(RuntimeError, match="test teardown failure"):
            await gate.close_rpc_scheduler()
    with pytest.raises(RuntimeError, match="already owned"), telegram_session_lease(tmp_path):
        pass
    await connection.disconnect()
    pin = gate._session_pin
    assert pin is not None
    pin._release()
    gate._session_pin = None
    with telegram_session_lease(tmp_path) as replacement:
        assert replacement.is_held()


async def test_invalid_account_identity_revokes_image_scope(image_wire: _WireHarness) -> None:
    gate = image_wire[0]
    token = gate.capture_image_scope()
    assert token is not None and gate.claim_image_scope(token)
    await gate._ensure_safety_ledger().reject_identity_result(mismatched_account=False)
    assert not gate.claim_image_scope(token)
    assert gate.capture_image_scope() is None


@pytest.mark.parametrize("code", [None, 16, 17, 32, 33])
async def test_vendor_replay_reports_original_owner_budget_rejection(wire: _WireHarness, code: int | None) -> None:
    from telethon.tl.core.tlmessage import TLMessage
    from telethon.tl.types import BadMsgNotification, BadServerSalt

    from mcp_telegram.telegram_rpc_scheduler import BudgetRejection, BudgetRejectionBoundary, ResendCause

    gate, sender, connection, sink = wire
    observations: list[dict[str, object]] = []
    gate.set_rpc_request_observer(lambda **fields: observations.append(fields))
    budget = RpcAttemptBudget(1)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    original_future = state.future
    owner = sender.require_owned(state).owner
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert state.msg_id is not None
    if code is None:
        await sender._handle_bad_server_salt(TLMessage(99, 0, BadServerSalt(state.msg_id, 1, 48, 9)))
    else:
        await sender._handle_bad_notification(TLMessage(99, 0, BadMsgNotification(state.msg_id, 1, code)))
    assert await sender._send_queue.next_state() is state
    assert sender.require_owned(state).owner is owner and state.future is original_future
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await sender._prepare_state(state)
    await asyncio.gather(*sender._observing)
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await result
    event = next(row for row in observations if row.get("phase") == "budget_rejected")
    rejection = cast(BudgetRejection, event["rejection"])
    assert rejection.boundary is BudgetRejectionBoundary.OWNER_PREPARE
    assert rejection.enqueue_trace[-1] == (
        ResendCause.BAD_SERVER_SALT if code is None else ResendCause.BAD_MSG_NOTIFICATION,
        code,
    )
    assert rejection.claimed_count == 1 and rejection.write_returned and rejection.attempted_ordinal == 2
    assert budget.attempts == 1 and len(sink.frames) == 1


async def test_preowner_budget_rejection_has_no_invented_owner(wire: _WireHarness) -> None:
    from mcp_telegram.telegram_rpc_scheduler import BudgetRejection, BudgetRejectionBoundary, ResendCause

    gate, _, _, sink = wire
    observations: list[dict[str, object]] = []
    gate.set_rpc_request_observer(lambda **fields: observations.append(fields))
    budget = RpcAttemptBudget(1, attempts=1)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
        diagnostic_retry_cause=ResendCause.GATEWAY_TRANSIENT,
    )
    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await _AdmissionAwareSender(gate, scope).send(GetStateRequest())
    event = next(row for row in observations if row.get("phase") == "budget_rejected")
    rejection = cast(BudgetRejection, event["rejection"])
    assert rejection.boundary is BudgetRejectionBoundary.NEW_APPLICATION
    assert rejection.owner_attempt_id is None and rejection.claimed_count == 0
    assert rejection.enqueue_trace == ((ResendCause.GATEWAY_TRANSIENT, None),)
    assert rejection.attempted_ordinal == 2 and sink.frames == []


async def test_budget_rejection_at_claim_records_physical_boundary(wire: _WireHarness) -> None:
    from mcp_telegram.telegram_rpc_scheduler import BudgetRejection, BudgetRejectionBoundary

    gate, sender, connection, sink = wire
    observations: list[dict[str, object]] = []
    gate.set_rpc_request_observer(lambda **fields: observations.append(fields))
    budget = RpcAttemptBudget(1)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=budget,
        attempt_evidence=RpcAttemptEvidence(),
    )
    first = sender.send_owned(GetStateRequest(), scope)
    first_state = await sender._send_queue.next_state()
    await sender._prepare_state(first_state)
    first_packet = connection._send_queue.get_nowait()
    second = sender.send_owned(GetStateRequest(), scope)
    second_state = await sender._send_queue.next_state()
    await sender._prepare_state(second_state)
    second_packet = connection._send_queue.get_nowait()
    assert sender.write_packet(first_packet, connection._send)
    assert not sender.write_packet(second_packet, connection._send)
    event = next(row for row in observations if row.get("phase") == "budget_rejected")
    rejection = cast(BudgetRejection, event["rejection"])
    assert rejection.boundary is BudgetRejectionBoundary.OWNER_CLAIM
    assert rejection.claimed_count == 0 and rejection.attempted_ordinal == 2
    assert budget.attempts == 1 and len(sink.frames) == 1
    first.cancel()
    second.cancel()


@pytest.mark.parametrize("with_floor", [False, True])
async def test_clean_shutdown_contains_only_owned_unknown_read(  # noqa: PLR0914 - one real shutdown and reopen
    image_wire: _WireHarness, with_floor: bool
) -> None:
    gate, sender, connection, sink = image_wire
    selected = WorkRevision(WorkKey(DemandKind.DELTA_GAP_FILL, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(DemandKind.DELTA_GAP_FILL).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=DemandKind.DELTA_GAP_FILL,
        acquisition_kind=AcquisitionKind.MESSAGE_HISTORY_PAGE,
        attempt_budget=RpcAttemptBudget(1, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    result = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert len(sink.frames) == 1
    if with_floor:
        await gate._ensure_safety_ledger().record_floor(time.time() + 3600)
    await gate.close_rpc_scheduler()
    with pytest.raises(asyncio.CancelledError):
        await result
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    intents = cast(dict[str, dict[str, object]], record["intents"])
    assert len(intents) == 1
    receipt = next(iter(intents.values()))
    assert receipt["phase"] == "unknown" and receipt["read_retry"] == {"reason": "clean_shutdown"}
    assert record["protection"] is None and record["recovery"] is None
    assert record["methods"] == {}
    if with_floor:
        retry_until = gate._ensure_safety_ledger().status()["retry_until_utc"]
        assert isinstance(retry_until, float) and retry_until > time.time() + 3500
    saved_scope = cast(dict[str, int], record["scope"])
    restored = telegram_rpc.TelegramRpcSafetyLedger(
        gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"]
    )
    assert restored.protection_reason is None and not restored._unresolved()


async def test_daemon_shutdown_settles_sender_before_cancelling_read_caller(  # noqa: PLR0914 - real shutdown and ledger
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram import daemon
    from tests.test_daemon import _ConnectionStub, _typed_ctx

    gate, sender, connection, sink = image_wire
    kind = DemandKind.DELTA_GAP_FILL
    selected = WorkRevision(WorkKey(kind, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(kind).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=kind,
        acquisition_kind=AcquisitionKind.MESSAGE_HISTORY_PAGE,
        attempt_budget=RpcAttemptBudget(2, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
    result = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert len(sink.frames) == 1

    async def caller() -> None:
        await result

    task = asyncio.create_task(caller())
    await asyncio.sleep(0)
    ctx = _typed_ctx(client=gate, conn=_ConnectionStub(), background_tasks={task}, socket_path=tmp_path / "daemon.sock")
    gate.set_shutdown_requested(ctx.shutdown_event.is_set)
    second = sender.send_owned(messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0), scope)
    second_state = await sender._send_queue.next_state()
    await sender._prepare_state(second_state)
    packet = connection._send_queue.get_nowait()

    async def keep_fixture_connections(_ctx: object) -> None:
        pass

    monkeypatch.setattr(daemon, "_close_runtime_connections", keep_fixture_connections)
    ctx.shutdown_request.request("sigterm")
    assert not sender.write_packet(packet, connection._send)
    assert len(sink.frames) == 1
    await daemon._shutdown_sync_main_context(ctx)
    assert second.done()
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
    assert receipt["phase"] == "unknown" and receipt["read_retry"] == {"reason": "clean_shutdown"}
    assert record["protection"] is None and record["recovery"] is None
    saved_scope = cast(dict[str, int], record["scope"])
    restored = telegram_rpc.TelegramRpcSafetyLedger(
        gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"]
    )
    assert restored.protection_reason is None and not restored._unresolved()


async def test_shutdown_during_intent_persistence_cannot_dispatch(  # noqa: PLR0914 - real storage and reopen
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, sender, connection, sink = image_wire
    stopped = asyncio.Event()
    gate.set_shutdown_requested(stopped.is_set)
    ledger = gate._ensure_safety_ledger()
    prepare = ledger.prepare
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_prepare(*args: object, **kwargs: object) -> None:
        await prepare(*args, **kwargs)  # type: ignore[arg-type]
        entered.set()
        await release.wait()

    monkeypatch.setattr(ledger, "prepare", blocked_prepare)
    scope = TelegramRpcScope(
        TelegramRpcSource.MCP_INTERACTIVE,
        RpcServiceClass.INTERACTIVE,
        time.monotonic() + 10,
        asyncio.current_task(),
        attempt_budget=RpcAttemptBudget(1),
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(GetStateRequest(), scope)
    state = await sender._send_queue.next_state()
    preparing = asyncio.create_task(sender._prepare_state(state))
    await entered.wait()
    stopped.set()
    release.set()
    with pytest.raises(RpcAdmissionClosedError):
        await preparing
    with pytest.raises(RpcAdmissionClosedError):
        await result
    assert connection._send_queue.empty() and sink.frames == []
    await gate.close_rpc_scheduler()
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    assert record["intents"] == {} and record["protection"] is None
    saved_scope = cast(dict[str, int], record["scope"])
    restored = telegram_rpc.TelegramRpcSafetyLedger(
        gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"]
    )
    assert restored.protection_reason is None and not restored._unresolved()


async def test_reconnect_discards_only_previous_shutdown_candidates(wire: _WireHarness) -> None:
    gate, _sender, _connection, _sink = wire
    original = gate._safety_store.load_record()
    gate._shutdown_read_attempts.add("old-attempt")
    gate._shutdown_clear_introduced_hold = True
    gate._transport_state = _TransportBoundaryState.DISCONNECTED

    gate._begin_transport_connect()

    assert not gate._shutdown_read_attempts
    assert gate._shutdown_clear_introduced_hold is None
    assert gate._safety_store.load_record() == original
    gate._finish_transport_connect()


async def test_failed_shutdown_keeps_unknown_read_blocking(
    wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.state import telegram_session_lease

    gate, sender, connection, _sink = wire
    selected = WorkRevision(WorkKey(DemandKind.DELTA_GAP_FILL, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.DELTA_SYNC,
        demand_contract(DemandKind.DELTA_GAP_FILL).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=DemandKind.DELTA_GAP_FILL,
        acquisition_kind=AcquisitionKind.MESSAGE_HISTORY_PAGE,
        attempt_budget=RpcAttemptBudget(1, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    with telegram_session_lease(tmp_path) as lease:
        gate.bind_session_lease(lease)
        request = messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0)
        result = sender.send_owned(request, scope)
        state = await sender._send_queue.next_state()
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)

        async def fail_drain() -> None:
            raise RuntimeError("unconfirmed shutdown")

        monkeypatch.setattr(gate, "_drain_cooldown_saves", fail_drain)
        with pytest.raises(RuntimeError, match="unconfirmed shutdown"):
            await gate.close_rpc_scheduler()
        with pytest.raises(asyncio.CancelledError):
            await result
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and "read_retry" not in receipt
        assert record["protection"] == "unresolved_outbound_outcome"
        pin = gate._session_pin
        assert pin is not None
        pin._release()
        gate._session_pin = None


async def test_shutdown_does_not_contain_unknown_telegram_mutation(image_wire: _WireHarness) -> None:
    gate, sender, connection, _sink = image_wire
    selected = WorkRevision(WorkKey(DemandKind.LIVE_HYDRATION_BATCH, 42, "dialog:11"), "revision")
    scope = TelegramRpcScope(
        TelegramRpcSource.FACT_HYDRATION_LIVE,
        demand_contract(DemandKind.LIVE_HYDRATION_BATCH).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=DemandKind.LIVE_HYDRATION_BATCH,
        acquisition_kind=AcquisitionKind.MESSAGE_LOOKUP,
        attempt_budget=RpcAttemptBudget(1, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    result = sender.send_owned(messages.TranscribeAudioRequest(types.InputPeerUser(11, 1), 123), scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    await gate.close_rpc_scheduler()
    with pytest.raises(asyncio.CancelledError):
        await result
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
    assert receipt["phase"] == "unknown" and "read_retry" not in receipt
    assert record["protection"] == "unresolved_outbound_outcome"


@pytest.mark.parametrize("with_floor", [False, True])
async def test_native_channel_difference_shutdown_recovers_without_durable_work_selection(  # noqa: PLR0914, PLR0915
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_floor: bool
) -> None:
    from telethon._updates import ChannelState, SessionState

    from mcp_telegram import daemon
    from tests.test_daemon import _ConnectionStub, _typed_ctx

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    snapshot = box.session_state()
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        assert isinstance(state.request, functions.updates.GetChannelDifferenceRequest)
        assert state.request.pts == 21
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        assert owner.scope.attempt_budget is not None and owner.scope.attempt_budget.selected is None
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1 and box.session_state() == snapshot
        if with_floor:
            await gate._ensure_safety_ledger().record_floor(time.time() + 3600)
        ctx = _typed_ctx(
            client=gate, conn=_ConnectionStub(), background_tasks={loop}, socket_path=tmp_path / "daemon.sock"
        )
        gate.set_shutdown_requested(ctx.shutdown_event.is_set)

        async def keep_fixture_connections(_ctx: object) -> None:
            pass

        monkeypatch.setattr(daemon, "_close_runtime_connections", keep_fixture_connections)
        ctx.shutdown_request.request("sigterm")
        await daemon._shutdown_sync_main_context(ctx)
        assert loop.done() and box.session_state() == snapshot
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and receipt["read_retry"] == {"reason": "clean_shutdown"}
        assert record["protection"] is None and record["recovery"] is None
        saved_scope = cast(dict[str, int], record["scope"])
        restored = TelegramRpcSafetyLedger(gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"])
        assert restored.protection_reason is None and not restored._unresolved()
        if with_floor:
            retry_until = restored.status()["retry_until_utc"]
            assert isinstance(retry_until, float) and retry_until > time.time() + 3500
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


async def test_native_difference_caller_cancellation_is_not_clean_shutdown(image_wire: _WireHarness) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    snapshot = box.session_state()
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        assert isinstance(state.request, functions.updates.GetChannelDifferenceRequest)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await asyncio.gather(*sender._observing, return_exceptions=True)
        await gate.close_rpc_scheduler()
        assert box.session_state() == snapshot
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and "read_retry" not in receipt
        assert record["protection"] == "unresolved_outbound_outcome"
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


@pytest.mark.parametrize("foreign_selection", [False, True])
async def test_unowned_difference_cannot_use_native_shutdown_recovery(
    image_wire: _WireHarness, foreign_selection: bool
) -> None:
    gate, sender, connection, sink = image_wire
    selected = (
        WorkRevision(WorkKey(DemandKind.TELETHON_UPDATE_DIFFERENCE, 43, "dialog:11"), "revision")
        if foreign_selection
        else None
    )
    scope = TelegramRpcScope(
        TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE,
        demand_contract(DemandKind.TELETHON_UPDATE_DIFFERENCE).service_class,
        time.monotonic() + 10,
        asyncio.current_task(),
        demand_kind=DemandKind.TELETHON_UPDATE_DIFFERENCE,
        acquisition_kind=AcquisitionKind.UPDATE_DIFFERENCE,
        attempt_budget=RpcAttemptBudget(1, selected=selected),
        attempt_evidence=RpcAttemptEvidence(),
    )
    request = functions.updates.GetChannelDifferenceRequest(
        types.InputChannel(11, 1), types.ChannelMessagesFilterEmpty(), 21, 10
    )
    result = sender.send_owned(request, scope)
    state = await sender._send_queue.next_state()
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert len(sink.frames) == 1
    await gate.close_rpc_scheduler()
    with pytest.raises(asyncio.CancelledError):
        await result
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
    assert receipt["phase"] == "unknown" and "read_retry" not in receipt
    assert record["protection"] == "unresolved_outbound_outcome"


async def test_native_difference_unclean_restart_keeps_unresolved_hold(image_wire: _WireHarness) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    snapshot = box.session_state()
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1 and box.session_state() == snapshot
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        scope = cast(dict[str, int], record["scope"])
        reopened = TelegramRpcSafetyLedger(gate._safety_store, dc_id=scope["dc_id"], key_id=scope["key_id"])
        assert reopened._unresolved() and reopened.protection_reason == "unresolved_outbound_outcome"
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


async def test_native_difference_failed_teardown_keeps_unresolved_hold(
    wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon._updates import ChannelState, SessionState

    from mcp_telegram.state import telegram_session_lease

    gate, sender, connection, sink = wire
    with telegram_session_lease(tmp_path) as lease:
        gate.bind_session_lease(lease)
        box = gate._message_box
        box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
        gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
        box.try_begin_get_diff(11, "fixture channel gap")
        snapshot = box.session_state()
        loop = asyncio.create_task(gate._update_loop())
        gate._updates_handle = loop
        try:
            state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
            await sender._prepare_state(state)
            assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
            assert len(sink.frames) == 1

            async def fail_drain() -> None:
                raise RuntimeError("unconfirmed shutdown")

            monkeypatch.setattr(gate, "_drain_cooldown_saves", fail_drain)
            with pytest.raises(RuntimeError, match="unconfirmed shutdown"):
                await gate.close_rpc_scheduler()
            await asyncio.gather(loop, return_exceptions=True)
            assert box.session_state() == snapshot
            encoded = gate._safety_store.load_record()
            assert encoded is not None
            record = cast(dict[str, object], json.loads(encoded))
            receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
            assert receipt["phase"] == "unknown" and "read_retry" not in receipt
            assert record["protection"] == "unresolved_outbound_outcome"
        finally:
            if not loop.done():
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            pin = gate._session_pin
            if pin is not None:
                pin._release()
                gate._session_pin = None


@pytest.mark.parametrize("changed", ["account_id", "dc_id", "auth_key_id"])
async def test_native_difference_shutdown_does_not_contain_stale_scope(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1
        auth = gate.retained_auth_scope()
        assert auth is not None
        stale = replace(auth, **{changed: getattr(auth, changed) + 1})
        monkeypatch.setattr(gate, "retained_auth_scope", lambda: stale)
        await gate.close_rpc_scheduler()
        await asyncio.gather(loop, return_exceptions=True)
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and "read_retry" not in receipt
        assert record["protection"] == "unresolved_outbound_outcome"
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


async def test_native_difference_shutdown_does_not_clear_pending_mutation(image_wire: _WireHarness) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        selected = WorkRevision(WorkKey(DemandKind.LIVE_HYDRATION_BATCH, 42, "dialog:11"), "revision")
        scope = TelegramRpcScope(
            TelegramRpcSource.FACT_HYDRATION_LIVE,
            demand_contract(DemandKind.LIVE_HYDRATION_BATCH).service_class,
            time.monotonic() + 10,
            asyncio.current_task(),
            demand_kind=DemandKind.LIVE_HYDRATION_BATCH,
            acquisition_kind=AcquisitionKind.MESSAGE_LOOKUP,
            attempt_budget=RpcAttemptBudget(1, selected=selected),
            attempt_evidence=RpcAttemptEvidence(),
        )
        mutation = sender.send_owned(messages.TranscribeAudioRequest(types.InputPeerUser(11, 1), 123), scope)
        second = await sender._send_queue.next_state()
        await sender._prepare_state(second)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 2
        await gate.close_rpc_scheduler()
        await asyncio.gather(loop, mutation, return_exceptions=True)
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipts = list(cast(dict[str, dict[str, object]], record["intents"]).values())
        assert len(receipts) == 2
        assert any(receipt.get("read_retry") == {"reason": "clean_shutdown"} for receipt in receipts)
        assert any(
            "TranscribeAudioRequest" in str(receipt["method"]) and "read_retry" not in receipt for receipt in receipts
        )
        assert record["protection"] == "unresolved_outbound_outcome"
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


@pytest.mark.parametrize("history", [False, True])
async def test_native_owner_cannot_contain_non_difference_method_on_shutdown(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, history: bool
) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    classified = gate._call_classified_difference
    other = (
        messages.GetHistoryRequest(types.InputPeerUser(11, 1), 0, None, 0, 1, 0, 0, 0) if history else GetStateRequest()
    )

    async def substitute(request: object, *, ordered: bool) -> object:
        assert isinstance(request, functions.updates.GetChannelDifferenceRequest)
        return await classified(other, ordered=ordered)

    monkeypatch.setattr(gate, "_call_classified_difference", substitute)
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        assert state.request is other
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        assert owner.scope.owner_task is loop
        assert owner.scope.attempt_budget is not None and owner.scope.attempt_budget.selected is None
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1
        await gate.close_rpc_scheduler()
        await asyncio.gather(loop, return_exceptions=True)
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and "read_retry" not in receipt
        assert record["protection"] == "unresolved_outbound_outcome"
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


async def test_native_account_difference_shutdown_recovers_without_selected_work(image_wire: _WireHarness) -> None:
    from telethon._updates import SessionState
    from telethon._updates.messagebox import ENTRY_ACCOUNT

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [])
    box.try_begin_get_diff(ENTRY_ACCOUNT, "fixture account gap")
    snapshot = box.session_state()
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        assert isinstance(state.request, functions.updates.GetDifferenceRequest)
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        assert owner.scope.attempt_budget is not None and owner.scope.attempt_budget.selected is None
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1
        await gate.close_rpc_scheduler()
        await asyncio.gather(loop, return_exceptions=True)
        assert box.session_state() == snapshot
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert receipt["phase"] == "unknown" and receipt["read_retry"] == {"reason": "clean_shutdown"}
        scope = cast(dict[str, int], record["scope"])
        reopened = TelegramRpcSafetyLedger(gate._safety_store, dc_id=scope["dc_id"], key_id=scope["key_id"])
        assert reopened.protection_reason is None and not reopened._unresolved()
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


async def test_daemon_shutdown_settles_retained_profile_before_cancelling_caller(  # noqa: PLR0914, PLR0915 - physical wire and durable owner
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram import daemon
    from mcp_telegram.daemon_entity_info import DaemonEntityInfoService
    from mcp_telegram.entity_profile.ports import ProfileCollectionPort
    from mcp_telegram.entity_profile.refresh import EntityProfileDemandAdapter
    from mcp_telegram.telegram_demand import DurableDemandAdapter
    from mcp_telegram.telegram_demand_coordinator import CoordinatorState, TelegramDemandCoordinator
    from mcp_telegram.telegram_rpc_scheduler import current_rpc_scope
    from tests.test_daemon import _ConnectionStub, _typed_ctx
    from tests.test_entity_profile_full_user_pair import _pair_service, _PairClient, _prepare
    from tests.test_telegram_demand_coordinator import _adapters

    gate, sender, connection, sink = image_wire
    ctx = _typed_ctx(client=gate, conn=_ConnectionStub(), socket_path=tmp_path / "daemon.sock")
    gate.set_shutdown_requested(ctx.shutdown_event.is_set)
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    conn, raw_service = _prepare(tmp_path / "profile.db")
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE entity_profile_refresh_state SET next_section='avatar_history'")
    conn.commit()
    await cast(DaemonEntityInfoService, raw_service).shutdown()
    client = _PairClient(account_id=42)
    service = cast(DaemonEntityInfoService, _pair_service(conn, client, enabled=True))

    class Collection:
        async def fetch_profile_collection_page(self, _reference: object, _section: str, _cursor: object) -> object:
            return await _AdmissionAwareSender(gate, current_rpc_scope()).send(
                functions.photos.GetUserPhotosRequest(user_id=types.InputUser(11, 1), offset=0, max_id=0, limit=1)
            )

    client.collection_port = cast(ProfileCollectionPort, Collection())
    refresh = service.refresh_coordinator
    assert refresh is not None
    adapters = cast(dict[DemandKind, DurableDemandAdapter], cast(object, _adapters()))
    adapters[kind] = EntityProfileDemandAdapter(refresh)
    coordinator = TelegramDemandCoordinator(adapters, ctx.shutdown_event)
    coordinator.defer_retained_shutdown_until_transport_settles()
    ctx.coordinator = coordinator
    pump = asyncio.create_task(coordinator.run())
    ctx.background_tasks.add(pump)
    state = await asyncio.wait_for(sender._send_queue.next_state(), 5)
    await sender._prepare_state(state)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    assert len(sink.frames) == 1
    ctx.shutdown_request.request("sigterm")
    async with asyncio.timeout(5):
        while coordinator.state is not CoordinatorState.STOPPING:
            await asyncio.sleep(0)
    assert coordinator._retained_task is not None and not coordinator._retained_task.done()

    async def keep_fixture_connections(_ctx: object) -> None:
        pass

    monkeypatch.setattr(daemon, "_close_runtime_connections", keep_fixture_connections)
    await daemon._shutdown_sync_main_context(ctx)
    encoded = gate._safety_store.load_record()
    assert encoded is not None
    record = cast(dict[str, object], json.loads(encoded))
    receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
    assert receipt["phase"] == "unknown" and receipt["read_retry"] == {"reason": "clean_shutdown"}
    saved_scope = cast(dict[str, int], record["scope"])
    reopened = TelegramRpcSafetyLedger(gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"])
    assert reopened.protection_reason is None and not reopened._unresolved()
    await service.shutdown()
    conn.close()


async def test_native_difference_deadline_then_sigterm_recovers_ledger(  # noqa: PLR0914, PLR0915 - physical lifecycle and persistence
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon._updates import ChannelState, SessionState

    from mcp_telegram import daemon
    from mcp_telegram.telegram_rpc_scheduler import TelegramRpcAdmissionDeferred
    from tests.test_daemon import _ConnectionStub, _typed_ctx

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    snapshot = box.session_state()
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), timeout=5)
        assert isinstance(state.request, functions.updates.GetChannelDifferenceRequest)
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        assert len(sink.frames) == 1 and owner.response_timer is not None
        deadline = owner.response_timer.when()
        assert deadline is not None
        assert 55 < deadline - asyncio.get_running_loop().time() <= 60
        owner.response_timer.reschedule(asyncio.get_running_loop().time() - 1)
        async with asyncio.timeout(5):
            while state in sender._owned_states:
                await asyncio.sleep(0)
        assert not owner.revoked and owner.terminal
        assert state.msg_id not in sender._pending_state
        assert box.session_state() == snapshot and 11 in box.getting_diff_for
        hint = gate.rpc_eligibility(owner.method)
        assert isinstance(hint, TelegramRpcAdmissionDeferred)
        assert hint.eligible_at is not None and hint.eligible_at > time.monotonic() + 290
        assert len(sink.frames) == 1
        await sender._handle_rpc_result(
            TLMessage(123, 0, RpcResult(state.msg_id, None, types.RpcError(420, "FLOOD_WAIT_600")))
        )
        await gate._drain_cooldown_saves()
        assert gate._ensure_safety_ledger().floor_deadline > time.monotonic() + 590
        ctx = _typed_ctx(
            client=gate, conn=_ConnectionStub(), background_tasks={loop}, socket_path=tmp_path / "daemon.sock"
        )
        gate.set_shutdown_requested(ctx.shutdown_event.is_set)

        async def keep_fixture_connections(_ctx: object) -> None:
            pass

        monkeypatch.setattr(daemon, "_close_runtime_connections", keep_fixture_connections)
        ctx.shutdown_request.request("sigterm")
        await daemon._shutdown_sync_main_context(ctx)
        assert box.session_state() == snapshot
        encoded = gate._safety_store.load_record()
        assert encoded is not None
        record = cast(dict[str, object], json.loads(encoded))
        receipt = next(iter(cast(dict[str, dict[str, object]], record["intents"]).values()))
        assert (
            receipt["phase"] == "unknown"
            and cast(dict[str, object], receipt["read_retry"])["reason"] == "sender_timeout"
        )
        saved_scope = cast(dict[str, int], record["scope"])
        reopened = TelegramRpcSafetyLedger(gate._safety_store, dc_id=saved_scope["dc_id"], key_id=saved_scope["key_id"])
        assert reopened.protection_reason is None and not reopened._unresolved()
        assert reopened.floor_deadline > time.monotonic() + 590
    finally:
        if not loop.done():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


async def test_native_difference_known_response_disarms_deadline_during_receipt(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, _sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    ledger = gate._ensure_safety_ledger()
    original = cast(Callable[..., Awaitable[object]], ledger.complete)
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_complete(*args: object, **kwargs: object) -> object:
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ledger, "complete", blocked_complete)
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), 5)
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        timer = owner.response_timer
        assert timer is not None and timer.when() is not None
        state.future.set_result(types.updates.ChannelDifferenceEmpty(final=True, pts=22))
        await asyncio.wait_for(entered.wait(), 5)
        assert timer.when() is None and not owner.revoked
        assert not loop.done()
    finally:
        release.set()
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await gate.close_rpc_scheduler()


async def test_native_timeout_elapsed_floor_keeps_update_loop_and_gap(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon._updates import ChannelState, SessionState

    gate, sender, connection, sink = image_wire
    box = gate._message_box
    box.load(SessionState(42, 2, False, 10, 3, 1_700_000_000, 1, None), [ChannelState(11, 21)])
    gate._mb_entity_cache.extend([], [SimpleNamespace(id=11, access_hash=1, min=False)])
    box.try_begin_get_diff(11, "fixture channel gap")
    loop = asyncio.create_task(gate._update_loop())
    gate._updates_handle = loop
    try:
        state = await asyncio.wait_for(sender._send_queue.next_state(), 5)
        owner = cast(telegram_rpc._WireAttempt, sender.require_owned(state).owner)
        await sender._prepare_state(state)
        assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
        monkeypatch.setattr(gate, "rpc_eligibility", lambda _method=None: None)
        assert owner.response_timer is not None
        owner.response_timer.reschedule(asyncio.get_running_loop().time() - 1)
        async with asyncio.timeout(5):
            while not owner.terminal:
                await asyncio.sleep(0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert not loop.done() and 11 in box.getting_diff_for and len(sink.frames) == 1
        assert gate._ensure_safety_ledger()._record["methods"]
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await gate.close_rpc_scheduler()


async def _open_retained_photo_sender(
    gate: TelegramRpcGate, monkeypatch: pytest.MonkeyPatch, opened: list[bytes | None]
) -> telegram_rpc._AuxPhotoLease:
    async def fake_connect(sender: GuardedMTProtoSender, _connection: GuardedConnectionTcpFull) -> bool:
        opened.append(sender.auth_key.key)
        return True

    monkeypatch.setattr(GuardedMTProtoSender, "connect", fake_connect)
    lease = _photo_lease(gate, _PhotoBudget(), 2)
    await gate._connect_aux_photo_sender(lease, types.DcOption(id=3, ip_address="192.0.2.3", port=443))
    return lease


@pytest.mark.parametrize("authorized", [False, True])
async def test_media_dc_key_and_authorization_survive_lease_close(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, authorized: bool
) -> None:
    gate = image_wire[0]
    lease = _photo_lease(gate, _PhotoBudget(), 2)
    sender, _connection, _sink = _connected_photo_sender(gate, lease)
    sender._state.salt, sender._state.time_offset = 77, 5
    lease.authorized = authorized
    await gate._close_photo_aux_lease()
    assert sender.auth_key.key is None

    opened: list[bytes | None] = []
    reopened = await _open_retained_photo_sender(gate, monkeypatch, opened)
    assert opened == [bytes(reversed(range(256)))]
    assert reopened.sender is not None and reopened.authorized is authorized
    assert (reopened.sender._state.salt, reopened.sender._state.time_offset) == (77, 5)
    await gate._close_photo_aux_lease()


@pytest.mark.parametrize("rejection", ["transport", "rpc"])
async def test_rejected_media_dc_key_is_discarded_without_holding_the_account(
    image_wire: _WireHarness, monkeypatch: pytest.MonkeyPatch, rejection: str
) -> None:
    from telethon.errors import AuthKeyUnregisteredError
    from telethon.errors.common import AuthKeyNotFound

    gate = image_wire[0]
    first = _photo_lease(gate, _PhotoBudget(), 2)
    _connected_photo_sender(gate, first)
    first.authorized = True
    await gate._close_photo_aux_lease()

    lease = _photo_lease(gate, _PhotoBudget(), 2)
    selected = WorkRevision(WorkKey(DemandKind.MESSAGE_MEDIA_ACQUISITION, 42, "100:7"), "1:1:0")
    lease.rpc_scope = replace(lease.rpc_scope, attempt_budget=RpcAttemptBudget(2, selected=selected))
    sender, connection, _sink = _connected_photo_sender(gate, lease)
    request = functions.upload.GetFileRequest(cast(types.InputPhotoFileLocation, lease.locator.location), 0, 524288)
    _cap, future, state = await _prepare_photo_request(sender, lease, request, setup=False, auxiliary=True)
    assert sender.write_packet(connection._send_queue.get_nowait(), connection._send)
    if rejection == "transport":
        sender._pending_state[1] = state
        with pytest.raises(ConnectionError, match="no longer knows"):
            await sender._disconnect(AuthKeyNotFound())
        with pytest.raises(ConnectionError, match="no longer knows"):
            await future
    else:
        state.future.set_exception(AuthKeyUnregisteredError(request))
        with pytest.raises(AuthKeyUnregisteredError):
            await future
    await gate._close_photo_aux_lease()
    assert gate.account_safety_status() is None

    opened: list[bytes | None] = []
    reopened = await _open_retained_photo_sender(gate, monkeypatch, opened)
    assert opened == [None] and reopened.authorized is False
    await gate._close_photo_aux_lease()
