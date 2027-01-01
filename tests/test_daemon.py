from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import mcp_telegram.daemon as daemon
from mcp_telegram.auth_scope import TelegramAuthScope
from mcp_telegram.config import (
    AutomaticGroupHistoryConfig,
    RecentHistoryConfig,
    RuntimeObservationConfig,
    SchedulingConfig,
    load_config,
)
from mcp_telegram.daemon import (
    _acquire_startup_identity_before_updates,
    _connect_telegram,
    _ensure_demand_runtime,
    _HistorySyncRuntime,
    _message_fact_refresh_policy_from_config,
    _monitor_auto_resume,
    _monitor_flood_wait_kill_switch,
    _offer_startup_demands,
    _prime_runtime,
    _run_daemon_lifetime,
    _shutdown_sync_main_context,
    _SyncMainContext,
    _wait_for_startup_identity,
)
from mcp_telegram.daemon_api import DaemonAPIServer, DaemonClientLike
from mcp_telegram.dialog_directory import CanonicalDialogDirectory
from mcp_telegram.entity_profile.contracts import (
    ProjectionOutcome,
    ProjectionStatus,
    TargetKind,
    UserProfileObservation,
    UserReference,
)
from mcp_telegram.feedback_db import SQLiteFeedbackStore, ensure_feedback_schema
from mcp_telegram.feedback_service import FeedbackApplicationService
from mcp_telegram.flood import FloodWaitKillSwitchStatus, TelegramRpcThrottled
from mcp_telegram.peer_access import PeerAccess
from mcp_telegram.rpc_admission_observations import RpcAdmissionObservationAggregator
from mcp_telegram.runtime_observations import RuntimeObservationSink
from mcp_telegram.scheduled_write_fence import ScheduledMutationFence
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.startup_identity import (
    StartupIdentityResult,
    StartupIdentityState,
    StartupIdentityUnavailableError,
)
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.telegram_demand import DemandStatus, RpcAttemptBudget
from mcp_telegram.telegram_demand_coordinator import CoordinatorState, TelegramDemandCoordinator
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from mcp_telegram.telegram_rpc_consumers import DURABLE_DEMAND_ORDER, DemandKind
from mcp_telegram.telegram_rpc_scheduler import (
    RPC_SOURCE_SERVICE_CLASS,
    RpcAdmissionEvent,
    RpcAdmissionEventKind,
    TelegramRpcSource,
)
from tests.daemon_api_policy import make_daemon_api_policy
from tests.helpers import (
    LoudChannelProfilePort,
    LoudChatAvatarHistoryPort,
    LoudGroupProfilePort,
    LoudUserAvatarHistoryPort,
    LoudUserProfilePort,
)
from tests.sqlite_writer_helpers import inline_writer


@pytest.fixture
async def shared_writer(tmp_path: Path) -> AsyncIterator[SQLiteWriter]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    try:
        yield writer
    finally:
        await writer.aclose()


def _ctx(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "background_tasks": set(),
        "shutdown_event": asyncio.Event(),
        "coordinator": None,
        "demand_runtime": None,
        "peer_access": None,
        "peer_access_bound": False,
        "scheduled_mutation_fence": ScheduledMutationFence(),
        "handler_manager": _HandlerStub(),
        "api_server": _ApiStub(),
        "profile_owner": SimpleNamespace(shutdown=AsyncMock()),
        "conn": MagicMock(),
        "writer": SimpleNamespace(run=AsyncMock(return_value=0), aclose=AsyncMock()),
        "client": _ClientStub(),
        "scheduling": SchedulingConfig(),
        "mention_indexer": SimpleNamespace(run=AsyncMock(), profiles=()),
        "user_profile_port": _UserProfilePort(),
        "folder_projection_worker": SimpleNamespace(),
        "fact_hydration_worker": SimpleNamespace(),
        "socket_path": Path("/tmp/mcp-telegram-test.sock"),
        "unix_server": None,
        "feedback_owner": SimpleNamespace(aclose=AsyncMock()),
        "rpc_admission_observer": None,
        "rpc_observation_sink": None,
        "session_lease": None,
    }
    values.update(overrides)
    request = daemon.daemon_shutdown.ShutdownRequest()
    request.event = cast(asyncio.Event, values["shutdown_event"])
    values["shutdown_request"] = request
    return SimpleNamespace(**values)


def _typed_ctx(**overrides: object) -> _SyncMainContext:
    return cast(_SyncMainContext, _ctx(**overrides))


def test_message_fact_policy_uses_resolved_scheduling_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[state]\ndir = "/state"\n\n[telegram_rpc]\ntransport_contract_version = 1\n', encoding="utf-8"
    )
    config = load_config(config_path)
    monkeypatch.setenv("REACTION_DETAIL_MAX_PAGES_PER_CYCLE", "2")

    policy = _message_fact_refresh_policy_from_config(config)

    assert policy.reaction_detail_max_pages_per_cycle == 2


class _CoordinatorStub:
    def __init__(self) -> None:
        self.offered: list[DemandKind] = []
        self.shutdown_calls = 0
        self.settled_calls = 0

    def retained_transport_settled(self) -> None:
        self.settled_calls += 1

    def offer(self, kind: DemandKind) -> bool:
        self.offered.append(kind)
        return True

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _HandlerStub:
    def __init__(self) -> None:
        self.self_ids: list[int] = []
        self.refresh_calls = 0

    def set_self_id(self, value: int) -> None:
        self.self_ids.append(value)

    async def refresh_synced_dialogs(self) -> None:
        self.refresh_calls += 1

    def unregister(self) -> None:
        return


class _ApiStub:
    def __init__(self) -> None:
        self.self_id = 1
        self.self_profile: dict[str, object] | None = None
        self.startup_detail = ""
        self._ready = False
        self._client = object()

    async def shutdown(self) -> None:
        return

    async def _publish_auth_scope(self, _scope: object) -> None:
        return


class _ClientStub:
    def set_scheduled_continuity_recovery(self, _callback: object) -> None:
        pass

    def account_safety_status(self) -> dict[str, object] | None:
        return None

    def retained_auth_scope(self) -> TelegramAuthScope | None:
        return None

    async def prepare_startup_safety(self) -> None:
        pass

    async def verify_startup_account(self, account_id: int) -> None:
        del account_id

    async def fail_startup_recovery(self) -> None:
        pass

    async def maintain_auto_resume(self) -> bool:
        return False

    def automatic_trial_active(self) -> bool:
        return False

    async def finish_startup_auto_resume(self) -> None:
        pass

    def note_canonical_progress(self) -> None:
        pass

    async def authorize_account_recovery(self, expected_generation: str, acknowledged: bool) -> None:
        del expected_generation, acknowledged
        raise ValueError("test recovery is unavailable")

    def close_update_delivery(self) -> None:
        pass

    def __init__(self) -> None:
        self.disconnect_calls = 0
        self.close_scheduler_calls = 0
        self.observer_detached = False
        self.request_observer_detached = False
        self.flood_event_observer_detached = False
        self.stages: list[str] = []

    def is_connected(self) -> bool:
        return True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.stages.append("disconnect")

    async def close_rpc_scheduler(self) -> None:
        self.close_scheduler_calls += 1

    def set_rpc_admission_observer(self, observer: object | None) -> None:
        self.observer_detached = observer is None

    def set_message_delivery_observer(self, observer: object | None) -> None:
        pass

    def message_delivery_snapshot(self, channel_id: int | None = None) -> dict[str, object]:
        return {"observed_at_ms": 0, "account": {}}

    def set_rpc_request_observer(self, observer: object | None) -> None:
        self.request_observer_detached = observer is None

    def rpc_observation_methods(self) -> frozenset[str]:
        return frozenset()

    def set_flood_event_observer(self, observer: object | None) -> None:
        self.flood_event_observer_detached = observer is None

    def set_recovery_observer(self, observer: object | None) -> None:
        self.recovery_observer_detached = observer is None

    async def get_me(self) -> object:
        return SimpleNamespace(id=1)


@pytest.mark.parametrize("error", [OSError("offline"), TimeoutError("connect timeout")])
async def test_connection_failure_reports_startup_recovery(error: Exception) -> None:
    failed = AsyncMock()
    client = SimpleNamespace(
        prepare_startup_safety=AsyncMock(),
        connect=AsyncMock(side_effect=error),
        fail_startup_recovery=failed,
        retained_auth_scope=lambda: None,
    )
    shutdown = asyncio.Event()
    task = asyncio.create_task(_connect_telegram(_typed_ctx(client=client, shutdown_event=shutdown)))
    while failed.await_count == 0:
        await asyncio.sleep(0)
    shutdown.set()
    assert not await task
    failed.assert_awaited_once()


@pytest.mark.parametrize("already_stopped", [False, True])
async def test_startup_stop_during_consumption_preserves_receipt_without_connecting(already_stopped: bool) -> None:
    shutdown = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    receipts: list[str] = []

    async def consume() -> None:
        entered.set()
        await release.wait()
        receipts.append("consumed")

    prepare = AsyncMock(side_effect=consume)
    connect = AsyncMock()
    fail = AsyncMock()
    client = SimpleNamespace(prepare_startup_safety=prepare, connect=connect, fail_startup_recovery=fail)
    if already_stopped:
        shutdown.set()
    task = asyncio.create_task(_connect_telegram(_typed_ctx(client=client, shutdown_event=shutdown)))
    if not already_stopped:
        await entered.wait()
        shutdown.set()
        assert not task.done() and receipts == []
        release.set()
    assert await task is False
    assert receipts == ([] if already_stopped else ["consumed"])
    assert prepare.await_count == (0 if already_stopped else 1)
    connect.assert_not_awaited()
    fail.assert_not_awaited()


@pytest.mark.parametrize("stop_during_maintenance", [False, True])
async def test_auto_resume_waits_for_central_owner_before_requesting_shutdown(
    stop_during_maintenance: bool, caplog: pytest.LogCaptureFixture
) -> None:
    shutdown = asyncio.Event()
    entered = asyncio.Event()
    settled = asyncio.Event()

    async def maintain() -> bool:
        entered.set()
        await settled.wait()
        return True

    maintenance = AsyncMock(side_effect=maintain)
    client = SimpleNamespace(maintain_auto_resume=maintenance)
    task = asyncio.create_task(_monitor_auto_resume(_typed_ctx(client=client, shutdown_event=shutdown)))
    await entered.wait()
    assert not task.done() and not shutdown.is_set()
    if stop_during_maintenance:
        shutdown.set()
    with caplog.at_level(logging.INFO, logger="mcp_telegram.daemon"):
        settled.set()
        await task
    assert shutdown.is_set()
    assert ("automatic_sync_resume_restarting" in caplog.messages) is not stop_during_maintenance
    maintenance.assert_awaited_once()


async def test_auto_resume_checks_locally_at_bounded_interval_and_stop_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    shutdown = asyncio.Event()
    maintenance = AsyncMock(return_value=False)
    client = SimpleNamespace(maintain_auto_resume=maintenance)

    async def wait(stop: asyncio.Event, seconds: float) -> bool:
        assert stop is shutdown and seconds == 60
        shutdown.set()
        return True

    monkeypatch.setattr(daemon, "sleep_through_flood", wait)
    await _monitor_auto_resume(_typed_ctx(client=client, shutdown_event=shutdown))
    await _monitor_auto_resume(_typed_ctx(client=client, shutdown_event=shutdown))
    maintenance.assert_awaited_once()


async def test_auto_resume_monitor_reports_wait_and_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_telegram.telegram_rpc_recovery import RecoveryObservationEvent

    shutdown = asyncio.Event()
    observed: list[RecoveryObservationEvent] = []
    client = SimpleNamespace(
        maintain_auto_resume=AsyncMock(side_effect=[False, True]),
        observe_auto_resume=lambda _stage, event, **_kwargs: observed.append(event),
    )

    async def wait(_stop: asyncio.Event, _seconds: float) -> bool:
        return False

    monkeypatch.setattr(daemon, "sleep_through_flood", wait)
    await _monitor_auto_resume(_typed_ctx(client=client, shutdown_event=shutdown))
    assert observed == [
        RecoveryObservationEvent.MONITOR_EVALUATE_START,
        RecoveryObservationEvent.MONITOR_EVALUATE_RETURN,
        RecoveryObservationEvent.MONITOR_SLEEP_START,
        RecoveryObservationEvent.MONITOR_SLEEP_RETURN,
        RecoveryObservationEvent.MONITOR_EVALUATE_START,
        RecoveryObservationEvent.MONITOR_EVALUATE_RETURN,
        RecoveryObservationEvent.MONITOR_RESTART,
    ]


@pytest.mark.asyncio
async def test_admission_blocked_startup_stays_not_ready_until_shutdown() -> None:
    class _BlockedClient(_ClientStub):
        def __init__(self) -> None:
            super().__init__()
            self.connect_calls = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            raise TelegramRpcThrottled(retry_after_seconds=None, latched=True, detail="open-for-test")

    shutdown = asyncio.Event()
    api_server = _ApiStub()
    client = _BlockedClient()
    ctx = _typed_ctx(client=client, api_server=api_server, shutdown_event=shutdown)
    pending = asyncio.create_task(_connect_telegram(ctx))
    await asyncio.sleep(0)
    assert not pending.done()
    assert client.connect_calls == 1
    assert api_server._ready is False
    assert "admission unavailable" in api_server.startup_detail
    shutdown.set()
    assert await pending is False


@pytest.mark.asyncio
async def test_admission_blocked_startup_cancellation_propagates() -> None:
    class _BlockedClient(_ClientStub):
        async def connect(self) -> None:
            raise TelegramRpcThrottled(retry_after_seconds=None, latched=True, detail="open-for-test")

    pending = asyncio.create_task(_connect_telegram(_typed_ctx(client=_BlockedClient())))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_verified_protected_startup_keeps_retained_scope_without_connecting() -> None:
    class Protected(_ClientStub):
        async def prepare_startup_safety(self) -> None:
            raise TelegramRpcThrottled(retry_after_seconds=None, latched=True, detail="retained safety hold")

        def retained_auth_scope(self) -> TelegramAuthScope:
            return TelegramAuthScope(1, 42, 2, 9)

        async def connect(self) -> None:
            pytest.fail("protected startup must not connect")

    shutdown = asyncio.Event()
    api = _ApiStub()
    pending = asyncio.create_task(
        _connect_telegram(_typed_ctx(client=Protected(), api_server=api, shutdown_event=shutdown))
    )
    await asyncio.sleep(0)
    assert api._ready and api.self_id == 42
    shutdown.set()
    assert await pending is False


class _UserProfilePort:
    def __init__(self) -> None:
        self.calls: list[tuple[int, TargetKind]] = []

    async def fetch_user_profile(
        self, user_id: int, target_kind: TargetKind, *, owner_account_id: int | None = None
    ) -> UserProfileObservation:
        self.calls.append((user_id, target_kind))
        full = ProjectionOutcome(ProjectionStatus.USABLE, {}, None, None)
        personal = ProjectionOutcome(ProjectionStatus.ABSENT, {"personal_channel_id": None}, None, None)
        return UserProfileObservation(user_id, target_kind, full, personal)


class _ConnectionStub:
    def __init__(self) -> None:
        self.close_calls = 0

    def execute(self, _sql: str, _parameters: tuple[object, ...] = ()) -> object:
        raise sqlite3.DatabaseError("test connection")

    def close(self) -> None:
        self.close_calls += 1


class _StartupIdentityClient(_ClientStub):
    def __init__(self, account_id: int) -> None:
        super().__init__()
        self._account_id = account_id
        self._verified_scope: TelegramAuthScope | None = None
        self.peer_access: PeerAccess | None = None

    async def verify_startup_account(self, account_id: int) -> None:
        assert account_id == self._account_id
        self._verified_scope = TelegramAuthScope(1, account_id, 2, 9)

    def retained_auth_scope(self) -> TelegramAuthScope | None:
        return self._verified_scope

    def bind_peer_access(self, access: PeerAccess) -> None:
        assert access.scope == self._verified_scope
        self.peer_access = access

    async def get_me(self) -> object:
        return SimpleNamespace(id=self._account_id)

    async def get_input_entity(self, _account_id: int) -> object:
        return object()

    async def __call__(self, _request: object) -> object:
        return SimpleNamespace(full_user=SimpleNamespace(personal_channel_id=None))


async def _unbind_test_peer_access(ctx: _SyncMainContext, writer: SQLiteWriter) -> None:
    if ctx.peer_access is not None and ctx.peer_access_bound:
        await writer.run(ctx.peer_access.unbind)


@pytest.mark.asyncio
async def test_startup_peer_access_rejects_unverified_account(shared_writer: SQLiteWriter) -> None:
    client = _StartupIdentityClient(101)
    ctx = _typed_ctx(client=client, writer=shared_writer)
    with pytest.raises(RuntimeError, match="peer access requires a verified account"):
        await daemon._bind_peer_access(ctx)
    assert ctx.peer_access is None
    assert client.peer_access is None


class _CadenceStub:
    def status(self, _now: float) -> None:
        return None

    async def mark_refreshed(self, _completed_at: float) -> None:
        return


def test_sync_main_has_one_coordinator_task_and_no_retired_launcher() -> None:
    from mcp_telegram import daemon

    source = inspect.getsource(daemon.sync_main)
    composition = inspect.getsource(_ensure_demand_runtime)
    release = inspect.getsource(daemon._release_updates_after_replay)
    assert release.count('name="telegram_demand_coordinator"') == 1
    assert composition.count('name="telegram_demand_coordinator"') == 0
    for retired in (
        "_run_sync_loop",
        "run_activity_sync_loop",
        "run_delta_catch_up_loop",
        "run_access_probe_loop",
        "run_hot_sweep_loop",
        "run_cold_backfill_loop",
        "folder_projection_worker",
        "initialize_read_positions",
    ):
        assert retired not in source


@pytest.mark.parametrize("already_created", [True, False])
def test_ensure_demand_runtime_wires_all_demand_sinks_once(  # noqa: PLR0914
    monkeypatch: pytest.MonkeyPatch, already_created: bool
) -> None:
    from mcp_telegram import daemon

    events: list[str] = []

    class _Bindable:
        def __init__(self, name: str) -> None:
            self.name = name

        def bind_demand_sink(self, sink: object) -> None:
            events.append(f"{self.name}:{sink!r}")

    class _Coordinator:
        def inspect_work(self, _revision: object) -> dict[str, object]:
            return {}

        def run(self) -> object:
            async def _run() -> None:
                return None

            return _run()

        def __repr__(self) -> str:
            return "coordinator"

    coordinator = _Coordinator()
    runtime = SimpleNamespace(
        coordinator=coordinator, scheduled_reconciler=SimpleNamespace(invalidate_continuity=lambda *_: None)
    )
    entity_service = _Bindable("entity")

    class _ApiServer:
        def __init__(self) -> None:
            self.service = entity_service if already_created else None
            self.sink: object | None = None

        def bind_demand_sink(self, sink: object) -> None:
            events.append(f"api:{sink!r}")
            self.sink = sink
            if self.service is not None:
                self.service.bind_demand_sink(sink)

        def bind_profile_job_inspector(self, inspector: object) -> None:
            events.append("inspector:coordinator")

        def _get_entity_info_service(self) -> _Bindable:
            if self.service is None:
                self.service = entity_service
                assert self.sink is not None
                self.service.bind_demand_sink(self.sink)
            return self.service

    api_server = _ApiServer()
    handler = _Bindable("handler")
    owner = _Bindable("draft")
    fact_hydration = _Bindable("fact")
    folder_projection = _Bindable("folder")
    ctx = _typed_ctx(
        api_server=api_server,
        profile_owner=SimpleNamespace(get=api_server._get_entity_info_service),
        handler_manager=handler,
        draft_owner=owner,
        fact_hydration_worker=fact_hydration,
        folder_projection_worker=folder_projection,
    )
    build_calls: list[tuple[object, object, object, object]] = []

    def build_runtime(ctx_arg: object, history: object, directory: object, startup: object) -> object:
        build_calls.append((ctx_arg, history, directory, startup))
        return runtime

    created_tasks: list[dict[str, object]] = []

    def create_task(_ctx: object, coroutine: object, **kwargs: object) -> None:
        cast(Coroutine[object, object, object], coroutine).close()
        created_tasks.append(kwargs)

    monkeypatch.setattr(daemon, "_build_demand_runtime", build_runtime)
    monkeypatch.setattr(daemon, "_create_tracked_task", create_task)
    history = object()
    directory = object()
    startup = object()

    result = _ensure_demand_runtime(
        ctx,
        cast(_HistorySyncRuntime, history),
        cast(CanonicalDialogDirectory, directory),
        cast(StartupIdentityState, startup),
    )

    assert result is runtime
    assert ctx.demand_runtime is runtime
    assert ctx.coordinator is coordinator
    assert len(build_calls) == 1
    assert build_calls[0] == (ctx, history, directory, startup)
    assert events == [
        "api:coordinator",
        *(["entity:coordinator"] if already_created else []),
        "inspector:coordinator",
        "handler:coordinator",
        "draft:coordinator",
        *([] if already_created else ["entity:coordinator"]),
        "fact:coordinator",
        "folder:coordinator",
    ]
    assert created_tasks == []


def test_ensure_demand_runtime_reuses_existing_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = SimpleNamespace(coordinator=object())
    ctx = _typed_ctx(demand_runtime=existing)

    def fail_build(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("existing demand runtime must be reused")

    from mcp_telegram import daemon

    monkeypatch.setattr(daemon, "_build_demand_runtime", fail_build)

    assert (
        _ensure_demand_runtime(
            ctx,
            cast(_HistorySyncRuntime, object()),
            cast(CanonicalDialogDirectory, object()),
            cast(StartupIdentityState, object()),
        )
        is existing
    )


@pytest.mark.parametrize(
    "failure_stage",
    [None, "identity", "identity_cancelled", "identity_reporting_failed", "delivery:replayed", "startup:restored"],
)
async def test_sync_main_wires_draft_owner_recovery_and_always_cleans_up(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str | None,
) -> None:
    from mcp_telegram import daemon

    events: list[str] = []
    writer_connection = object()
    writer_active = False
    shutdown_event = asyncio.Event()

    class _Client:
        def automatic_trial_active(self) -> bool:
            return False

        def set_shutdown_requested(self, stopped: Callable[[], bool]) -> None:
            assert stopped == shutdown_event.is_set
            events.append("stop:bound")

        async def wait_update_delivery_failure(self) -> None:
            await asyncio.Event().wait()

        async def start_update_delivery(self, account_id: int) -> None:
            assert "barrier:open" in events
            assert "catalog:bootstrap" in events
            assert f"owner:bind:{account_id}" in events
            events.append("delivery:replayed")
            if failure_stage == "delivery:replayed":
                raise RuntimeError("synthetic startup failure")

        async def finish_startup_auto_resume(self) -> None:
            events.append("startup:restored")
            if failure_stage == "startup:restored":
                raise RuntimeError("synthetic startup failure")

        async def fail_startup_recovery(self) -> None:
            events.append("startup:failed")
            if failure_stage == "identity_reporting_failed":
                raise OSError("synthetic receipt failure")

    class _Writer:
        async def run(self, operation: Callable[[object], object]) -> object:
            nonlocal writer_active
            events.append("writer:run")
            writer_active = True
            try:
                return operation(writer_connection)
            finally:
                writer_active = False
                events.append("writer:done")

    class _TopicCatalog:
        def __init__(self, connection: object) -> None:
            assert connection is writer_connection
            assert writer_active
            events.append("catalog:init")

        def bootstrap(self) -> None:
            assert writer_active
            events.append("catalog:bootstrap")

    class _Barrier:
        def __init__(self, *, closed: bool) -> None:
            events.append(f"barrier:{closed}")

        def open(self) -> None:
            events.append("barrier:open")

    class _Owner:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            events.append("owner:init")

        def register(self) -> None:
            events.append("owner:register")

        async def bind_account(self, account_id: int) -> None:
            events.append(f"owner:bind:{account_id}")

        async def request_recovery(self, reason: str) -> None:
            events.append(f"owner:recovery:{reason}")

    class _Handler:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            events.append("handler:init")

        def bind_membership_observer(self, _observer: object) -> None:
            pass

        def bind_access_loss_observer(self, _observer: object) -> None:
            pass

        def register(self) -> None:
            events.append("handler:register")

        def set_self_id(self, account_id: int) -> None:
            events.append(f"handler:self:{account_id}")

        async def verify_channel_deletions(
            self, _dialog_id: int, _target_ids: tuple[int, ...], _control_id: int
        ) -> dict[str, object]:
            return {}

    class _Directory:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            events.append("directory:init")

    class _ImageWorker:
        async def reconcile_files(self) -> None:
            events.append("image:reconciled")

    class _ImageSources:
        def bind(self, connection: object) -> None:
            assert connection is writer_connection and writer_active
            events.append("image:registry_bound")

    verifier_binding = MagicMock()
    ctx = SimpleNamespace(
        coordinator=SimpleNamespace(run=lambda: asyncio.sleep(0)),
        rpc_observation_sink=None,
        rpc_admission_observer=None,
        writer=_Writer(),
        client=_Client(),
        conn=writer_connection,
        db_path=Path("/tmp/mcp-telegram-sync-main-test.db"),
        shutdown_event=shutdown_event,
        scheduling=SimpleNamespace(
            draft_recovery=object(),
            reconnect_catch_up_interval_seconds=5.0,
            automatic_group_history=AutomaticGroupHistoryConfig(),
            recent_history=RecentHistoryConfig(),
            access_probe_enabled=True,
            access_probe_cooldown_seconds=604_800,
            activity_hot_sweep=SimpleNamespace(base_due_seconds=3600),
        ),
        api_server=SimpleNamespace(
            self_id=314,
            _policy=SimpleNamespace(full_user_pair_enabled=True, entity_detail_ttl_seconds=300),
            bind_message_image_service=lambda _service: events.append("image:service_bound"),
            bind_channel_deletion_verifier=verifier_binding,
            bind_folder_commands=lambda _owner: None,
            bind_contact_note_commands=lambda _owner: None,
            bind_contact_commands=lambda _owner: None,
        ),
        folder_command_owner=object(),
        note_command_owner=object(),
        contact_command_owner=object(),
        image_worker=_ImageWorker(),
        image_sources=_ImageSources(),
        image_sources_bound=False,
        image_service=object(),
        draft_owner=None,
        scheduled_mutation_fence=ScheduledMutationFence(),
        handler_manager=None,
    )

    async def build_context(_request: object) -> object:
        events.append("context")
        return ctx

    def create_task(_ctx: object, coroutine: object, **kwargs: object) -> None:
        cast(Coroutine[object, object, object], coroutine).close()
        if kwargs["name"] in {"sqlite_write_owner", "reconnect_catch_up_loop"}:
            assert kwargs.get("critical") is True
        if kwargs["name"] == "reconnect_catch_up_loop":
            assert kwargs.get("fail_on_cancel") is True
        events.append(f"task:{kwargs['name']}")

    async def connect(_ctx: object) -> bool:
        events.append("connect")
        return True

    async def acquire(_ctx: object, _directory: object) -> object:
        events.append("identity")
        if failure_stage == "identity_cancelled":
            raise asyncio.CancelledError("synthetic startup failure")
        if failure_stage in {"identity", "identity_reporting_failed"}:
            raise RuntimeError("synthetic startup failure")
        return object()

    async def run_reconnect(*_args: object, **_kwargs: object) -> None:
        return None

    async def prime(_ctx: object) -> None:
        events.append("prime")

    async def bind_draft_commands(_ctx: object) -> None:
        await cast(_Owner, ctx.draft_owner).bind_account(314)

    async def lifetime(_ctx: object) -> None:
        events.append("lifetime")

    async def shutdown(_ctx: object) -> None:
        events.append("shutdown")

    monkeypatch.setattr(daemon, "_build_sync_main_context", build_context)
    monkeypatch.setattr(daemon, "_create_tracked_task", create_task)
    monkeypatch.setattr(daemon, "UpdateProcessingBarrier", _Barrier)
    monkeypatch.setattr(daemon, "DraftMessageOwner", _Owner)
    monkeypatch.setattr(daemon, "SQLiteDraftProjection", lambda *_args: object())
    monkeypatch.setattr(daemon, "TopicCatalogRepository", _TopicCatalog)
    monkeypatch.setattr(daemon, "EventHandlerManager", _Handler)
    monkeypatch.setattr(daemon, "_connect_telegram", connect)
    monkeypatch.setattr(daemon, "CanonicalDialogDirectory", _Directory)
    monkeypatch.setattr(daemon, "_acquire_startup_identity_before_updates", acquire)
    monkeypatch.setattr(daemon, "TelethonFullHistoryPageAdapter", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(daemon, "TelethonForwardGapPageAdapter", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(daemon, "TelethonHistoryAccessProbe", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(daemon, "DeltaSyncWorker", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(daemon, "FullSyncWorker", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(daemon, "_ensure_demand_runtime", lambda *_args: events.append("ensure"))
    monkeypatch.setattr(daemon, "_compose_native_management", AsyncMock())
    monkeypatch.setattr(daemon, "_start_note_receipt_recovery", lambda _ctx: None)
    monkeypatch.setattr(daemon, "run_reconnect_catch_up_loop", run_reconnect)
    monkeypatch.setattr(daemon, "_prime_runtime", prime)
    monkeypatch.setattr(daemon, "_bind_draft_commands", bind_draft_commands)
    monkeypatch.setattr(daemon, "_bind_scheduled_commands", AsyncMock())
    self_profile_start = AsyncMock()
    monkeypatch.setattr(daemon, "_start_self_profile_after_replay", self_profile_start)
    monkeypatch.setattr(daemon, "_offer_startup_demands", lambda _ctx: events.append("offers"))
    monkeypatch.setattr(daemon, "_run_daemon_lifetime", lifetime)
    monkeypatch.setattr(daemon, "_shutdown_sync_main_context", shutdown)

    if failure_stage is None:
        await daemon.sync_main()
    else:
        expected_error = asyncio.CancelledError if failure_stage == "identity_cancelled" else RuntimeError
        with pytest.raises(expected_error, match="synthetic startup failure"):
            await daemon.sync_main()

    verifier_binding.assert_called_once_with(cast(_Handler, ctx.handler_manager).verify_channel_deletions)
    assert self_profile_start.await_count == (1 if failure_stage is None else 0)
    expected = [
        "context",
        "task:sqlite_write_owner",
        "task:update_delivery",
        "task:flood_wait_kill_switch_monitor",
        "task:automatic_sync_resume_monitor",
        "barrier:True",
        "owner:init",
        "owner:register",
        "handler:init",
        "handler:register",
        "connect",
        "directory:init",
        "identity",
        "handler:self:314",
        "owner:bind:314",
        "ensure",
        "owner:recovery:startup",
        "writer:run",
        "catalog:init",
        "catalog:bootstrap",
        "writer:done",
        "barrier:open",
        "delivery:replayed",
        "startup:restored",
        "writer:run",
        "image:registry_bound",
        "writer:done",
        "image:reconciled",
        "image:service_bound",
        "task:held_activity_recovery",
        "task:telegram_demand_coordinator",
        "task:reconnect_catch_up_loop",
        "prime",
        "offers",
        "lifetime",
        "shutdown",
    ]
    if failure_stage is not None:
        if failure_stage.startswith("identity"):
            failure_stage = "identity"
        expected = [*expected[: expected.index(failure_stage) + 1], "startup:failed", "shutdown"]
    assert events == expected


def test_startup_demands_are_offered_to_coordinator() -> None:
    coordinator = _CoordinatorStub()
    ctx = _typed_ctx(coordinator=coordinator)

    _offer_startup_demands(ctx)

    assert coordinator.offered == [
        DemandKind.FULL_SYNC_DM_ENROLLMENT,
        DemandKind.DIALOG_BOOTSTRAP,
        DemandKind.FULL_SYNC_PAGE,
        DemandKind.READ_RECEIPT_BATCH,
        DemandKind.DRAFT_SNAPSHOT,
        DemandKind.TOPIC_SNAPSHOT,
    ]


@pytest.mark.asyncio
async def test_prime_runtime_waits_for_coordinator_profile_and_offers_folder() -> None:
    coordinator = _CoordinatorStub()
    handler = _HandlerStub()
    api = _ApiStub()
    api.self_id = 42
    api.self_profile = {"id": 42}
    conn = sqlite3.connect(":memory:")
    startup_identity = StartupIdentityState(100.0, 200.0)
    startup_identity.advance_profile(SimpleNamespace(id=42))
    startup_identity.complete(StartupIdentityResult(SimpleNamespace(id=42), 42))
    bound_account_ids: list[int] = []

    async def bind_account_id(account_id: int) -> None:
        bound_account_ids.append(account_id)

    ctx = _typed_ctx(
        coordinator=coordinator,
        demand_runtime=SimpleNamespace(
            startup_identity=startup_identity,
            dialog_directory=SimpleNamespace(bind_account_id=bind_account_id),
        ),
        handler_manager=handler,
        api_server=api,
        conn=conn,
        client=_ClientStub(),
        socket_path=Path("/tmp/mcp-telegram-test.sock"),
        self_profile_cadence=None,
    )

    try:
        await _prime_runtime(ctx)
    finally:
        conn.close()

    assert handler.self_ids == [42]
    assert bound_account_ids == [42]
    assert coordinator.offered == [DemandKind.SELF_PROFILE_MAINTENANCE, DemandKind.FOLDER_SNAPSHOT]
    assert api._ready is True


@pytest.mark.asyncio
async def test_prime_runtime_does_not_restore_readiness_after_reconnect_worker_failure() -> None:
    startup = StartupIdentityState(100.0, 200.0)
    startup.advance_profile(SimpleNamespace(id=42))
    startup.complete(StartupIdentityResult(SimpleNamespace(id=42), 42))
    api = _ApiStub()
    api.self_id = 42
    ctx = _typed_ctx(
        coordinator=_CoordinatorStub(),
        demand_runtime=SimpleNamespace(
            startup_identity=startup,
            dialog_directory=SimpleNamespace(bind_account_id=AsyncMock()),
        ),
        api_server=api,
    )

    async def fail_reconnect() -> None:
        raise RuntimeError("reconnect recovery failed")

    async def backfill(_operation: object) -> int:
        task = daemon._create_tracked_task(ctx, fail_reconnect(), name="reconnect_catch_up_loop", critical=True)
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert ctx.shutdown_event.is_set()
        return 0

    ctx.writer = SimpleNamespace(run=backfill)  # type: ignore[assignment]
    await _prime_runtime(ctx)

    assert ctx.shutdown_request.reason_code == "critical_task_failed"
    assert api._ready is False


@pytest.mark.asyncio
async def test_startup_identity_wait_prioritizes_shutdown_over_completed_identity() -> None:
    startup = StartupIdentityState(100.0, 200.0)
    startup.advance_profile(SimpleNamespace(id=42))
    startup.complete(StartupIdentityResult(SimpleNamespace(id=42), 42))
    shutdown = asyncio.Event()
    shutdown.set()

    with pytest.raises(asyncio.CancelledError):
        await _wait_for_startup_identity(startup, shutdown)


@pytest.mark.asyncio
async def test_classified_startup_identity_mismatch_preserves_directory_rows(
    tmp_path: Path, shared_writer: SQLiteWriter
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=100")
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,unread_count,snapshot_at) VALUES (7,'kept','user',4,1)")
        conn.commit()
    finally:
        conn.close()
    shutdown = asyncio.Event()
    ctx = _typed_ctx(
        db_path=db_path,
        writer=shared_writer,
        shutdown_event=shutdown,
        client=_StartupIdentityClient(101),
        api_server=_ApiStub(),
        self_profile_cadence=_CadenceStub(),
    )
    directory = CanonicalDialogDirectory(ctx.client, db_path, shutdown, writer=shared_writer)

    try:
        with pytest.raises(StartupIdentityUnavailableError, match="startup identity"):
            await _acquire_startup_identity_before_updates(ctx, directory)
    finally:
        await _unbind_test_peer_access(ctx, shared_writer)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT account_id FROM dialog_directory_state").fetchone() == (100,)
        assert conn.execute("SELECT unread_count,revision FROM dialogs WHERE dialog_id=7").fetchone() == (4, 0)
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_account", [False, True])
async def test_classified_startup_identity_binds_matching_account(
    tmp_path: Path, shared_writer: SQLiteWriter, retained_account: bool
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    if retained_account:
        with closing(_open_sync_db(db_path)) as conn:
            conn.execute("UPDATE dialog_directory_state SET account_id=101")
            conn.commit()
    shutdown = asyncio.Event()
    ctx = _typed_ctx(
        db_path=db_path,
        writer=shared_writer,
        shutdown_event=shutdown,
        client=_StartupIdentityClient(101),
        api_server=_ApiStub(),
        self_profile_cadence=_CadenceStub(),
    )
    directory = CanonicalDialogDirectory(ctx.client, db_path, shutdown, writer=shared_writer)

    try:
        startup = await _acquire_startup_identity_before_updates(ctx, directory)
        assert ctx.peer_access is cast(_StartupIdentityClient, ctx.client).peer_access
    finally:
        await _unbind_test_peer_access(ctx, shared_writer)

    assert not startup.pending
    assert cast(_UserProfilePort, ctx.user_profile_port).calls == []
    assert ctx.api_server.self_id == 101
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT account_id FROM dialog_directory_state").fetchone() == (101,)
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    ['{"full_user.personal_channel_id":9001}', '{"full_user.personal_channel_id":null}', "{}"],
)
async def test_recovery_startup_publishes_retained_channel_without_full_user(
    tmp_path: Path, shared_writer: SQLiteWriter, fields: str
) -> None:
    from mcp_telegram.telegram_rpc_scheduler import current_rpc_scope

    class RecoveryClient(_StartupIdentityClient):
        def automatic_trial_active(self) -> bool:
            return True

        def bind_auto_resume_identity(self) -> None:
            self.identity_task = asyncio.current_task()

        async def get_me(self) -> object:
            assert self.identity_task is asyncio.current_task()
            budget = current_rpc_scope().attempt_budget
            assert budget is not None and budget.limit == 1
            budget.debit()
            return await super().get_me()

        async def get_input_entity(self, _account_id: int) -> object:
            raise AssertionError("recovery must not resolve another entity")

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    shutdown = asyncio.Event()
    conn = _open_sync_db(db_path)
    conn.execute("INSERT INTO entities(id, type, name, updated_at) VALUES (101, 'user', 'self', 1)")
    conn.execute(
        "INSERT INTO entity_profile_semantic_snapshots"
        "(owner_account_id,entity_id,normalization_version,fields_json,source) VALUES (101,101,?,?,?)",
        ("entity-profile-full-user-v2", fields, "rpc"),
    )
    conn.commit()
    ctx = _typed_ctx(
        db_path=db_path,
        conn=conn,
        writer=shared_writer,
        shutdown_event=shutdown,
        client=RecoveryClient(101),
        api_server=_ApiStub(),
        self_profile_cadence=_CadenceStub(),
    )
    directory = CanonicalDialogDirectory(ctx.client, db_path, shutdown, writer=shared_writer)
    try:
        startup = await _acquire_startup_identity_before_updates(ctx, directory)
        assert conn.execute(
            "SELECT fields_json FROM entity_profile_semantic_snapshots WHERE owner_account_id=101 AND entity_id=101"
        ).fetchone() == (fields,)
    finally:
        await _unbind_test_peer_access(ctx, shared_writer)
        conn.close()

    assert startup.result().account_id == 101
    assert cast(_UserProfilePort, ctx.user_profile_port).calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, TelegramAuthScope(1, 101, 2, 9)])
async def test_failed_recovery_identity_keeps_local_service_until_monitor_shutdown(
    tmp_path: Path, shared_writer: SQLiteWriter, scope: TelegramAuthScope | None
) -> None:
    error = OSError("offline")

    class RecoveryClient(_StartupIdentityClient):
        def automatic_trial_active(self) -> bool:
            return True

        def bind_auto_resume_identity(self) -> None:
            pass

        def retained_auth_scope(self) -> TelegramAuthScope | None:
            return scope

        async def get_me(self) -> object:
            raise error

    client = RecoveryClient(101)
    client.fail_startup_recovery = AsyncMock()  # type: ignore[method-assign]
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    shutdown = asyncio.Event()
    api = _ApiStub()
    ctx = _typed_ctx(
        db_path=db_path, shutdown_event=shutdown, client=client, api_server=api, self_profile_cadence=_CadenceStub()
    )
    directory = CanonicalDialogDirectory(ctx.client, db_path, shutdown, writer=shared_writer)
    task = asyncio.create_task(daemon._acquire_identity_or_hold(ctx, directory))
    while client.fail_startup_recovery.await_count == 0:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not task.done()
    client.fail_startup_recovery.assert_awaited_once_with(error)
    assert api._ready is (scope is not None)
    if scope is not None:
        assert api.self_id == 101
    shutdown.set()
    assert await task is None


@pytest.mark.asyncio
async def test_startup_identity_wait_has_terminal_deadline() -> None:
    startup_identity = StartupIdentityState(0.0, 1.0)

    with pytest.raises(StartupIdentityUnavailableError, match="deadline expired"):
        await _wait_for_startup_identity(startup_identity, asyncio.Event())


@pytest.mark.asyncio
async def test_heartbeat_reads_statistics_only_for_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    run = AsyncMock(return_value={"synced": 2, "not_synced": 1})
    writer = cast(SQLiteWriter, SimpleNamespace(run=run))
    client = cast(daemon._DaemonClient, _ClientStub())
    rollup = MagicMock()
    monkeypatch.setattr(daemon, "maybe_log_flood_wait_rollup", rollup)
    monkeypatch.setattr(daemon.logger, "isEnabledFor", lambda _level: False)
    await daemon._log_heartbeat(writer, client, 0.0)
    run.assert_not_awaited()
    rollup.assert_called_once()

    monkeypatch.setattr(daemon.logger, "isEnabledFor", lambda _level: True)
    await daemon._log_heartbeat(writer, client, 0.0)
    run.assert_awaited_once_with(daemon._fetch_heartbeat_stats)
    assert rollup.call_count == 2


@pytest.mark.asyncio
async def test_heartbeat_reads_statistics_from_writer(
    shared_writer: SQLiteWriter, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger=daemon.logger.name):
        await daemon._log_heartbeat(shared_writer, cast(daemon._DaemonClient, _ClientStub()), 0.0)
    assert "dialogs=0/0" in caplog.text


@pytest.mark.asyncio
async def test_daemon_lifetime_refreshes_local_dialog_set_and_stops() -> None:
    event = asyncio.Event()
    handler = _HandlerStub()
    ctx = _typed_ctx(shutdown_event=event, handler_manager=handler, conn=_ConnectionStub(), client=_ClientStub())

    async def refresh_and_stop() -> None:
        handler.refresh_calls += 1
        event.set()

    handler.refresh_synced_dialogs = refresh_and_stop
    await _run_daemon_lifetime(ctx)

    assert handler.refresh_calls == 1


@pytest.mark.asyncio
async def test_protective_stop_drains_producers_before_flushing_admission_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stages: list[str] = []
    event = asyncio.Event()
    event.set()

    class _StoppingClient(_ClientStub):
        async def disconnect(self) -> None:
            stages.append("disconnect")

    async def coordinator() -> None:
        try:
            await asyncio.Future()
        finally:
            stages.append("coordinator_cancelled")

    async def passive(name: str) -> None:
        try:
            await asyncio.Future()
        finally:
            stages.append(f"{name}_cancelled")

    coordinator_task = asyncio.create_task(coordinator(), name="telegram_demand_coordinator")
    passive_tasks = {
        asyncio.create_task(passive(name), name=name)
        for name in ("sqlite_writer", "update_delivery", "heartbeat", "reconnect", "local_api")
    }
    await asyncio.sleep(0)
    ctx = _typed_ctx(
        client=_StoppingClient(),
        background_tasks={coordinator_task, *passive_tasks},
        flood_wait_kill_switch_event=event,
        rpc_admission_observer=cast(
            RpcAdmissionObservationAggregator,
            SimpleNamespace(flush=lambda: stages.append("flush")),
        ),
    )
    monkeypatch.setattr(
        daemon, "flood_wait_kill_switch_status", lambda: SimpleNamespace(open=True, detail=lambda: "open")
    )

    try:
        await _monitor_flood_wait_kill_switch(ctx)
        assert stages == ["coordinator_cancelled", "flush"]
        assert coordinator_task.cancelled()
        assert all(not task.done() for task in passive_tasks)
        assert cast(_ClientStub, ctx.client).disconnect_calls == 0
    finally:
        for task in passive_tasks:
            task.cancel()
        await asyncio.gather(*passive_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_latched_coordinator_stop_keeps_local_daemon_socket_available(  # noqa: PLR0914, PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A protective hold cancels durable acquisition while local services stay available."""
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    feedback_conn = ensure_feedback_schema(tmp_path / "feedback.db")
    shutdown = asyncio.Event()
    kill_switch = asyncio.Event()
    client = _ClientStub()
    api = DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: shutdown.set(),
        FeedbackApplicationService(SQLiteFeedbackStore(feedback_conn)),
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )
    api._ready = True
    active_status = FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    api._health_status = lambda: active_status
    monkeypatch.setattr(daemon, "flood_wait_kill_switch_status", lambda: active_status)

    raw_sends: list[str] = []

    class _Adapter:
        def __init__(self, kind: DemandKind, *, ready: bool = False) -> None:
            self.selected = WorkRevision(WorkKey(kind, 1, kind.value), "r1")
            self.ready = ready

        def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
            del now
            return DemandStatus(0, selected=self.selected) if self.ready and self.selected not in excluded else None

        async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
            assert budget.selected == self.selected
            raw_sends.append("attempt")
            kill_switch.set()
            raise TelegramRpcThrottled(latched=True)

    target = DemandKind.ENTITY_PROFILE_REFRESH
    adapters = {kind: _Adapter(kind, ready=kind is target) for kind in DURABLE_DEMAND_ORDER}
    coordinator = TelegramDemandCoordinator(adapters, shutdown)
    noncritical_started = asyncio.Event()

    async def noncritical_producer() -> None:
        noncritical_started.set()
        await asyncio.Future()

    ctx = _typed_ctx(
        conn=conn,
        client=client,
        api_server=api,
        shutdown_event=shutdown,
        flood_wait_kill_switch_event=kill_switch,
        background_tasks=set(),
        rpc_admission_observer=None,
    )
    socket_path = tmp_path / "daemon.sock"
    unix_server = await asyncio.start_unix_server(api.handle_client, path=socket_path)
    noncritical_task: asyncio.Task[object] | None = None
    try:
        coordinator_task = daemon._create_tracked_task(
            ctx,
            coordinator.run(),
            name="telegram_demand_coordinator",
            critical=True,
        )
        noncritical_task = daemon._create_tracked_task(ctx, noncritical_producer(), name="noncritical_producer")
        await noncritical_started.wait()
        monitor_task = asyncio.create_task(_monitor_flood_wait_kill_switch(ctx))
        await monitor_task
        with pytest.raises(asyncio.CancelledError):
            await coordinator_task

        assert coordinator.state is CoordinatorState.STOPPED
        assert shutdown.is_set() is False
        assert api._ready is True
        assert raw_sends == ["attempt"]
        assert client.disconnect_calls == 0
        assert not noncritical_task.done()
        assert shutdown.is_set() is False
        assert api._ready is True
        assert unix_server.is_serving()
        assert socket_path.exists()
        assert raw_sends == ["attempt"]

        async def request(payload: dict[str, object]) -> dict[str, object]:
            reader, writer = await asyncio.open_unix_connection(socket_path)
            writer.write(json.dumps(payload).encode() + b"\n")
            await writer.drain()
            response = cast(dict[str, object], json.loads((await reader.readline()).decode()))
            writer.close()
            await writer.wait_closed()
            return response

        protection = await request({"method": "get_account_protection"})
        feedback = await request({"method": "submit_feedback", "message": "local after latch"})
        assert protection["ok"] is True
        assert cast(dict[str, object], protection["data"])["account_protection"] is not None
        assert feedback["ok"] is True
        assert feedback_conn.execute("SELECT message FROM feedback").fetchone() == ("local after latch",)
    finally:
        if noncritical_task is not None and not noncritical_task.done():
            noncritical_task.cancel()
        if noncritical_task is not None:
            await asyncio.gather(noncritical_task, return_exceptions=True)
        unix_server.close()
        await unix_server.wait_closed()
        await api.shutdown()
        feedback_conn.close()
        conn.close()


@pytest.mark.asyncio
async def test_protective_monitor_cancels_active_coordinator_without_closing_local_socket(  # noqa: PLR0914, PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = sqlite3.connect(":memory:")
    shutdown = asyncio.Event()
    kill_switch = asyncio.Event()
    client = _ClientStub()
    api = DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: shutdown.set(),
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )
    api._ready = True
    active_status = FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    api._health_status = lambda: active_status
    monkeypatch.setattr(daemon, "flood_wait_kill_switch_status", lambda: active_status)
    started = asyncio.Event()
    raw_sends: list[str] = []

    class _BlockedAdapter:
        def __init__(self, kind: DemandKind, *, ready: bool = False) -> None:
            self.selected = WorkRevision(WorkKey(kind, 1, kind.value), "r1")
            self.ready = ready

        def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
            del now
            return DemandStatus(0, selected=self.selected) if self.ready and self.selected not in excluded else None

        async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
            assert budget.selected == self.selected
            started.set()
            await asyncio.Future()
            raw_sends.append("unexpected")
            return SliceOutcome(self.selected, SliceOutcomeKind.NO_PROGRESS)

    target = DemandKind.ENTITY_PROFILE_REFRESH
    coordinator = TelegramDemandCoordinator(
        {kind: _BlockedAdapter(kind, ready=kind is target) for kind in DURABLE_DEMAND_ORDER}, shutdown
    )
    noncritical_started = asyncio.Event()

    async def noncritical_producer() -> None:
        noncritical_started.set()
        await asyncio.Future()

    ctx = _typed_ctx(
        conn=conn,
        client=client,
        api_server=api,
        shutdown_event=shutdown,
        flood_wait_kill_switch_event=kill_switch,
        background_tasks=set(),
        rpc_admission_observer=None,
    )
    socket_path = tmp_path / "monitor-first.sock"
    unix_server = await asyncio.start_unix_server(api.handle_client, path=socket_path)
    noncritical_task: asyncio.Task[object] | None = None
    try:
        coordinator_task = daemon._create_tracked_task(
            ctx,
            coordinator.run(),
            name="telegram_demand_coordinator",
            critical=True,
        )
        noncritical_task = daemon._create_tracked_task(ctx, noncritical_producer(), name="noncritical_producer")
        await asyncio.gather(started.wait(), noncritical_started.wait())
        kill_switch.set()
        await _monitor_flood_wait_kill_switch(ctx)
        with pytest.raises(asyncio.CancelledError):
            await coordinator_task

        assert coordinator.state is CoordinatorState.STOPPED
        assert client.disconnect_calls == 0
        assert not noncritical_task.done()
        assert shutdown.is_set() is False
        assert api._ready is True
        assert unix_server.is_serving()
        assert raw_sends == []

        reader, writer = await asyncio.open_unix_connection(socket_path)
        writer.write(b'{"method":"get_account_protection"}\n')
        await writer.drain()
        response = cast(dict[str, object], json.loads((await reader.readline()).decode()))
        writer.close()
        await writer.wait_closed()
        assert response["ok"] is True
    finally:
        if noncritical_task is not None and not noncritical_task.done():
            noncritical_task.cancel()
        if noncritical_task is not None:
            await asyncio.gather(noncritical_task, return_exceptions=True)
        unix_server.close()
        await unix_server.wait_closed()
        await api.shutdown()
        conn.close()


@pytest.mark.asyncio
async def test_protective_stop_persists_pending_summary_while_daemon_remains_parked(  # noqa: PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_writer: SQLiteWriter,
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    policy = RuntimeObservationConfig()
    sink = RuntimeObservationSink(db_path, writer=shared_writer, retention_ttl_seconds=3600, policy=policy)
    observer = RpcAdmissionObservationAggregator(sink, policy=policy)
    source = TelegramRpcSource.MCP_INTERACTIVE
    service_class = RPC_SOURCE_SERVICE_CLASS[source]
    observer.observe(
        RpcAdmissionEvent(
            kind=RpcAdmissionEventKind.QUEUED,
            source=source,
            service_class=service_class,
            queue_depth=1,
            total_depth=1,
        )
    )
    observer.observe(
        RpcAdmissionEvent(
            kind=RpcAdmissionEventKind.DISPATCHED,
            source=source,
            service_class=service_class,
            queue_depth=0,
            total_depth=0,
            active_depth=1,
            total_outstanding=1,
            wait_seconds=0.01,
        )
    )

    stages: list[str] = []
    shutdown = asyncio.Event()
    kill_switch = asyncio.Event()
    kill_switch.set()

    class _StoppingClient(_ClientStub):
        async def disconnect(self) -> None:
            stages.append("disconnect")
            await super().disconnect()

    async def coordinator() -> None:
        try:
            await asyncio.Future()
        finally:
            stages.append("coordinator_cancelled")

    async def delivery() -> None:
        await asyncio.Future()

    task = asyncio.create_task(coordinator(), name="telegram_demand_coordinator")
    delivery_task = asyncio.create_task(delivery(), name="update_delivery")
    await asyncio.sleep(0)
    ctx = _typed_ctx(
        client=_StoppingClient(),
        background_tasks={task, delivery_task},
        shutdown_event=shutdown,
        flood_wait_kill_switch_event=kill_switch,
        rpc_admission_observer=observer,
        rpc_observation_sink=sink,
    )
    monkeypatch.setattr(
        daemon,
        "flood_wait_kill_switch_status",
        lambda: SimpleNamespace(open=True, detail=lambda: "open-for-test"),
    )

    try:
        await _monitor_flood_wait_kill_switch(ctx)
        assert stages == ["coordinator_cancelled"]
        assert task.cancelled()
        assert not delivery_task.done()
        assert shutdown.is_set() is False
        assert cast(_ClientStub, ctx.client).disconnect_calls == 0

        row: tuple[object, ...] | None = None
        for _ in range(100):
            with closing(sqlite3.connect(db_path)) as conn:
                row = cast(
                    tuple[object, ...] | None,
                    conn.execute(
                        "SELECT outcome, reason_code FROM runtime_observations "
                        "WHERE kind = 'telegram.rpc_admission' ORDER BY observed_at_ms DESC LIMIT 1"
                    ).fetchone(),
                )
            if row is not None:
                break
            await asyncio.sleep(0.01)
        assert row is not None
        assert row[0] == "summary"
        assert stages == ["coordinator_cancelled"]
    finally:
        delivery_task.cancel()
        await asyncio.gather(delivery_task, return_exceptions=True)
        await sink.aclose()


@pytest.mark.asyncio
async def test_protective_stop_never_attempts_transport_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    shared_writer: SQLiteWriter,
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    policy = RuntimeObservationConfig()
    sink = RuntimeObservationSink(db_path, writer=shared_writer, retention_ttl_seconds=3600, policy=policy)
    observer = RpcAdmissionObservationAggregator(sink, policy=policy)
    source = TelegramRpcSource.MCP_INTERACTIVE
    service_class = RPC_SOURCE_SERVICE_CLASS[source]
    observer.observe(
        RpcAdmissionEvent(
            kind=RpcAdmissionEventKind.QUEUED,
            source=source,
            service_class=service_class,
            queue_depth=1,
            total_depth=1,
        )
    )
    observer.observe(
        RpcAdmissionEvent(
            kind=RpcAdmissionEventKind.DISPATCHED,
            source=source,
            service_class=service_class,
            queue_depth=0,
            total_depth=0,
            active_depth=1,
            total_outstanding=1,
            wait_seconds=0.01,
        )
    )

    class _FailingClient(_ClientStub):
        async def disconnect(self) -> None:
            self.disconnect_calls += 1
            raise OSError("transport teardown failed")

    kill_switch = asyncio.Event()
    kill_switch.set()
    ctx = _typed_ctx(
        client=_FailingClient(),
        shutdown_event=asyncio.Event(),
        flood_wait_kill_switch_event=kill_switch,
        rpc_admission_observer=observer,
        rpc_observation_sink=sink,
    )
    monkeypatch.setattr(
        daemon,
        "flood_wait_kill_switch_status",
        lambda: SimpleNamespace(open=True, detail=lambda: "open-for-test"),
    )
    caplog.set_level(logging.ERROR, logger=daemon.__name__)

    try:
        await _monitor_flood_wait_kill_switch(ctx)
        assert cast(_ClientStub, ctx.client).disconnect_calls == 0
        assert not ctx.shutdown_event.is_set()
        assert "flood_wait_kill_switch_telegram_disconnect_failed" not in caplog.messages
        assert "flood_wait_kill_switch_telegram_disconnected" not in caplog.messages

        row: tuple[object, ...] | None = None
        for _ in range(100):
            with closing(sqlite3.connect(db_path)) as conn:
                row = cast(
                    tuple[object, ...] | None,
                    conn.execute(
                        "SELECT outcome, reason_code FROM runtime_observations "
                        "WHERE kind = 'telegram.rpc_admission' ORDER BY observed_at_ms DESC LIMIT 1"
                    ).fetchone(),
                )
            if row is not None:
                break
            await asyncio.sleep(0.01)
        assert row is not None
        assert row[0] == "summary"
    finally:
        await sink.aclose()


@pytest.mark.asyncio
async def test_shutdown_requests_coordinator_stop_before_connections_close() -> None:
    event = asyncio.Event()
    coordinator = _CoordinatorStub()
    client = _ClientStub()
    ctx = _typed_ctx(shutdown_event=event, coordinator=coordinator, client=client)
    ctx.conn = cast(sqlite3.Connection, _ConnectionStub())

    await _shutdown_sync_main_context(ctx)

    assert coordinator.shutdown_calls == 1
    assert coordinator.settled_calls == 1
    assert client.disconnect_calls == 1
    assert client.close_scheduler_calls == 1
    assert client.observer_detached
    assert client.request_observer_detached
    assert client.flood_event_observer_detached
    assert cast(_ConnectionStub, ctx.conn).close_calls == 1


@pytest.mark.asyncio
async def test_shutdown_cancels_disconnects_and_detaches_before_flushing_telemetry(tmp_path: Path) -> None:
    stages: list[str] = []

    class _OrderedClient(_ClientStub):
        async def disconnect(self) -> None:
            stages.append("disconnect")

        async def close_rpc_scheduler(self) -> None:
            stages.append("scheduler_close")

        def set_rpc_admission_observer(self, observer: object | None) -> None:
            stages.append("admission_detach")

        def set_rpc_request_observer(self, observer: object | None) -> None:
            stages.append("request_detach")

        def set_flood_event_observer(self, observer: object | None) -> None:
            stages.append("flood_detach")

        def set_recovery_observer(self, observer: object | None) -> None:
            stages.append("recovery_detach")

    class _OrderedConnection(_ConnectionStub):
        def close(self) -> None:
            stages.append("connections_close")

    client = _OrderedClient()
    task_release = asyncio.Event()

    async def background_task() -> None:
        try:
            await task_release.wait()
        finally:
            stages.append("task_cancelled")

    task = asyncio.create_task(background_task())
    await asyncio.sleep(0)
    ctx = _typed_ctx(
        client=client,
        conn=_OrderedConnection(),
        background_tasks={task},
        socket_path=tmp_path / "daemon.sock",
    )
    ctx.rpc_admission_observer = cast(
        RpcAdmissionObservationAggregator,
        SimpleNamespace(flush=lambda: stages.append("flush")),
    )
    ctx.rpc_observation_sink = cast(
        RuntimeObservationSink,
        SimpleNamespace(aclose=lambda: _append_async(stages, "sink_close")),
    )

    await _shutdown_sync_main_context(ctx)

    assert stages.index("scheduler_close") < stages.index("task_cancelled")
    assert stages.index("disconnect") < stages.index("scheduler_close")
    assert stages.index("scheduler_close") < stages.index("admission_detach")
    assert stages.index("scheduler_close") < stages.index("request_detach")
    assert stages.index("scheduler_close") < stages.index("flood_detach")
    assert stages.index("flood_detach") < stages.index("flush")
    assert stages.index("recovery_detach") < stages.index("flush")
    assert stages.index("flush") < stages.index("sink_close")
    assert stages.index("sink_close") < stages.index("connections_close")


async def test_shutdown_waits_for_disconnect_before_scheduler_and_connection_close() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    stages: list[str] = []

    class Client(_ClientStub):
        async def disconnect(self) -> None:
            entered.set()
            await release.wait()
            stages.append("disconnect")

        async def close_rpc_scheduler(self) -> None:
            stages.append("scheduler")

    class Connection(_ConnectionStub):
        def close(self) -> None:
            stages.append("connection")

    ctx = _typed_ctx(client=Client(), conn=Connection())
    task = asyncio.create_task(_shutdown_sync_main_context(ctx))
    try:
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert stages == []
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stages == ["disconnect", "scheduler", "connection"]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_shutdown_continues_after_disconnect_failure() -> None:
    stages: list[str] = []

    class Client(_ClientStub):
        async def disconnect(self) -> None:
            stages.append("disconnect")
            raise RuntimeError("disconnect failed")

        async def close_rpc_scheduler(self) -> None:
            stages.append("scheduler")

    class Connection(_ConnectionStub):
        def close(self) -> None:
            stages.append("connection")

    with pytest.raises(RuntimeError, match="disconnect failed"):
        await _shutdown_sync_main_context(_typed_ctx(client=Client(), conn=Connection()))
    assert stages == ["disconnect", "scheduler", "connection"]


async def _append_async(stages: list[str], stage: str) -> None:
    stages.append(stage)


@pytest.mark.asyncio
async def test_preidentity_startup_retains_one_budget_and_deadline_across_gate_deferral(
    tmp_path: Path, shared_writer: SQLiteWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.telegram_rpc_scheduler import TelegramRpcAdmissionDeferred, current_rpc_scope

    seen: list[tuple[RpcAttemptBudget | None, float | None]] = []

    class DeferredClient(_StartupIdentityClient):
        async def get_me(self) -> object:
            scope = current_rpc_scope()
            seen.append((scope.attempt_budget, scope.deadline))
            assert scope.attempt_budget is not None and scope.attempt_budget.selected is None
            if len(seen) == 1:
                raise TelegramRpcAdmissionDeferred(1)
            scope.attempt_budget.debit()
            return await super().get_me()

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    shutdown = asyncio.Event()
    ctx = _typed_ctx(
        db_path=db_path,
        writer=shared_writer,
        shutdown_event=shutdown,
        client=DeferredClient(101),
        api_server=_ApiStub(),
        self_profile_cadence=_CadenceStub(),
    )
    directory = CanonicalDialogDirectory(ctx.client, db_path, shutdown, writer=shared_writer)
    monkeypatch.setattr(daemon, "sleep_through_flood", AsyncMock(return_value=False))
    try:
        startup = await _acquire_startup_identity_before_updates(ctx, directory)
    finally:
        await _unbind_test_peer_access(ctx, shared_writer)
    assert not startup.pending and ctx.api_server.self_id == 101
    assert len(seen) == 2 and seen[0][0] is seen[1][0] and seen[0][1] == seen[1][1]
    assert seen[1][0] is not None and seen[1][0].attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("already_stopped", [False, True])
async def test_default_daemon_composes_current_profile_collection_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_writer: SQLiteWriter, already_stopped: bool
) -> None:
    from contextlib import AsyncExitStack

    from mcp_telegram.config import resolve_scheduling_config
    from mcp_telegram.state import StatePaths, TelegramSessionLease
    from mcp_telegram.telegram_gateway import TelethonUserProfileGateway

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[state]\ndir = "/state"\n\n[telegram_rpc]\ntransport_contract_version = 1\n', encoding="utf-8"
    )
    config = load_config(config_path)
    paths = StatePaths.from_state_dir(tmp_path)
    conn = _open_sync_db(paths.sync_db_path)
    client = MagicMock()
    client.close_rpc_scheduler = AsyncMock()
    client.disconnect = AsyncMock()
    client.rpc_observation_methods = MagicMock(return_value=())
    client.account_safety_status = MagicMock(return_value=None)
    set_shutdown_requested = MagicMock()
    client.set_shutdown_requested = set_shutdown_requested
    shutdown_request = daemon.daemon_shutdown.ShutdownRequest()
    if already_stopped:
        shutdown_request.event.set()

    def verify_stop_bound(*_args: object) -> None:
        stopped = cast(Callable[[], bool], set_shutdown_requested.call_args.args[0])
        assert stopped() is already_stopped
        shutdown_request.event.set()
        assert stopped()

    client.bind_session_lease = MagicMock(side_effect=verify_stop_bound)
    monkeypatch.setattr(daemon, "_create_telegram_client", lambda *_args: client)
    monkeypatch.setattr(daemon, "_install_flood_wait_kill_switch", lambda *_args: None)
    try:
        async with AsyncExitStack() as cleanup:
            context = await daemon._compose_sync_main_context(
                config,
                resolve_scheduling_config(config.scheduling),
                paths,
                shared_writer,
                conn,
                session_proof=cast(TelegramSessionLease, object()),
                cleanup=cleanup,
                shutdown_request=shutdown_request,
            )
            assert isinstance(context.user_profile_port, TelethonUserProfileGateway)
            assert context.profile_owner._deps.user_profile_port is context.user_profile_port
            register = cast(MagicMock, client.register_native_write_domain)
            assert len(register.call_args_list) == 3
            assert cast(tuple[object, ...], register.call_args_list[0].args)[0] == "folder"
            assert cast(tuple[object, ...], register.call_args_list[1].args)[0] == "contact_note"
            assert cast(tuple[object, ...], register.call_args_list[2].args)[0] == "contact"
            assert not hasattr(context.api_server, "_common_chats_port")
            assert paths.daemon_socket_path.exists()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_contact_command_callbacks_preserve_scope_and_shutdown() -> None:
    class Gateway:
        def get_user_reference(self, user_id: int, *, is_self: bool = False) -> UserReference | None:
            if user_id == 1:
                return None
            return UserReference(user_id, 99, is_self=user_id == 2)

    class Shutdown:
        def __init__(self) -> None:
            self.reasons: list[str] = []

        def request(self, reason: str) -> None:
            self.reasons.append(reason)

    shutdown = Shutdown()
    ctx = cast(_SyncMainContext, SimpleNamespace(shutdown_request=shutdown))
    error = RuntimeError("profile unavailable")

    async def reconcile(entity_id: int) -> bool:
        if entity_id == 4:
            raise error
        return entity_id == 3

    resolve, request = daemon._contact_command_callbacks(ctx, cast(daemon.UserProfilePort, Gateway()), reconcile)
    assert resolve(1) is None
    assert resolve(2) is None
    peer = resolve(3)
    assert peer is not None and (peer.user_id, peer.access_hash) == (3, 99)
    assert await request(3)
    with pytest.raises(RuntimeError) as caught:
        await request(4)
    assert caught.value is error
    assert shutdown.reasons == ["native_reconciliation_failed"]
