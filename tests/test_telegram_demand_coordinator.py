from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from telethon.tl import types

from mcp_telegram.config import RuntimeObservationConfig
from mcp_telegram.daemon_entity_info import DaemonEntityInfoService
from mcp_telegram.delta_sync import DeltaGapFillDemandAdapter, DeltaSyncWorker
from mcp_telegram.entity_profile.refresh import EntityProfileDemandAdapter
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.message_history.contracts import ForwardGapPage
from mcp_telegram.rpc_admission_observations import RpcAdmissionObservationAggregator, work_references
from mcp_telegram.runtime_observations import RuntimeObservationSink
from mcp_telegram.scheduled_messages import (
    ScheduledDiscoveryDemandAdapter,
    ScheduledMessageReconciler,
    ScheduledReconciliationPolicy,
)
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _apply_migrations
from mcp_telegram.telegram_demand import (
    DemandStatus,
    DurableDemandAdapter,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    RpcRetryAuthorization,
    current_demand_token,
)
from mcp_telegram.telegram_demand_coordinator import (
    CoordinatorState,
    TelegramDemandCoordinator,
    validate_durable_adapters,
)
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from mcp_telegram.telegram_rpc_consumers import (
    DURABLE_DEMAND_ORDER,
    TELEGRAM_DEMAND_CONTRACTS,
    DemandKind,
)
from mcp_telegram.telegram_rpc_scheduler import (
    RPC_SOURCE_SERVICE_CLASS,
    RpcAdmissionClosedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcMethodRecoveryPending,
    TelegramRpcScope,
    TelegramRpcSource,
)
from sqlite_writer_helpers import inline_writer
from tests.test_delta_sync import _ForwardPort, _message
from tests.test_entity_profile_full_user_pair import _prepare


class _Clock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


async def _noop() -> None:
    return None


async def test_retryable_failure_uses_bounded_cumulative_windows_and_backoff() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    progress: list[bool] = []
    coordinator.bind_canonical_progress(lambda: progress.append(True))

    async def acquire() -> None:
        adapter.run_calls[-1].debit()

    adapter.on_run = acquire
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    accounting = budget._accounting
    coordinator._active_kind = None
    coordinator.eligibility_changed(None)
    coordinator.eligibility_changed("some.method")
    clock.value = 129
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    assert budget.attempts == 1
    clock.value = 130
    coordinator.scan()
    assert kind in coordinator.ready_kinds
    await coordinator._execute_slice(kind)
    assert adapter.run_calls[-1] is budget
    assert budget._accounting is accounting
    assert budget.attempts == 2
    assert progress == []
    coordinator._active_kind = None
    clock.value = 189
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    clock.value = 190
    coordinator.scan()
    adapter.outcome_kind = SliceOutcomeKind.PROGRESSED
    await coordinator._execute_slice(kind)
    assert budget.attempts == 3
    assert progress == [True]
    assert adapter.selected not in coordinator._transient_stages


async def test_retryable_failure_waits_for_gate_without_extra_window() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    held = [False]
    adapters = _adapters({kind: DemandStatus(0, request_method="users.getFullUser")})
    adapter = adapters[kind]
    adapter.outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=clock,
        monotonic_clock=clock,
        rpc_eligibility=lambda _: TelegramRpcThrottled(latched=True) if held[0] else None,
    )
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    coordinator._active_kind = None
    held[0] = True
    clock.value = 130
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    assert len(adapter.run_calls) == 1
    clock.value = 3699
    coordinator.eligibility_changed(None)
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    clock.value = 3700
    held[0] = False
    coordinator.eligibility_changed("users.getFullUser")
    coordinator.scan()
    assert kind in coordinator.ready_kinds
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    await coordinator._execute_slice(kind)
    coordinator._active_kind = None
    for _ in range(3):
        coordinator.offer(kind)
        coordinator.scan()
    assert len(adapter.run_calls) == 2
    assert budget.attempts == 0
    assert kind not in coordinator.ready_kinds


async def test_retryable_failure_leaves_sibling_ready() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    sibling = DemandKind.DELTA_GAP_FILL
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0), sibling: DemandStatus(0)})
    adapters[kind].outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    await coordinator._execute_slice(kind)
    coordinator._active_kind = None
    coordinator.scan()
    assert sibling in coordinator.ready_kinds
    assert kind not in coordinator.ready_kinds
    await coordinator._execute_slice(sibling)
    assert len(adapters[sibling].run_calls) == 1


async def test_retryable_failure_prefers_existing_method_credit() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0, request_method="users.getFullUser")})
    adapter = adapters[kind]
    adapter.outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    credit = object()

    def authorize(budget: RpcAttemptBudget, method: str | None) -> RpcRetryAuthorization:
        assert method == "users.getFullUser"
        budget._retry_candidate = credit
        return RpcRetryAuthorization(500)

    coordinator = TelegramDemandCoordinator(
        adapters, clock=clock, monotonic_clock=clock, prepare_durable_retry=authorize
    )

    async def first_attempt() -> None:
        adapter.run_calls[-1].debit()

    adapter.on_run = first_attempt
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    coordinator._active_kind = None
    clock.value = 130
    coordinator.scan()
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS

    async def check_credit() -> None:
        assert budget.limit == budget.attempts == 1
        assert budget._retry_candidate is credit

    adapter.on_run = check_credit
    await coordinator._execute_slice(kind)
    assert budget.attempts == 1


async def test_inspect_work_is_read_only_and_reports_active_and_waiting() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)

    async def inspect_active() -> None:
        snapshot = coordinator.inspect_work(adapter.selected)
        assert snapshot["active_for_target"] is True
        assert snapshot["active_revision_matches"] is True

    adapter.on_run = inspect_active
    await coordinator._execute_slice(kind)
    snapshot = coordinator.inspect_work(adapter.selected)
    assert snapshot["active_for_target"] is False
    assert snapshot["hold_kind"] == "transient_backoff"
    assert snapshot["reason"] == "retryable_failure"
    assert snapshot["retry_after_seconds"] == 30
    assert snapshot["attempts"] == 0
    assert coordinator.inspect_work(adapter.selected) == snapshot


async def test_inspect_work_clears_active_after_cancellation() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    started = asyncio.Event()
    coordinator = TelegramDemandCoordinator(adapters)

    async def wait_for_cancel() -> None:
        started.set()
        await asyncio.Event().wait()

    adapter.on_run = wait_for_cancel
    task = asyncio.create_task(coordinator._execute_slice(kind))
    await started.wait()
    assert coordinator.inspect_work(adapter.selected)["active_for_target"] is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.inspect_work(adapter.selected)["active_for_target"] is False


async def test_inspect_work_distinguishes_exact_revision_and_deadline_reason() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    coordinator = TelegramDemandCoordinator(adapters)
    old = WorkRevision(adapter.selected.key, "old")
    unrelated = WorkRevision(WorkKey(kind, 1, "other"), "r1")

    async def fail() -> None:
        assert coordinator.inspect_work(old)["active_revision_matches"] is False
        assert coordinator.inspect_work(unrelated)["active_for_target"] is False
        current_demand_token().attempt_evidence.record_dispatch()
        raise TimeoutError

    adapter.on_run = fail
    await coordinator._execute_slice(kind)
    snapshot = coordinator.inspect_work(adapter.selected)
    assert snapshot["hold_kind"] == "transient_backoff"
    assert snapshot["reason"] == "deadline_exceeded"


def test_inspect_work_reports_gate_wait_and_clears_reason_on_release() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    held = [True]
    adapters = _adapters({kind: DemandStatus(0, request_method="users.getFullUser")})
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=clock,
        monotonic_clock=clock,
        rpc_eligibility=lambda _: TelegramRpcAdmissionDeferred(50, eligible_at=150) if held[0] else None,
    )
    selected = adapters[kind].selected
    snapshot = coordinator.inspect_work(selected)
    assert snapshot["hold_kind"] == "gate_wait"
    assert snapshot["reason"] == "admission_deferred"
    assert snapshot["retry_after_seconds"] == 50
    held[0] = False
    clock.value = 150
    coordinator.eligibility_changed(None)
    snapshot = coordinator.inspect_work(selected)
    assert snapshot["hold_kind"] == "none"
    assert snapshot["reason"] is None


@pytest.mark.parametrize("outcome", ["exception", "hint"])
async def test_plain_throttle_waits_for_finite_floor_without_new_budget(outcome: str) -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    hint: list[TelegramRpcThrottled | None] = [None]
    coordinator = TelegramDemandCoordinator(
        adapters, clock=clock, monotonic_clock=clock, rpc_eligibility=lambda _: hint[0]
    )
    if outcome == "exception":
        adapter.run_error = TelegramRpcThrottled(3600)
    else:
        adapter.outcome_kind = SliceOutcomeKind.DEFERRED

        async def set_hint() -> None:
            hint[0] = TelegramRpcThrottled(3600)

        adapter.on_run = set_hint
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    coordinator._active_kind = None
    hint[0] = None
    clock.value = 3699
    coordinator.eligibility_changed(None)
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    clock.value = 3700
    coordinator.scan()
    assert kind in coordinator.ready_kinds
    assert adapter.run_calls == [budget]
    assert budget.attempts == 0
    adapter.run_error = None
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS

    async def acquire() -> None:
        adapter.run_calls[-1].debit()

    adapter.on_run = acquire
    await coordinator._execute_slice(kind)
    assert adapter.run_calls == [budget, budget]
    assert budget.attempts == budget.limit == 1


async def test_released_gate_wait_does_not_renew_exhausted_budget() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.run_error = TelegramRpcThrottled(3600)

    async def acquire() -> None:
        adapter.run_calls[-1].debit()

    adapter.on_run = acquire
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    coordinator._active_kind = None
    clock.value = 3700
    coordinator.scan()
    await coordinator._execute_slice(kind)
    assert adapter.run_calls == [budget]
    assert budget.attempts == budget.limit == 1


async def test_expired_bare_invocation_is_not_revived_by_gate_notifications() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0, request_method="users.getFullUser")})
    adapter = adapters[kind]
    adapter.actual_method = "users.getFullUser"
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    coordinator._active_kind = None
    clock.value = 5000
    coordinator.eligibility_changed("users.getFullUser")
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    assert coordinator.inspect_work(adapter.selected)["reason"] == "no_progress"
    for _ in range(3):
        coordinator.eligibility_changed(None)
        coordinator.eligibility_changed("users.getFullUser")
        coordinator.scan()
        if kind in coordinator.ready_kinds:
            await coordinator._execute_slice(kind)
    assert adapter.run_calls == [budget]
    assert budget.attempts == 0


async def test_latched_hint_dominates_finite_throttle_exception() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.run_error = TelegramRpcThrottled(5)
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    coordinator._rpc_eligibility = lambda _: TelegramRpcThrottled(latched=True)
    await coordinator._execute_slice(kind)
    assert coordinator.inspect_work(adapter.selected)["retry_after_seconds"] is None
    clock.value += 3600
    coordinator.eligibility_changed(None)
    coordinator.scan()
    assert kind not in coordinator.ready_kinds


async def test_throttle_exception_preserves_later_floor_than_gate_hint() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.run_error = TelegramRpcThrottled(3600)
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    coordinator._rpc_eligibility = lambda _: TelegramRpcAdmissionDeferred(5, eligible_at=105)
    await coordinator._execute_slice(kind)
    assert coordinator.inspect_work(adapter.selected)["retry_after_seconds"] == 3600


async def test_throttle_does_not_replace_indefinite_gate_hold() -> None:
    kind = DemandKind.ENTITY_PROFILE_REFRESH
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.run_error = TelegramRpcThrottled(5)
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)
    coordinator._rpc_eligibility = lambda _: TelegramRpcAdmissionDeferred(5, eligible_at=None, reason="server")
    await coordinator._execute_slice(kind)
    clock.value += 100
    coordinator.scan()
    assert kind not in coordinator.ready_kinds
    assert coordinator.inspect_work(adapter.selected)["retry_after_seconds"] is None


async def test_capacity_notification_is_snapshotted_again_before_each_slice() -> None:
    kind = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    coordinator = TelegramDemandCoordinator(adapters)

    async def acquire() -> None:
        if len(adapter.run_calls) == 1:
            coordinator.eligibility_changed(None)
        if len(adapter.run_calls) <= 2:
            raise TelegramRpcAdmissionDeferred(1, reason="capacity")
        adapter.run_calls[-1].debit()

    adapter.on_run = acquire
    await coordinator._execute_slice(kind)
    budget = adapter.run_calls[0]
    deadline = coordinator._invocations[adapter.selected].deadline
    coordinator._active_kind = None
    coordinator.scan()
    assert coordinator.ready_kinds == (kind,)
    await coordinator._execute_slice(kind)
    coordinator._active_kind = None
    coordinator.scan()
    assert coordinator.ready_kinds == ()
    assert adapter.selected in coordinator._eligibility_waits
    assert budget.attempts == 0
    assert coordinator._invocations[adapter.selected].deadline == deadline
    coordinator.eligibility_changed(None)
    coordinator.scan()
    await coordinator._execute_slice(kind)
    assert adapter.run_calls == [budget, budget, budget]
    assert budget.attempts == 1


def test_capacity_notification_retains_unrelated_current_method_floor() -> None:
    kind = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({kind: DemandStatus(0, request_method="held.method")})
    adapter = adapters[kind]
    hint = TelegramRpcAdmissionDeferred(50, method_key="held.method", eligible_at=150, reason="method")
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(100),
        monotonic_clock=_Clock(100),
        rpc_eligibility=lambda _method: hint,
    )
    waits = dict(coordinator._eligibility_waits)
    for _ in range(3):
        coordinator.eligibility_changed(None)
        assert coordinator._eligibility_waits == waits
        assert adapter.selected in coordinator._excluded
    assert adapter.run_calls == []


class _Adapter:
    def __init__(self, kind: DemandKind, status: DemandStatus | None = None) -> None:
        self.kind = kind
        self.current_status = status
        self.selected = WorkRevision(WorkKey(kind, 1, kind.value), "r1")
        self.selections = [self.selected]
        self.outcome_kind = SliceOutcomeKind.PROGRESSED
        self.request_methods: dict[WorkRevision, str] = {}
        self.actual_method: str | None = None
        self.status_calls: list[float] = []
        self.run_calls: list[RpcAttemptBudget] = []
        self.run_error: BaseException | None = None
        self.on_run: Callable[[], Awaitable[None]] = _noop

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        self.status_calls.append(now)
        selected = next((revision for revision in self.selections if revision not in excluded), None)
        if self.current_status is None or selected is None:
            return None
        return DemandStatus(
            self.current_status.release_at,
            self.current_status.freshness_deadline,
            selected,
            self.request_methods.get(selected, self.current_status.request_method),
        )

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        self.run_calls.append(budget)
        budget.last_method = self.actual_method
        await self.on_run()
        if self.run_error is not None:
            raise self.run_error
        selected = budget.selected
        assert selected is not None
        if self.outcome_kind in {SliceOutcomeKind.PROGRESSED, SliceOutcomeKind.TERMINAL}:
            return SliceOutcome(selected, self.outcome_kind, f"{selected.revision}-committed")
        return SliceOutcome(selected, self.outcome_kind)


def _adapters(statuses: Mapping[DemandKind, DemandStatus] | None = None) -> dict[DemandKind, _Adapter]:
    statuses = statuses or {}
    return {kind: _Adapter(kind, statuses.get(kind)) for kind in DURABLE_DEMAND_ORDER}


async def test_background_snapshots_ignore_unrelated_wakes_and_refresh_on_offer_and_due() -> None:
    empty, future, other = DURABLE_DEMAND_ORDER[:3]
    clock = _Clock()
    calls = {empty: 0, future: 0}
    loop = asyncio.get_running_loop()
    completed: asyncio.Queue[DemandKind] = asyncio.Queue()

    def read_empty(_now: float, _excluded: frozenset[WorkRevision]) -> DemandStatus | None:
        calls[empty] += 1
        loop.call_soon_threadsafe(completed.put_nowait, empty)
        return None

    def read_future(_now: float, _excluded: frozenset[WorkRevision]) -> DemandStatus | None:
        calls[future] += 1
        loop.call_soon_threadsafe(completed.put_nowait, future)
        return DemandStatus(110)

    coordinator = TelegramDemandCoordinator(
        _adapters(),
        clock=clock,
        monotonic_clock=clock,
        status_readers={empty: read_empty, future: read_future},
        safety_scan_seconds=60,
    )
    task = asyncio.create_task(coordinator.run())

    async def harvested(kind: DemandKind, deadline: float) -> None:
        while (
            (snapshot := coordinator._applied_snapshot.get(kind)) is None
            or snapshot.refresh_at != deadline
            or kind in coordinator._snapshot_tasks
        ):
            await asyncio.sleep(0)

    try:
        assert {await asyncio.wait_for(completed.get(), 2) for _ in range(2)} == {empty, future}
        for _ in range(5):
            coordinator.offer(other)
            await asyncio.sleep(0.01)
        assert calls == {empty: 1, future: 1}
        coordinator.offer(empty)
        assert await asyncio.wait_for(completed.get(), 2) == empty
        await asyncio.wait_for(harvested(empty, 160), 2)
        assert calls == {empty: 2, future: 1}
        clock.value = 110
        coordinator.offer(other)
        assert await asyncio.wait_for(completed.get(), 2) == future
        await asyncio.wait_for(harvested(future, 170), 2)
        assert calls == {empty: 2, future: 2}
        clock.value = 161
        coordinator.eligibility_changed()
        assert await asyncio.wait_for(completed.get(), 2) == empty
        assert calls[empty] == 3
    finally:
        coordinator.shutdown()
        await task


@pytest.mark.parametrize("kind", DURABLE_DEMAND_ORDER)
@pytest.mark.parametrize("outcome_kind", list(SliceOutcomeKind))
async def test_slice_receipt_only_claims_owner_committed_outcome(
    kind: DemandKind, outcome_kind: SliceOutcomeKind
) -> None:
    class Recorder:
        def __init__(self) -> None:
            self.rows: list[dict[str, object]] = []

        def record(self, **row: object) -> bool:
            self.rows.append(row)
            return True

    recorder = Recorder()
    observer = RpcAdmissionObservationAggregator(recorder, policy=RuntimeObservationConfig(), method_names=frozenset())
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.outcome_kind = outcome_kind
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock(), monotonic_clock=_Clock(), observer=observer)
    await coordinator._execute_slice(kind)
    row = next(row for row in recorder.rows if row.get("outcome") == "slice_receipt")
    payload = cast(dict[str, object], row["payload"])
    assert row["reason_code"] == outcome_kind.value
    assert (payload["work_ref"], payload["selected_ref"]) == work_references(adapter.selected)
    if outcome_kind in {SliceOutcomeKind.PROGRESSED, SliceOutcomeKind.TERMINAL}:
        assert payload["committed_ref"] == work_references(WorkRevision(adapter.selected.key, "r1-committed"))[1]
    else:
        assert "committed_ref" not in payload


async def test_retryable_receipt_joins_later_committed_revision() -> None:
    class Recorder:
        def __init__(self) -> None:
            self.rows: list[dict[str, object]] = []

        def record(self, **row: object) -> bool:
            self.rows.append(row)
            return True

    recorder = Recorder()
    observer = RpcAdmissionObservationAggregator(recorder, policy=RuntimeObservationConfig(), method_names=frozenset())
    kind = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.outcome_kind = SliceOutcomeKind.RETRYABLE_FAILURE
    clock = _Clock(100)
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock, observer=observer)
    await coordinator._execute_slice(kind)
    adapter.outcome_kind = SliceOutcomeKind.PROGRESSED
    clock.value = 130
    coordinator.scan()
    await coordinator._execute_slice(kind)
    rows = [row for row in recorder.rows if row.get("outcome") == "slice_receipt"]
    assert [row["reason_code"] for row in rows] == ["retryable_failure", "progressed"]
    first, second = (cast(dict[str, object], row["payload"]) for row in rows)
    assert first["work_ref"] == second["work_ref"] and first["selected_ref"] == second["selected_ref"]
    assert first["retry_not_before_monotonic"] == 130
    assert "committed_ref" not in first and "committed_ref" in second


@pytest.mark.parametrize("kind", [DemandKind.DELTA_GAP_FILL, DemandKind.ENTITY_PROFILE_REFRESH])
async def test_slice_receipt_matches_real_sqlite_owner_commit_after_reopen(tmp_path: Path, kind: DemandKind) -> None:
    path = tmp_path / "owner.db"
    conn, raw_service = _prepare(path)
    service = cast(DaemonEntityInfoService, raw_service)
    writer = await SQLiteWriter.open(path)
    sink = RuntimeObservationSink(path, writer=writer, retention_ttl_seconds=3600, policy=RuntimeObservationConfig())
    observer = RpcAdmissionObservationAggregator(sink, policy=RuntimeObservationConfig(), method_names=frozenset())
    adapters: dict[DemandKind, DurableDemandAdapter] = dict(_adapters())
    if kind is DemandKind.DELTA_GAP_FILL:
        conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
        conn.commit()
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status,delta_refresh_requested_at) VALUES(77,'synced',1)")
        conn.execute("INSERT INTO full_history_enrollment VALUES(77,1,1)")
        conn.commit()
        port = _ForwardPort([ForwardGapPage((_message(77, 11),), complete=True)])
        adapters[kind] = DeltaGapFillDemandAdapter(
            DeltaSyncWorker(port, conn, asyncio.Event(), writer=writer), account_id=123
        )
    else:
        service._deps = replace(service._deps, writer=writer)
        refresh = service.refresh_coordinator
        assert refresh is not None
        adapters[kind] = EntityProfileDemandAdapter(refresh)
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock(1000), observer=observer)
    selected = adapters[kind].status(1000)
    assert selected is not None and selected.selected is not None
    try:
        await coordinator._execute_slice(kind)
    finally:
        await sink.aclose()
        await service.shutdown()
        await writer.aclose()
        conn.close()
    with closing(sqlite3.connect(path)) as reopened:
        row = cast(
            tuple[str, str] | None,
            reopened.execute(
                "SELECT reason_code,payload_json FROM runtime_observations WHERE kind='telegram.demand' AND outcome='slice_receipt'"
            ).fetchone(),
        )
        assert row is not None
        payload = cast(dict[str, object], json.loads(row[1]))
        assert row[0] in {"progressed", "terminal"}
        assert (payload["work_ref"], payload["selected_ref"]) == work_references(selected.selected)
        assert payload["committed_ref"] != payload["selected_ref"]
        if kind is DemandKind.DELTA_GAP_FILL:
            assert reopened.execute(
                "SELECT count(*) FROM messages WHERE dialog_id=77 AND message_id=11"
            ).fetchone() == (1,)
        else:
            assert reopened.execute(
                "SELECT status FROM entity_detail_sections WHERE entity_id=42 AND section='full_profile'"
            ).fetchone() == ("fresh",)


@pytest.mark.parametrize("outcome_kind", list(SliceOutcomeKind))
@pytest.mark.parametrize("actual_attempt", [False, True])
async def test_canonical_progress_requires_accepted_commit_after_actual_acquisition(
    outcome_kind: SliceOutcomeKind, actual_attempt: bool
) -> None:
    kind = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.outcome_kind = outcome_kind
    progress: list[str] = []
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock())
    coordinator.bind_canonical_progress(lambda: progress.append("accepted"))

    async def acquire() -> None:
        if actual_attempt:
            adapter.run_calls[-1].debit()

    adapter.on_run = acquire
    await coordinator._execute_slice(kind)
    accepted = actual_attempt and outcome_kind in {SliceOutcomeKind.PROGRESSED, SliceOutcomeKind.TERMINAL}
    assert progress == (["accepted"] if accepted else [])


def test_startup_uses_explicit_order_and_full_authoritative_scan() -> None:
    adapters = _adapters(
        {
            DemandKind.SCHEDULED_DISCOVERY: DemandStatus(release_at=0),
            DemandKind.ENTITY_PROFILE_REFRESH: DemandStatus(release_at=0),
            DemandKind.DELTA_GAP_FILL: DemandStatus(release_at=0),
        }
    )
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock())

    assert coordinator.ready_kinds == (
        DemandKind.ENTITY_PROFILE_REFRESH,
        DemandKind.DELTA_GAP_FILL,
        DemandKind.SCHEDULED_DISCOVERY,
    )
    assert all(adapter.status_calls == [100.0] for adapter in adapters.values())


def test_offer_coalesces_without_scanning_adapters() -> None:
    clock = _Clock()
    adapters = _adapters()
    coordinator = TelegramDemandCoordinator(adapters, clock=clock)
    target = DemandKind.SCHEDULED_REPAIR
    adapters[target].current_status = DemandStatus(release_at=100)

    assert coordinator.offer(target) is True
    assert [coordinator.offer(target) for _ in range(1_000)] == [False] * 1_000
    assert coordinator.offered_kinds == frozenset({target})
    assert all(len(adapter.status_calls) == 1 for adapter in adapters.values())


@pytest.mark.asyncio
async def test_offer_wakes_pump_to_scan_and_run_new_state() -> None:
    target = DURABLE_DEMAND_ORDER[0]
    shutdown = asyncio.Event()
    adapters = _adapters()
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())

    async def finish() -> None:
        adapters[target].current_status = None
        shutdown.set()

    adapters[target].on_run = finish
    task = asyncio.create_task(coordinator.run())
    await asyncio.sleep(0)
    adapters[target].current_status = DemandStatus(release_at=100)
    calls_before_offer = len(adapters[target].status_calls)
    assert coordinator.offer(target)
    assert len(adapters[target].status_calls) == calls_before_offer
    await task

    assert len(adapters[target].run_calls) == 1
    assert len(adapters[target].status_calls) > calls_before_offer


@pytest.mark.asyncio
async def test_scan_preserves_fifo_positions_and_tail_rotates_after_slice() -> None:
    clock = _Clock()
    shutdown = asyncio.Event()
    first = DemandKind.ENTITY_PROFILE_REFRESH
    second = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({first: DemandStatus(0), second: DemandStatus(0)})
    coordinator = TelegramDemandCoordinator(adapters, clock=clock)

    async def run_first() -> None:
        adapters[first].current_status = DemandStatus(0)
        shutdown.set()

    adapters[first].on_run = run_first
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=clock)
    assert coordinator.ready_kinds == (first, second)
    await coordinator.run()
    assert len(adapters[second].run_calls) == 1


@pytest.mark.asyncio
async def test_run_executes_one_slice_with_contract_budget_and_stops_cleanly() -> None:
    shutdown = asyncio.Event()
    target = DURABLE_DEMAND_ORDER[0]
    adapters = _adapters({target: DemandStatus(0)})

    async def finish() -> None:
        adapters[target].current_status = None
        shutdown.set()

    adapters[target].on_run = finish
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())
    await coordinator.run()

    assert coordinator.state is CoordinatorState.STOPPED
    assert len(adapters[target].run_calls) == 1
    assert adapters[target].run_calls[0].limit == TELEGRAM_DEMAND_CONTRACTS[target].max_rpc_attempts_per_slice


@pytest.mark.asyncio
async def test_run_yields_to_protocol_task_between_synchronous_slices() -> None:
    target = DURABLE_DEMAND_ORDER[0]
    adapters = _adapters({target: DemandStatus(0)})
    shutdown = asyncio.Event()
    first_slice_done = asyncio.Event()
    protocol_progress = asyncio.Event()
    slice_count = 0
    protocol_progress_at_second_slice = False

    async def local_slice() -> None:
        nonlocal slice_count, protocol_progress_at_second_slice
        slice_count += 1
        if slice_count == 1:
            first_slice_done.set()
        else:
            protocol_progress_at_second_slice = protocol_progress.is_set()
            adapters[target].current_status = None
            shutdown.set()

    async def protocol_task() -> None:
        await first_slice_done.wait()
        protocol_progress.set()

    adapters[target].on_run = local_slice
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())
    protocol = asyncio.create_task(protocol_task())

    await coordinator.run()
    await protocol

    assert protocol_progress_at_second_slice


@pytest.mark.asyncio
async def test_single_flight_holds_during_active_slice_and_offer_wakes_waiter() -> None:
    shutdown = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    first = DURABLE_DEMAND_ORDER[0]
    second = DURABLE_DEMAND_ORDER[1]
    adapters = _adapters({first: DemandStatus(0), second: DemandStatus(0)})

    async def block() -> None:
        started.set()
        await release.wait()
        adapters[first].current_status = None
        adapters[second].current_status = None

    adapters[first].on_run = block
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())
    task = asyncio.create_task(coordinator.run())
    await started.wait()
    assert coordinator.offer(second) is False
    release.set()
    shutdown.set()
    await task
    assert sum(len(adapter.run_calls) for adapter in adapters.values()) == 1


async def test_unexpected_failure_is_retried_with_backoff_and_logged_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kind = DemandKind.FULL_SYNC_PAGE
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0)})
    adapter = adapters[kind]
    adapter.run_error = ValueError("private failure text")
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock)

    for attempt, delay in enumerate((30, 60, 120), start=1):
        assert kind in coordinator.scan()
        await coordinator._execute_slice(kind)
        coordinator._active_kind = None
        snapshot = coordinator.inspect_work(adapter.selected)
        assert (snapshot["reason"], snapshot["retry_after_seconds"]) == ("unclassified_failure", delay)
        clock.value += delay - 1
        assert kind not in coordinator.scan()
        clock.value += 1
        assert len(adapter.run_calls) == attempt

    assert "error_type=ValueError" in caplog.text and "run_slice" in caplog.text
    assert "private failure text" not in caplog.text

    adapter.run_error = None
    coordinator.scan()
    await coordinator._execute_slice(kind)
    assert adapter.selected not in coordinator._transient_stages


@pytest.mark.asyncio
async def test_unexpected_failure_does_not_block_other_kind() -> None:
    shutdown = asyncio.Event()
    first, second = DURABLE_DEMAND_ORDER[:2]
    adapters = _adapters({first: DemandStatus(0), second: DemandStatus(0)})
    adapters[first].run_error = RuntimeError("domain failure")

    async def second_done() -> None:
        adapters[second].current_status = None
        shutdown.set()

    adapters[second].on_run = second_done
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock(), safety_scan_seconds=10)
    await coordinator.run()

    assert len(adapters[first].run_calls) == 1
    assert len(adapters[second].run_calls) == 1


@pytest.mark.asyncio
async def test_sqlite_failure_reports_code_without_exception_text(caplog: pytest.LogCaptureFixture) -> None:
    target = DemandKind.BACKFILL_HYDRATION_BATCH
    adapters = _adapters({target: DemandStatus(0)})
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("SELECT * FROM private_failure_context")
    except sqlite3.OperationalError as exc:
        adapters[target].run_error = exc
    finally:
        conn.close()
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock())
    await coordinator._execute_slice(target)
    assert "sqlite_errorcode=1 sqlite_errorname=SQLITE_ERROR" in caplog.text
    assert "private_failure_context" not in caplog.text


@pytest.mark.asyncio
async def test_attempt_budget_exhaustion_defers_exact_revision() -> None:
    clock = _Clock()
    target = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({target: DemandStatus(0)})
    adapters[target].run_error = RpcAttemptBudgetExhaustedError("slice attempt budget exhausted")
    observations: list[dict[str, object]] = []

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=clock,
        safety_scan_seconds=10,
        observer=lambda **fields: observations.append(fields),
    )
    await coordinator._execute_slice(target)
    coordinator._active_kind = None
    coordinator.scan(now=clock.value)

    assert coordinator.ready_kinds == ()
    assert observations[-1]["outcome"] == "deferred"
    assert observations[-1]["reason"] == "attempt_budget_exhausted"

    clock.value += 10
    coordinator.scan(now=clock.value)
    assert coordinator.ready_kinds == ()


@pytest.mark.asyncio
async def test_five_same_kind_no_progress_revisions_rotate_without_retrying_one() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapter = _Adapter(target, DemandStatus(0))
    adapter.selections = [WorkRevision(WorkKey(target, 7, f"peer-{index}"), "r1") for index in range(5)]
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapters = _adapters()
    adapters[target] = adapter
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock())

    for _ in range(5):
        coordinator.scan()
        assert coordinator.ready_kinds == (target,)
        await coordinator._execute_slice(target)
        coordinator._active_kind = None

    coordinator.scan()
    assert len(adapter.run_calls) == 5
    assert len({budget.selected for budget in adapter.run_calls}) == 5
    assert coordinator.ready_kinds == ()


def test_method_recovery_hold_skips_to_sibling_revision_of_same_kind() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapter = _Adapter(target, DemandStatus(0))
    first = WorkRevision(WorkKey(target, 9, "messages.getHistory"), "r1")
    second = WorkRevision(WorkKey(target, 9, "messages.getDialogs"), "r1")
    adapter.selections = [first, second]
    adapter.request_methods = {first: "messages.getHistory", second: "messages.getDialogs"}
    adapters = _adapters()
    adapters[target] = adapter
    recovery_held = True
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(),
        rpc_eligibility=lambda method: (
            TelegramRpcMethodRecoveryPending(method, "g1")
            if recovery_held and method == "messages.getHistory"
            else None
        ),
    )

    coordinator.scan()
    assert coordinator.ready_kinds == (target,), (
        coordinator._excluded,
        coordinator._eligibility_waits,
        coordinator.statuses,
    )
    assert coordinator.statuses[target].selected == second
    recovery_held = False
    coordinator.eligibility_changed("messages.getHistory")
    coordinator.scan()
    assert coordinator.statuses[target].selected == first


def test_finite_gate_deadline_remains_wait_boundary_after_owner_has_no_candidate() -> None:
    target = DemandKind.DELTA_GAP_FILL
    selected = WorkRevision(WorkKey(target, 4, "peer"), "r1")
    adapter = _Adapter(target, DemandStatus(0))
    adapter.selections = [selected]
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapters = _adapters()
    adapters[target] = adapter
    monotonic = _Clock(10.0)
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(100.0),
        monotonic_clock=monotonic,
        safety_scan_seconds=60,
        rpc_eligibility=lambda _method: TelegramRpcAdmissionDeferred(
            12, method_key="messages.getHistory", generation="g1", eligible_at=22.0, reason="server"
        ),
    )

    assert coordinator.ready_kinds == ()
    assert target not in coordinator.statuses
    assert selected in coordinator._excluded
    assert coordinator._wait_delay(100.0) == 12.0


@pytest.mark.asyncio
async def test_global_floor_does_not_create_invocation_until_first_execution() -> None:
    target = DemandKind.DELTA_GAP_FILL
    selected = WorkRevision(WorkKey(target, 5, "peer"), "r1")
    adapter = _Adapter(target, DemandStatus(0))
    adapter.selections = [selected]
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapters = _adapters()
    adapters[target] = adapter
    monotonic = _Clock(30.0)
    held = True
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(100.0),
        monotonic_clock=monotonic,
        rpc_eligibility=lambda _method: (
            TelegramRpcAdmissionDeferred(7, eligible_at=37.0, reason="server") if held else None
        ),
    )

    assert coordinator.ready_kinds == ()
    assert coordinator._invocations == {}
    assert coordinator._wait_delay(100.0) == 7.0
    monotonic.value = 37.0
    held = False
    coordinator.scan()
    assert coordinator.ready_kinds == (target,)
    await coordinator._execute_slice(target)
    assert adapter.run_calls[0].selected == selected
    assert adapter.run_calls[0].attempts == 0
    selected_deadline = coordinator._invocations[selected].deadline
    assert selected_deadline is not None and selected_deadline > monotonic.value


@pytest.mark.asyncio
async def test_throttle_catch_uses_current_gate_method_deferral() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapter = _Adapter(target, DemandStatus(0, request_method="advisory.method"))
    adapter.actual_method = "messages.getHistory"
    adapter.run_error = TelegramRpcThrottled(1)
    adapters = _adapters()
    adapters[target] = adapter
    attempted = False
    prepared: list[tuple[RpcAttemptBudget, str | None]] = []

    def eligibility(
        method: str | None,
    ) -> TelegramRpcThrottled | TelegramRpcMethodRecoveryPending | None:
        if not attempted:
            return None
        return TelegramRpcAdmissionDeferred(9, method_key=method, generation="g2", eligible_at=109.0, reason="server")

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(100),
        monotonic_clock=_Clock(100),
        rpc_eligibility=eligibility,
        prepare_durable_retry=lambda budget, method: prepared.append((budget, method)) or RpcRetryAuthorization(200),
    )
    attempted = True
    await coordinator._execute_slice(target)
    selected = adapter.run_calls[0].selected
    assert selected is not None
    assert prepared == [(adapter.run_calls[0], "messages.getHistory")]
    assert coordinator._revision_methods[selected] == "messages.getHistory"
    assert coordinator._eligibility_waits[selected] == 109.0


@pytest.mark.asyncio
async def test_exception_method_overrides_advisory_method_before_first_send() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapter = _Adapter(target, DemandStatus(0, request_method="advisory.method"))
    adapter.run_error = TelegramRpcAdmissionDeferred(
        4, method_key="messages.getHistory", generation="g3", eligible_at=104.0, reason="server"
    )
    adapters = _adapters()
    adapters[target] = adapter
    gate_methods: list[str | None] = []
    prepared_methods: list[str | None] = []

    def eligibility(method: str | None) -> TelegramRpcThrottled | TelegramRpcMethodRecoveryPending | None:
        gate_methods.append(method)
        return None

    def prepare(_budget: RpcAttemptBudget, method: str | None) -> RpcRetryAuthorization:
        prepared_methods.append(method)
        return RpcRetryAuthorization(time.monotonic() + 60)

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(100),
        rpc_eligibility=eligibility,
        prepare_durable_retry=prepare,
    )
    await coordinator._execute_slice(target)
    selected = adapter.run_calls[0].selected
    assert selected is not None
    assert adapter.run_calls[0].last_method is None
    assert coordinator._revision_methods[selected] == "messages.getHistory"
    assert prepared_methods == ["messages.getHistory"]

    coordinator.eligibility_changed("advisory.method")
    assert selected in coordinator._excluded
    coordinator.eligibility_changed("messages.getHistory")
    assert selected not in coordinator._excluded
    adapter.run_error = None
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapter.run_calls[0].attempts = adapter.run_calls[0].limit
    coordinator.scan()
    assert gate_methods[-1] == "messages.getHistory"
    await coordinator._execute_slice(target)
    assert prepared_methods[-1] == "messages.getHistory"


@pytest.mark.asyncio
async def test_revision_keeps_budget_and_deadline_until_committed_progress() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({target: DemandStatus(0)})
    adapters[target].outcome_kind = SliceOutcomeKind.NO_PROGRESS
    monotonic = _Clock(50.0)
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock(), monotonic_clock=monotonic)
    coordinator.scan()
    await coordinator._execute_slice(target)
    selected, invocation = next(iter(coordinator._invocations.items()))
    first_budget = invocation.budget
    first_deadline = invocation.deadline
    assert first_deadline is not None
    assert selected == first_budget.selected

    monotonic.value += 1
    adapters[target].selections = [WorkRevision(selected.key, "r2")]
    adapters[target].current_status = DemandStatus(0)
    coordinator.scan()
    await coordinator._execute_slice(target)
    second_budget = adapters[target].run_calls[1]
    assert second_budget.selected is not None
    assert second_budget is not first_budget
    assert second_budget.selected == WorkRevision(selected.key, "r2")
    second_deadline = coordinator._invocations[second_budget.selected].deadline
    assert second_deadline is not None and second_deadline > first_deadline


@pytest.mark.asyncio
async def test_gate_candidate_reentry_reuses_budget_and_renews_deadline() -> None:
    target = DemandKind.DELTA_GAP_FILL
    adapters = _adapters({target: DemandStatus(0, request_method="messages.getHistory")})
    adapters[target].run_error = TelegramRpcAdmissionDeferred(
        2, method_key="messages.getHistory", generation="g1", eligible_at=52.0, reason="server"
    )
    monotonic = _Clock(50.0)
    wall = _Clock(100.0)
    gate_held = False
    prepared: list[tuple[RpcAttemptBudget, str | None]] = []

    authorization = RpcRetryAuthorization(52 + TELEGRAM_DEMAND_CONTRACTS[target].admission_timeout_seconds)

    def prepare(budget: RpcAttemptBudget, method: str | None) -> RpcRetryAuthorization | None:
        prepared.append((budget, method))
        return authorization if monotonic.value >= 52 else None

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=wall,
        monotonic_clock=monotonic,
        prepare_durable_retry=prepare,
        rpc_eligibility=lambda method: (
            TelegramRpcAdmissionDeferred(2, method_key=method, generation="g1", eligible_at=52.0, reason="server")
            if gate_held and monotonic.value < 52.0
            else None
        ),
    )
    gate_held = True
    await coordinator._execute_slice(target)
    coordinator._active_kind = None
    wall.value = 10_000.0
    coordinator.scan()
    assert coordinator.ready_kinds == ()
    wall.value = 100.0
    selected, invocation = next(iter(coordinator._invocations.items()))
    budget = invocation.budget
    original_deadline = invocation.deadline
    assert original_deadline is not None
    budget.attempts = budget.limit
    assert prepared == [(budget, "messages.getHistory")]

    monotonic.value = 52.0
    coordinator.scan()
    assert coordinator.ready_kinds == (target,), (
        coordinator._excluded,
        coordinator._eligibility_waits,
        coordinator.statuses,
    )
    assert prepared[-1] == (budget, "messages.getHistory")
    assert selected not in coordinator._excluded
    await coordinator._execute_slice(target)
    assert adapters[target].run_calls == [budget, budget]
    assert invocation.deadline is not None and invocation.deadline > original_deadline


@pytest.mark.asyncio
async def test_cancellation_propagates_from_active_slice() -> None:
    started = asyncio.Event()
    target = DURABLE_DEMAND_ORDER[0]
    adapters = _adapters({target: DemandStatus(0)})

    async def block() -> None:
        started.set()
        await asyncio.Future()

    adapters[target].on_run = block
    coordinator = TelegramDemandCoordinator(adapters, asyncio.Event(), clock=_Clock())
    task = asyncio.create_task(coordinator.run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.state is CoordinatorState.STOPPED


@pytest.mark.asyncio
async def test_closed_admission_propagates_until_shutdown_then_exits() -> None:
    target = DURABLE_DEMAND_ORDER[0]
    adapters = _adapters({target: DemandStatus(0)})
    scope = TelegramRpcScope(
        TelegramRpcSource.FACT_HYDRATION_LIVE,
        RPC_SOURCE_SERVICE_CLASS[TelegramRpcSource.FACT_HYDRATION_LIVE],
        None,
        None,
    )
    closed = RpcAdmissionClosedError(scope, "scheduler closed")
    adapters[target].run_error = closed
    shutdown = asyncio.Event()
    reasons: list[str] = []

    def request_shutdown() -> None:
        reasons.append("rpc_admission_closed")
        shutdown.set()

    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock(), request_shutdown=request_shutdown)

    with pytest.raises(RpcAdmissionClosedError):
        await coordinator.run()
    assert coordinator.state is CoordinatorState.STOPPED
    assert reasons == ["rpc_admission_closed"]
    assert shutdown.is_set()

    shutdown = asyncio.Event()
    adapters = _adapters({target: DemandStatus(0)})
    adapters[target].run_error = RpcAdmissionClosedError(scope, "scheduler closed")
    shutdown.set()
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())
    await coordinator.run()
    assert not adapters[target].run_calls


def test_status_failure_isolated_until_safety_scan() -> None:
    class Failing(_Adapter):
        def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
            self.status_calls.append(now)
            raise RuntimeError("status unavailable")

    adapters = _adapters({DURABLE_DEMAND_ORDER[1]: DemandStatus(0)})
    failing = Failing(DURABLE_DEMAND_ORDER[0])
    adapters[DURABLE_DEMAND_ORDER[0]] = failing
    coordinator = TelegramDemandCoordinator(adapters, clock=_Clock(), safety_scan_seconds=10)

    assert coordinator.ready_kinds == (DURABLE_DEMAND_ORDER[1],)
    coordinator.scan(now=105)
    assert failing.status_calls == [100.0]
    assert coordinator.ready_kinds == (DURABLE_DEMAND_ORDER[1],)
    coordinator.scan(now=110)
    assert failing.status_calls == [100.0, 110.0]


def test_validation_requires_exact_twenty_adapters() -> None:
    adapters = _adapters()
    adapters.pop(DURABLE_DEMAND_ORDER[0])
    with pytest.raises(RuntimeError, match="coverage mismatch"):
        validate_durable_adapters(adapters)


@pytest.mark.asyncio
async def test_recoverable_transport_outcomes_do_not_kill_siblings() -> None:
    first, second = DURABLE_DEMAND_ORDER[:2]
    shutdown = asyncio.Event()
    adapters = _adapters({first: DemandStatus(0), second: DemandStatus(0)})
    adapters[first].run_error = TelegramRpcAdmissionDeferred(2)

    async def stop_after_first() -> None:
        shutdown.set()

    adapters[first].on_run = stop_after_first
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())

    await coordinator.run()
    assert coordinator.ready_kinds == (second,)

    second_shutdown = asyncio.Event()
    second_adapters = _adapters({second: DemandStatus(0)})
    second_adapters[second].run_error = TelegramRpcThrottled(2)

    async def stop_after_second() -> None:
        second_shutdown.set()

    second_adapters[second].on_run = stop_after_second
    coordinator = TelegramDemandCoordinator(second_adapters, second_shutdown, clock=_Clock())
    await coordinator.run()
    assert coordinator.next_release_at is None


@pytest.mark.asyncio
async def test_account_hold_keeps_coordinator_running_until_shutdown() -> None:
    first, second = DURABLE_DEMAND_ORDER[:2]
    shutdown = asyncio.Event()
    adapters = _adapters({first: DemandStatus(0), second: DemandStatus(0)})
    coordinator = TelegramDemandCoordinator(
        adapters,
        shutdown,
        clock=_Clock(),
        rpc_eligibility=lambda _method: TelegramRpcThrottled(latched=True),
    )
    task = asyncio.create_task(coordinator.run())
    await asyncio.sleep(0)
    assert coordinator.state is CoordinatorState.RUNNING
    assert adapters[first].run_calls == []
    assert adapters[second].run_calls == []
    shutdown.set()
    await task
    assert coordinator.state is CoordinatorState.STOPPED


@pytest.mark.asyncio
async def test_linked_chat_wait_does_not_block_finite_scheduled_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    clock = _Clock(float(now))
    monkeypatch.setattr(time, "time", clock)
    conn, client, discovery = _discovery_with_link_wait(now)
    adapters: dict[DemandKind, object] = dict(_adapters())
    adapters[DemandKind.SCHEDULED_DISCOVERY] = discovery
    coordinator = TelegramDemandCoordinator(cast(Mapping[DemandKind, DurableDemandAdapter], adapters), clock=clock)
    try:
        # The finite seed and accessible peer progress while the lost peer stays blocked.
        for _ in range(2):
            coordinator.scan()
            assert coordinator.ready_kinds == (DemandKind.SCHEDULED_DISCOVERY,)
            await coordinator._execute_slice(DemandKind.SCHEDULED_DISCOVERY)
            coordinator._active_kind = None
        assert len(client.requests) == 1
        assert conn.execute(
            "SELECT dialog_id,coverage_state,discovery_due_at FROM scheduled_reconciliation_state ORDER BY dialog_id"
        ).fetchall() == [
            (-1_000_000_000_900, "unknown", now),
            (42, "complete", None),
        ]
        assert conn.execute("SELECT retry_at FROM linked_chat_fact_state").fetchone() == (now + 86_400,)
        for _ in range(20):
            coordinator.scan()
            assert coordinator.ready_kinds == ()
        assert len(client.requests) == 1
    finally:
        conn.close()


class _CoordinatorScheduledClient:
    def __init__(self) -> None:
        self.requests: list[object] = []

    async def get_input_entity(self, _dialog_id: int, /) -> object:
        return object()

    async def get_entity(self, _dialog_id: int) -> object:
        return object()

    async def __call__(self, _request: object, **_kwargs: object) -> object:
        self.requests.append(_request)
        return types.messages.Messages(messages=[], topics=[], chats=[], users=[])


def _discovery_with_link_wait(
    now: int,
) -> tuple[sqlite3.Connection, _CoordinatorScheduledClient, ScheduledDiscoveryDemandAdapter]:
    conn = sqlite3.connect(":memory:")
    _apply_migrations(conn)
    channel_id = -1_000_000_000_900
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES(?,'channel')", (channel_id,))
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES(?,'access_lost')", (channel_id,))
    conn.execute(
        "INSERT INTO linked_chat_fact_state(channel_id,generation,pending_generation,requested_at,retry_at) "
        "VALUES (?,0,0,?,?)",
        (channel_id, now, now + 86_400),
    )
    conn.execute(
        "INSERT INTO scheduled_reconciliation_state(dialog_id,repair_due_at,discovery_due_at,updated_at) "
        "VALUES (42,NULL,?,?)",
        (now, now),
    )
    conn.commit()
    client = _CoordinatorScheduledClient()
    reconciler = ScheduledMessageReconciler(
        client,
        conn,
        asyncio.Event(),
        policy=ScheduledReconciliationPolicy(activity_rpc_timeout_seconds=1),
        writer=inline_writer(conn),
    )
    reconciler.bind_account_id(42)
    return conn, client, ScheduledDiscoveryDemandAdapter(reconciler, account_id=42)


@pytest.mark.asyncio
async def test_admission_deadline_does_not_cancel_local_callback_before_sibling_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    import mcp_telegram.telegram_demand_coordinator as module

    target, sibling = DURABLE_DEMAND_ORDER[:2]
    adapters = _adapters({target: DemandStatus(0), sibling: DemandStatus(0)})
    contract = module.demand_contract
    monkeypatch.setattr(
        module,
        "demand_contract",
        lambda kind: replace(
            contract(kind),
            admission_timeout_seconds=0.005,
        ),
    )
    completed = asyncio.Event()
    shutdown = asyncio.Event()

    async def slow_slice() -> None:
        await asyncio.sleep(0.05)
        completed.set()

    async def sibling_slice() -> None:
        shutdown.set()

    adapters[target].on_run = slow_slice
    adapters[target].outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapters[sibling].on_run = sibling_slice
    coordinator = TelegramDemandCoordinator(adapters, shutdown, clock=_Clock())
    await asyncio.wait_for(coordinator.run(), 0.5)
    assert completed.is_set()
    assert len(adapters[target].run_calls) == 1
    assert len(adapters[sibling].run_calls) == 1
    assert coordinator.state is CoordinatorState.STOPPED


@pytest.mark.asyncio
async def test_typed_next_method_survives_older_physical_method_until_a_new_send() -> None:
    target = DemandKind.HOT_ACTIVITY_PAGE
    adapters = _adapters({target: DemandStatus(0, request_method="advisory.A")})
    adapter = adapters[target]
    adapter.actual_method = "physical.A"
    adapter.run_error = TelegramRpcAdmissionDeferred(
        120, method_key="blocked.B", generation="g1", eligible_at=170, reason="method"
    )
    mono = _Clock(50)
    prepared: list[str | None] = []
    checked: list[str | None] = []

    def prepare(_budget: RpcAttemptBudget, method: str | None) -> RpcRetryAuthorization | None:
        prepared.append(method)
        return RpcRetryAuthorization(230) if method == "blocked.B" and mono.value >= 170 else None

    def eligibility(method: str | None) -> None:
        checked.append(method)

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(),
        monotonic_clock=mono,
        rpc_eligibility=eligibility,
        prepare_durable_retry=prepare,
    )
    await coordinator._execute_slice(target)
    coordinator._active_kind = None
    mono.value = 170
    coordinator.scan()
    assert checked[-1] == "blocked.B"
    adapter.run_error = None
    adapter.outcome_kind = SliceOutcomeKind.NO_PROGRESS
    adapter.actual_method = "physical.C"

    async def sent_new_method() -> None:
        adapter.run_calls[-1].debit()

    adapter.on_run = sent_new_method
    await coordinator._execute_slice(target)
    assert prepared == ["blocked.B", "blocked.B"]
    assert len(adapter.run_calls) == 2 and adapter.run_calls[0] is adapter.run_calls[1]
    assert adapter.selected not in coordinator._revision_methods
    coordinator._handle_throttle(target, adapter.run_calls[-1], TelegramRpcThrottled(1))
    assert checked[-1] == "physical.C"


@pytest.mark.asyncio
async def test_restored_method_floor_preserves_untouched_base_without_starting_deadline() -> None:
    target = DemandKind.HOT_ACTIVITY_PAGE
    adapters = _adapters({target: DemandStatus(0, request_method="restored.method")})
    mono = _Clock(50)
    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(),
        monotonic_clock=mono,
        rpc_eligibility=lambda method: (
            TelegramRpcAdmissionDeferred(
                300, method_key=method, generation="restored", eligible_at=350, reason="method"
            )
            if mono.value < 350
            else None
        ),
        prepare_durable_retry=lambda _budget, _method: None,
    )
    selected = adapters[target].selected
    invocation = coordinator._invocations[selected]
    assert invocation.deadline is None and invocation.budget.attempts == 0
    assert not invocation.budget.can_prepare_retry
    mono.value = 350
    coordinator.scan()
    assert coordinator.ready_kinds == (target,)
    await coordinator._execute_slice(target)
    assert len(adapters[target].run_calls) == 1
    assert adapters[target].run_calls[0] is invocation.budget
    assert invocation.deadline is not None and invocation.deadline > mono.value


@pytest.mark.asyncio
@pytest.mark.parametrize("throttled", [False, True])
async def test_renewed_typed_method_wait_survives_no_send_outcome(throttled: bool) -> None:
    target = DemandKind.HOT_ACTIVITY_PAGE
    adapters = _adapters({target: DemandStatus(0, request_method="advisory.A")})
    adapter = adapters[target]
    adapter.actual_method = "physical.A"
    adapter.run_error = TelegramRpcAdmissionDeferred(
        120, method_key="blocked.B", generation="g1", eligible_at=170, reason="method"
    )
    mono = _Clock(50)
    renewed = False

    def eligibility(method: str | None) -> TelegramRpcAdmissionDeferred | None:
        if renewed and method == "blocked.B":
            return TelegramRpcAdmissionDeferred(
                10, method_key=method, generation="g1", eligible_at=180, reason="method"
            )
        return None

    coordinator = TelegramDemandCoordinator(
        adapters,
        clock=_Clock(),
        monotonic_clock=mono,
        rpc_eligibility=eligibility,
        prepare_durable_retry=lambda _budget, method: RpcRetryAuthorization(230) if method == "blocked.B" else None,
    )
    await coordinator._execute_slice(target)
    coordinator._active_kind = None
    mono.value = 170
    coordinator.scan()
    adapter.run_error = TelegramRpcThrottled(10) if throttled else None
    adapter.outcome_kind = SliceOutcomeKind.DEFERRED

    async def renew_hold_without_send() -> None:
        nonlocal renewed
        renewed = True

    adapter.on_run = renew_hold_without_send
    await coordinator._execute_slice(target)
    assert len(adapter.run_calls) == 2
    assert coordinator._revision_methods[adapter.selected] == "blocked.B"
    assert coordinator._eligibility_waits[adapter.selected] == 180


async def test_all_durable_failure_retry_receipts_reopen_from_bounded_sink(  # noqa: PLR0915 - stored receipt contract
    tmp_path: Path,
) -> None:
    from mcp_telegram.sync_transactions import write_transaction

    path = tmp_path / "durable-receipts.db"
    with closing(sqlite3.connect(path)) as schema:
        _apply_migrations(schema)
    writer = await SQLiteWriter.open(path)
    sink = RuntimeObservationSink(path, writer=writer, retention_ttl_seconds=3600, policy=RuntimeObservationConfig())
    observer = RpcAdmissionObservationAggregator(sink, policy=RuntimeObservationConfig(), method_names=frozenset())
    clock = _Clock()
    adapters = _adapters({kind: DemandStatus(0) for kind in DURABLE_DEMAND_ORDER})
    for kind, adapter in adapters.items():
        adapter.selected = WorkRevision(WorkKey(kind, 42, "private.peer.123"), "private.revision.456")
        adapter.selections = [adapter.selected]
        adapter.run_error = TimeoutError("private failure text")
    coordinator = TelegramDemandCoordinator(adapters, clock=clock, monotonic_clock=clock, observer=observer)
    try:
        for kind in DURABLE_DEMAND_ORDER:
            await coordinator._execute_slice(kind)
            coordinator._active_kind = None
        clock.value += 30
        coordinator.scan()
        for kind in DURABLE_DEMAND_ORDER:

            def commit_marker(conn: sqlite3.Connection, selected_kind: DemandKind = kind) -> None:
                with write_transaction(conn):
                    conn.execute("INSERT INTO daemon_state(key,value) VALUES(?,?)", (selected_kind.value, "committed"))

            async def accepted(commit: Callable[[sqlite3.Connection], None] = commit_marker) -> None:
                await writer.run(commit)
                clock.value += 0.125

            adapters[kind].run_error = None
            adapters[kind].on_run = accepted
            await coordinator._execute_slice(kind)
            coordinator._active_kind = None
    finally:
        await sink.aclose()
        await writer.aclose()
    with closing(sqlite3.connect(path)) as reopened:
        rows = cast(
            list[tuple[str, str]],
            reopened.execute(
                "SELECT reason_code,payload_json FROM runtime_observations "
                "WHERE kind='telegram.demand' AND outcome='slice_receipt' ORDER BY id"
            ).fetchall(),
        )
        assert reopened.execute("SELECT COUNT(*) FROM daemon_state WHERE value='committed'").fetchone() == (
            len(DURABLE_DEMAND_ORDER),
        )
    assert len(rows) == len(DURABLE_DEMAND_ORDER) * 2
    for index, kind in enumerate(DURABLE_DEMAND_ORDER):
        failed, committed = rows[index], rows[index + len(DURABLE_DEMAND_ORDER)]
        first, second = (
            cast(dict[str, object], json.loads(failed[1])),
            cast(dict[str, object], json.loads(committed[1])),
        )
        assert failed[0] == "failed" and committed[0] == "progressed"
        assert first["demand_kind"] == second["demand_kind"] == kind.value
        assert first["work_ref"] == second["work_ref"] and first["selected_ref"] == second["selected_ref"]
        assert "committed_ref" not in first and second["committed_ref"] != second["selected_ref"]
        assert first["hold_kind"] == "transient_backoff" and first["retry_not_before_monotonic"] == 130
        assert second["hold_kind"] == "none" and second["duration_ms"] == 125
        assert (
            first["root_attempts"]
            == second["root_attempts"]
            == first["actual_attempts"]
            == second["actual_attempts"]
            == 0
        )
        assert "private.peer" not in failed[1] + committed[1]
        assert "private.revision" not in failed[1] + committed[1]
        assert "private failure" not in failed[1] + committed[1]


async def test_accepted_sqlite_callback_commits_once_after_admission_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from mcp_telegram import telegram_demand_coordinator
    from mcp_telegram.sync_transactions import write_transaction

    path = tmp_path / "accepted-write.db"
    with closing(sqlite3.connect(path)) as schema:
        _apply_migrations(schema)
    writer = await SQLiteWriter.open(path)
    started, release = threading.Event(), threading.Event()
    kind = DemandKind.HOT_ACTIVITY_PAGE
    adapters = _adapters({kind: DemandStatus(0)})
    original_contract = telegram_demand_coordinator.demand_contract
    monkeypatch.setattr(
        telegram_demand_coordinator,
        "demand_contract",
        lambda selected_kind: replace(original_contract(selected_kind), admission_timeout_seconds=0.005),
    )
    commits: list[bool] = []

    def accepted(conn: sqlite3.Connection) -> None:
        with write_transaction(conn):
            conn.execute("INSERT INTO daemon_state(key,value) VALUES('accepted','committed')")
            started.set()
            assert release.wait(2)
        commits.append(True)

    async def persist() -> None:
        await writer.run(accepted)

    adapters[kind].on_run = persist
    coordinator = TelegramDemandCoordinator(adapters)
    task = asyncio.create_task(coordinator._execute_slice(kind))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        await asyncio.sleep(0.02)
        assert not task.done() and commits == []
    finally:
        release.set()
        await task
        await writer.aclose()
    assert commits == [True]
    with closing(sqlite3.connect(path)) as reopened:
        assert reopened.execute("SELECT value FROM daemon_state WHERE key='accepted'").fetchone() == ("committed",)
