"""Sync daemon — long-running process that exclusively owns the TelegramClient.

Started via ``mcp-telegram sync``. Connects to Telegram, ensures sync.db schema,
then runs the process-wide durable demand coordinator with periodic heartbeat
logging and clean SIGTERM handling.

Architecture:
- sync-daemon is the sole owner of TelegramClient — connects once, holds it.
- MCP server runs separately with disable_telegram_session() active and reads
  sync.db via open_sync_db_reader(); it never calls client.connect().
- SIGTERM requests shutdown immediately; the write owner drains and checkpoints
  after Telegram producers and durable RPC finalizers stop.

Event handlers:
- A startup barrier is attached before connect. Telethon's persisted catch-up
  reaches the registered callbacks but they wait until account bind succeeds.
- synced_dialogs set is refreshed every heartbeat so newly enrolled dialogs
  are picked up within one interval without re-registering handlers.
- Durable Telegram work is selected and executed by one coordinator task.

Delta catch-up:
- connect() retains Telethon's catch_up=True persisted update recovery; the
  reconnect loop invokes public catch_up() after later reconnects.
- reconnect_catch_up_loop consumes a persistent event signalled by Telethon's
  internal reconnect handler and invokes public catch_up().
- Delta gap and access recovery are durable demand slices selected by the
  process-wide coordinator.

Daemon API:
- DaemonAPIServer runs on a Unix socket alongside the sync loop, serving
  list_messages / search_messages / list_dialogs requests from MCP server.
- FTS backfill runs once at startup for messages without FTS index entries.
- Socket file cleaned up on shutdown (and stale file removed on startup).
"""

import asyncio
import logging
import math
import os
import signal
import sqlite3
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, closing
from contextvars import Context
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Protocol, cast

from telethon import utils as telethon_utils  # type: ignore[import-untyped]
from telethon.errors.rpcerrorlist import RPCError  # type: ignore[import-untyped]
from telethon.tl.functions.messages import GetPeerDialogsRequest  # type: ignore[import-untyped]
from telethon.tl.types import (  # type: ignore[import-untyped]
    InputDialogPeer,
    InputPeerSelf,
    InputUser,
    TypeInputDialogPeer,
    TypeInputPeer,
    User,
)

from . import daemon_shutdown
from .activity_cold_backfill import ColdBackfillPacing
from .activity_hot_sweep import HeldActivityRecovery
from .activity_substrate import ActivityClient
from .auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from .config import McpTelegramConfig, SchedulingConfig, load_config, resolve_scheduling_config
from .contact_notes.commands import ContactNoteCommandOwner
from .contact_notes.domain import NoteWriteAuthority
from .contacts.commands import ContactCommandOwner
from .contacts.domain import ContactWriteAuthority
from .contacts.guard import ContactPeerGuard
from .contacts.refresh import ContactCatalogueClient, ContactCatalogueRefresher
from .daemon_api import DaemonApiPolicy, DaemonAPIServer, DaemonClientLike, DaemonHealthStatus, request_log_suffix
from .daemon_ipc import REQUEST_LIMIT
from .delta_sync import (
    AccessProbe,
    AccessProbePolicy,
    DeltaSyncWorker,
    DmGapScanPage,
    prepare_dm_deletion_reconciliation,
)
from .demand_composition import (
    DemandCompositionClient,
    DemandCompositionDependencies,
    build_durable_coordinator,
)
from .dialog_directory import CanonicalDialogDirectory
from .dialog_identity import read_dialog_identities
from .dialog_sync import DialogReconciliationWorker
from .drafts.commands import DraftCommandError, DraftCommandOwner
from .drafts.contracts import DraftScope
from .drafts.history import interrupt_draft_operations, prune_draft_history, prune_draft_operation_receipts
from .drafts.owner import DraftMessageOwner
from .drafts.sqlite_projection import SQLiteDraftProjection
from .entity_profile.membership import MembershipSignalCounts
from .entity_profile.ports import UserProfilePort
from .entity_profile.refresh import RefreshLimits
from .entity_profile.repository import admit_self_profile, bound_profile_account
from .event_handlers import EventHandlerManager, UpdateProcessingBarrier
from .fact_hydration import MessageFactHydrationWorker
from .feedback_db import SQLiteFeedbackStore, ensure_feedback_schema
from .feedback_service import FeedbackApplicationService
from .flood import (
    FloodWaitKillSwitchPolicy,
    TelegramRpcThrottled,
    configure_flood_wait_kill_switch,
    flood_wait_kill_switch_status,
    maybe_log_flood_wait_rollup,
    sleep_through_flood,
)
from .folders.commands import FolderCommandOwner, FolderReceiptOwner
from .folders.refresh import FolderRefresher
from .folders.sqlite_repository import SQLiteFolderSnapshotRepository
from .folders.telegram_adapter import FolderClient, TelethonTelegramFolderGateway
from .folders.worker import FolderProjectionWorker
from .hydration_progress import progress_line, queue_snapshots
from .hydration_queue import HydrationPriority
from .image_authorization import ActiveSources, ScopeToken
from .media_hydration import MediaFactHydrationHandler, RichCompositionHydrationHandler
from .media_tokens import ensure_media_hmac_key
from .mention_index import MentionIndexer, mention_checks_unfinished
from .mention_matcher import MentionProfile
from .message_contracts import ReceivedMessage
from .message_delivery_observations import MessageDeliveryObservations
from .message_expiry import RetentionPolicy, count_unregistered_marks, prune_expired
from .message_fact_refresh import (
    MessageFactRefreshDeps,
    MessageFactRefreshPolicy,
)
from .message_history.telegram_adapter import (
    TelethonForwardGapPageAdapter,
    TelethonFullHistoryPageAdapter,
    TelethonHistoryAccessProbe,
)
from .message_images.contracts import ImageScope
from .message_images.limits import MediaLimits
from .message_images.service import MediaServiceOptions, MessageImageService
from .message_images.worker import MessageImageWorker
from .messages.sqlite_bundle import persist_received_messages
from .messages.sqlite_hydration_jobs import (
    reconcile_fact_hydration_jobs_for_dialog,
)
from .messages.telegram_adapter import extract_received_messages
from .models import DialogType
from .native_write_fence import NativeWriteDomain, NativeWriteDomainOwner
from .non_member_retention import non_member_policy
from .observation_order import allocate_observation_order
from .peer_access import PeerAccess
from .profile_service_owner import ProfileIdentity, ProfileServiceOwner
from .reactions import ReactionDetailPolicy, ReactionDetailRefresher
from .reactions.contracts import ReactionAggregateSource, ReactionObservationBoundary
from .reactions.persistence import allocate_observation_boundary
from .reactions.telegram_adapter import TelethonTelegramReactionGateway
from .read_state import apply_read_cursor, apply_reconciled_unread_count
from .reconnect import ContinuityRecoveryUnavailableError, run_reconnect_catch_up_loop
from .rpc_admission_observations import RpcAdmissionObservationAggregator
from .runtime_observations import (
    RecoveryObservationAdapter,
    RuntimeObservationSink,
    UpdateRingPort,
    _prune_runtime_observations_batch,
    initialize_runtime_observation_coverage,
    record_runtime_observation,
)
from .scheduled_commands import ScheduledCommandError, ScheduledCommandOwner, settle_interrupted_scheduled_operations
from .scheduled_messages import ScheduledMessageReconciler, ScheduledReconciliationPolicy
from .scheduled_write_fence import ScheduledMutationFence
from .self_profile_maintenance import (
    SelfProfileMaintenanceDemandAdapter,
    SelfProfileMaintenanceDependencies,
)
from .sqlite_checkpoint import checkpoint_sqlite_connection
from .sqlite_writer import SQLiteWriter
from .startup_identity import (
    StartupIdentityResult,
    StartupIdentityState,
    StartupIdentityUnavailableError,
)
from .state import StatePaths, TelegramSessionLease, ensure_private_state_dir, telegram_session_lease
from .sync_db import (
    _open_sync_db,
    ensure_sync_schema,
    load_self_profile_last_success_at,
    migrate_legacy_databases,
    open_sync_db_reader,
    save_self_profile_last_success_at,
)
from .sync_transactions import enable_runtime_writes, write_transaction
from .sync_worker import FullSyncWorker
from .telegram import create_client, make_rpc_safety_store
from .telegram_demand import AcquisitionKind, DemandStatus, RpcAttemptBudget, acquisition_context, demand_context
from .telegram_demand_coordinator import CoordinatorState, TelegramDemandCoordinator
from .telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkRevision
from .telegram_gateway import (
    TelethonChannelProfileGateway,
    TelethonChatAvatarHistoryGateway,
    TelethonGroupProfileGateway,
    TelethonUserAvatarHistoryGateway,
    TelethonUserProfileGateway,
)
from .telegram_image_download import TelegramImageGateway
from .telegram_read_receipts import TelethonTelegramReadReceiptGateway
from .telegram_rpc_consumers import DemandKind, demand_contract
from .telegram_rpc_recovery import RecoveryObservation, RecoveryObservationEvent, RecoveryStage
from .telegram_rpc_scheduler import (
    AdmissionObserver,
    RpcAdmissionClosedError,
    RpcAdmissionError,
    RpcAdmissionEvent,
    RpcAdmissionEventKind,
    TelegramRpcAdmissionDeferred,
    rpc_attempt_budget,
)
from .telethon_dialog import classify_dialog_type
from .topics.catalog import TopicCatalogRepository
from .transcription_hydration import TranscriptionHydrationHandler
from .update_delivery import UpdateDeliveryRepository

logger = logging.getLogger(__name__)


def _operator_summary_row_factory(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> dict[str, object]:
    description = cursor.description or ()
    return {str(column[0]): row[index] for index, column in enumerate(description)}


def read_operator_summary_snapshot(
    db_path: Path, since_ms: int, *, now_ms: int | None = None
) -> tuple[
    list[dict[str, object]],
    dict[str, object] | None,
    list[dict[str, object]],
    dict[str, object],
]:
    """Read the durable rows needed by the standalone operator summary."""
    conn = open_sync_db_reader(db_path)
    conn.row_factory = _operator_summary_row_factory
    try:
        observations = cast(
            list[dict[str, object]],
            conn.execute(
                "SELECT * FROM runtime_observations WHERE observed_at_ms>=? ORDER BY observed_at_ms,id",
                (since_ms,),
            ).fetchall(),
        )
        hydration_rows = cast(
            list[dict[str, object]],
            conn.execute(
                "SELECT * FROM runtime_observations WHERE kind='hydration.queue_snapshot' AND observed_at_ms>=? "
                "ORDER BY id",
                ((int(time.time() * 1000) if now_ms is None else now_ms) - 6 * 3600 * 1000,),
            ).fetchall(),
        )
        history_row = cast(
            dict[str, object] | None,
            conn.execute(
                "SELECT value FROM daemon_state WHERE key='runtime_observations_history_started_at_ms'"
            ).fetchone(),
        )
        dialog_rows = cast(
            list[dict[str, object]],
            conn.execute("SELECT status,COUNT(*) count FROM synced_dialogs GROUP BY status").fetchall(),
        )
        marker_rows = cast(
            list[dict[str, object]],
            conn.execute(
                "SELECT key,value FROM daemon_state "
                "WHERE key IN ("
                "'runtime_observations_last_cap_truncation_ms',"
                "'runtime_observations_cap_deleted_through_ms',"
                "'runtime_observations_ttl_deleted_through_ms',"
                "'runtime_observations_historical_unknown_through_ms',"
                "'runtime_observations_last_loss_ms',"
                "'runtime_observations_last_queue_full_drops',"
                "'runtime_observations_last_writer_failures'"
                ")"
            ).fetchall(),
        )
    finally:
        conn.close()
    coverage_markers = _operator_coverage_markers(marker_rows, hydration_rows, since_ms)
    return observations, history_row, dialog_rows, coverage_markers


def _operator_coverage_markers(
    marker_rows: list[dict[str, object]], hydration_rows: list[dict[str, object]], since_ms: int
) -> dict[str, object]:
    persisted_markers = {str(row["key"]): row["value"] for row in marker_rows}
    coverage_markers: dict[str, object] = {"hydration_rows": hydration_rows}
    for key in (
        "runtime_observations_cap_deleted_through_ms",
        "runtime_observations_ttl_deleted_through_ms",
        "runtime_observations_historical_unknown_through_ms",
    ):
        if key in persisted_markers:
            coverage_markers[key] = persisted_markers[key]
    cap_ms = persisted_markers.get("runtime_observations_last_cap_truncation_ms")
    if cap_ms is not None:
        coverage_markers["last_cap_truncation_ms"] = cap_ms
    loss_ms = persisted_markers.get("runtime_observations_last_loss_ms")
    if loss_ms is not None:
        coverage_markers["last_loss_ms"] = loss_ms
    if loss_ms is not None and int(str(loss_ms)) >= since_ms:
        coverage_markers["loss_observed"] = True
        coverage_markers["telemetry_gap_ms"] = loss_ms
        queue_full_drops = persisted_markers.get("runtime_observations_last_queue_full_drops")
        writer_failures = persisted_markers.get("runtime_observations_last_writer_failures")
        if queue_full_drops is not None:
            coverage_markers["queue_full_drops"] = int(str(queue_full_drops))
        if writer_failures is not None:
            coverage_markers["writer_failures"] = int(str(writer_failures))
    return coverage_markers


class _DaemonClient(Protocol):
    def update_ring(self) -> UpdateRingPort: ...
    def message_delivery_snapshot(self, channel_id: int | None = None) -> dict[str, object]: ...

    def register_native_write_domain(self, domain: NativeWriteDomain, owner: NativeWriteDomainOwner) -> None: ...

    def bind_peer_access(self, access: PeerAccess) -> None: ...
    def bind_session_lease(self, lease: TelegramSessionLease) -> None: ...

    def capture_image_scope(self) -> ScopeToken | None: ...

    def claim_image_scope(self, token: ScopeToken) -> bool: ...

    def retained_draft_peer(self, dialog_id: int) -> object | None: ...

    async def logout_account(self) -> None: ...
    def account_safety_status(self) -> dict[str, object] | None: ...

    def retained_auth_scope(self) -> TelegramAuthScope | None: ...

    async def prepare_startup_safety(self) -> None: ...

    async def verify_startup_account(self, account_id: int) -> None: ...

    async def fail_startup_recovery(self, error: BaseException | None = None) -> None: ...

    async def maintain_auto_resume(self) -> bool: ...

    def automatic_trial_active(self) -> bool: ...

    def bind_auto_resume_identity(self) -> None: ...

    def set_shutdown_requested(self, stopped: Callable[[], bool]) -> None: ...

    async def finish_startup_auto_resume(self) -> None: ...

    def note_canonical_progress(self) -> None: ...

    async def authorize_account_recovery(self, expected_generation: str, acknowledged: bool) -> None: ...

    def close_update_delivery(self) -> None: ...

    def configure_update_delivery(self, repository: UpdateDeliveryRepository) -> None: ...

    async def start_update_delivery(self, account_id: int) -> None: ...

    async def wait_update_delivery_failure(self) -> None: ...

    def add_event_handler(self, _callback: object, _event: object) -> None: ...

    def remove_event_handler(self, _callback: object) -> None: ...

    def is_connected(self) -> bool: ...

    @property
    def reconnect_event(self) -> asyncio.Event: ...

    async def catch_up(self) -> None: ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def close_rpc_scheduler(self) -> None: ...

    def set_rpc_admission_observer(self, observer: AdmissionObserver | None) -> None: ...

    def set_message_delivery_observer(self, observer: MessageDeliveryObservations | None) -> None: ...

    def set_rpc_request_observer(self, observer: Callable[..., None] | None) -> None: ...

    def rpc_observation_methods(self) -> frozenset[str]: ...

    def set_flood_event_observer(self, observer: Callable[..., None] | None) -> None: ...

    def set_recovery_observer(self, observer: Callable[[RecoveryObservation], None] | None) -> None: ...

    def observe_auto_resume(
        self, stage: RecoveryStage, event: RecoveryObservationEvent, *, elapsed_ms: float | None = None
    ) -> None: ...

    def set_scheduled_continuity_recovery(
        self, callback: Callable[[int | None, str], Awaitable[None]] | None
    ) -> None: ...

    async def get_me(self) -> object: ...

    async def get_input_entity(self, dialog_id: int, /) -> object: ...

    async def get_entity(self, _dialog_id: object) -> object: ...

    async def get_messages(self, *_args: object, **_kwargs: object) -> object: ...

    async def __call__(self, _request: object, **_kwargs: object) -> object: ...


class _ReadPositionDialogLike(Protocol):
    peer: object
    read_inbox_max_id: int | None
    read_outbox_max_id: int | None
    unread_count: int | None


class _ReadPositionsResultLike(Protocol):
    dialogs: Sequence[_ReadPositionDialogLike]


@dataclass(frozen=True, slots=True)
class _ReadPositionMessages:
    messages: tuple[ReceivedMessage, ...]
    scope: ScopeToken
    claim_scope: Callable[[ScopeToken], bool]
    order: int
    reaction_boundary: ReactionObservationBoundary


@dataclass(frozen=True, slots=True)
class _StoredReadPositionState:
    inbox_max: int | None
    unread_observed_at: int | None


class _MeLike(Protocol):
    id: int


@dataclass(frozen=True, slots=True)
class _RpcSchedulerFailureStatus:
    """Health status exposed after the account RPC arbiter fails closed."""

    reason: str
    open: bool = True
    opened_at: int | None = None

    def detail(self) -> str:
        return self.reason


HEARTBEAT_INTERVAL_S: float = 60.0
_EXPIRY_PRUNE_BATCH = 500
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE

_SELECT_READ_POSITION_WORK_SQL = (
    # NULL cursors require bootstrap. Non-NULL inbox cursors are reconciled
    # when the local mirror still has an incoming unread candidate or Telegram's
    # last exact unread count remains positive. This bounds recovery after a
    # missed realtime read update without polling every enrolled dialog.
    "SELECT sd.dialog_id FROM synced_dialogs sd "
    "JOIN full_history_enrollment fhe ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1 "
    "LEFT JOIN dialogs d ON d.dialog_id = sd.dialog_id "
    "WHERE sd.status = 'synced' AND ("
    "sd.read_inbox_max_id IS NULL OR sd.read_outbox_max_id IS NULL "
    "OR COALESCE(d.unread_count, 0) > 0 "
    "OR EXISTS (SELECT 1 FROM messages m "
    "WHERE m.dialog_id = sd.dialog_id AND m.is_deleted = 0 AND m.is_service = 0 "
    "AND m.out = 0 AND m.message_id > COALESCE(sd.read_inbox_max_id, -1))"
    ")"
)


class FeedbackThreadOwner:
    """Own feedback SQLite and its application service on one worker thread."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="feedback-db")
        self._closed = False
        self._conn: sqlite3.Connection | None = None

    @classmethod
    async def open(cls, path: Path) -> FeedbackThreadOwner:
        owner = cls(path)
        try:
            await owner._run(owner._open)
        except BaseException:
            await owner.aclose()
            raise
        return owner

    def _open(self) -> None:
        self._conn = ensure_feedback_schema(self._path)

    def _service(self) -> FeedbackApplicationService:
        assert self._conn is not None
        return FeedbackApplicationService(SQLiteFeedbackStore(self._conn))

    async def _run[T](self, callback: Callable[[], T]) -> T:
        future = asyncio.wrap_future(self._executor.submit(callback))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            while not future.done():
                try:
                    await asyncio.wait({future})
                except asyncio.CancelledError:
                    continue
            future.exception()
            raise

    async def submit_feedback(self, req: Mapping[str, object]) -> dict[str, object]:
        if self._closed:
            raise RuntimeError("feedback owner is closed")
        return await self._run(lambda: self._service().submit_feedback_sync(req))

    async def update_feedback_status(self, req: Mapping[str, object]) -> dict[str, object]:
        if self._closed:
            raise RuntimeError("feedback owner is closed")
        return await self._run(lambda: self._service().update_feedback_status_sync(req))

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._run(self._close)
        finally:
            self._executor.shutdown(wait=False)

    def _close(self) -> None:
        if self._conn is not None:
            try:
                checkpoint_sqlite_connection(self._conn)
            finally:
                self._conn.close()
                self._conn = None


@dataclass(slots=True)
class _SyncMainContext:
    db_path: Path
    conn: sqlite3.Connection
    writer: SQLiteWriter
    feedback_owner: FeedbackThreadOwner
    shutdown_event: asyncio.Event
    shutdown_request: daemon_shutdown.ShutdownRequest
    client: _DaemonClient
    message_fact_refresh_policy: MessageFactRefreshPolicy
    api_server: DaemonAPIServer
    profile_owner: ProfileServiceOwner
    user_profile_port: UserProfilePort
    folder_projection_worker: FolderProjectionWorker
    fact_hydration_worker: MessageFactHydrationWorker
    socket_path: Path
    self_profile_cadence: SQLiteSelfProfileCadence
    mention_indexer: MentionIndexer
    session_lease: ExitStack | None = None
    rpc_observation_sink: RuntimeObservationSink | None = None
    rpc_admission_observer: RpcAdmissionObservationAggregator | None = None
    coordinator: TelegramDemandCoordinator | None = None
    demand_runtime: _DemandRuntime | None = None
    unix_server: asyncio.AbstractServer | None = None
    handler_manager: EventHandlerManager | None = None
    draft_owner: DraftMessageOwner | None = None
    folder_receipt_owner: FolderReceiptOwner | None = None
    folder_command_owner: FolderCommandOwner | None = None
    note_command_owner: ContactNoteCommandOwner | None = None
    note_write_authority: NoteWriteAuthority | None = None
    contact_write_authority: ContactWriteAuthority | None = None
    contact_command_owner: ContactCommandOwner | None = None
    contact_catalogue_refresher: ContactCatalogueRefresher | None = None
    contact_peer_guard: ContactPeerGuard = field(default_factory=ContactPeerGuard)
    note_recovery_token: ScopeToken | None = None
    note_recovery_task: asyncio.Task[object] | None = None
    image_worker: MessageImageWorker | None = None
    image_service: MessageImageService | None = None
    image_sources: ActiveSources | None = None
    image_sources_bound: bool = False
    peer_access: PeerAccess | None = None
    peer_access_bound: bool = False
    scheduled_mutation_fence: ScheduledMutationFence = field(default_factory=ScheduledMutationFence)
    scheduling: SchedulingConfig = field(default_factory=SchedulingConfig)
    media_limits: MediaLimits = field(default_factory=MediaLimits)
    media_public_base_url: str | None = None
    media_wait_seconds: float = 8.0
    background_tasks: set[asyncio.Task[object]] = field(default_factory=set)
    flood_wait_kill_switch_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class _DemandRuntime:
    """Coordinator and daemon-owned dependencies that need shutdown cleanup."""

    coordinator: TelegramDemandCoordinator
    scheduled_reconciler: ScheduledMessageReconciler
    dialog_reconciliation_worker: DialogReconciliationWorker
    dialog_directory: CanonicalDialogDirectory
    message_fact_refresh_deps: MessageFactRefreshDeps
    read_receipt_batch: Callable[[WorkRevision], Awaitable[SliceOutcome]]
    startup_identity: StartupIdentityState
    draft_owner: DraftMessageOwner


@dataclass(frozen=True, slots=True)
class _HistorySyncRuntime:
    """Transport-neutral history workers plus their explicit access probe."""

    full_sync_worker: FullSyncWorker
    delta_sync_worker: DeltaSyncWorker
    access_probe: AccessProbe


@dataclass(frozen=True, slots=True)
class SQLiteSelfProfileCadence:
    """Persist self-profile cadence through the daemon-owned sync database."""

    conn: sqlite3.Connection
    interval_seconds: float
    writer: SQLiteWriter

    def __post_init__(self) -> None:
        if not math.isfinite(self.interval_seconds) or self.interval_seconds <= 0:
            raise ValueError("self-profile interval_seconds must be finite and positive")

    def status(self, now: float) -> DemandStatus:
        """Return the persisted release boundary without changing cadence state."""
        del now
        last_success_at = load_self_profile_last_success_at(self.conn)
        release_at = 0.0 if last_success_at is None else last_success_at + self.interval_seconds
        return DemandStatus(release_at=release_at)

    def business_revision(self) -> str:
        row = cast(
            tuple[str] | None,
            self.conn.execute("SELECT value FROM daemon_state WHERE key='self_profile_generation'").fetchone(),
        )
        return str(int(row[0])) if row is not None else "0"

    async def mark_refreshed(self, completed_at: float) -> str:
        """Commit the successful refresh and its business successor together."""
        return await self.writer.run(lambda conn: save_self_profile_last_success_at(conn, completed_at))


async def _initialize_read_positions(  # noqa: PLR0913
    client: _DaemonClient,
    conn: sqlite3.Connection,
    shutdown_event: asyncio.Event,
    *,
    writer: SQLiteWriter,
    max_dialogs: int | None = None,
    failure_cooldown_seconds: float | None = None,
    batch_size: int | None = None,
    batch_pause_seconds: float | None = None,
    success_recheck_seconds: float | None = None,
    selected: WorkRevision,
) -> SliceOutcome:
    """Reconcile one selected dialog's read state.

    Phase 39.3-02 R4: the same GetPeerDialogsRequest sweep that already
    populates ``read_inbox_max_id`` also populates ``read_outbox_max_id``
    from the same ``Dialog`` object; no additional API endpoint is introduced.

    D-03 LOCKED NULL preservation: if Telethon returns None for either
    cursor on a Dialog, ``apply_read_cursor`` is NOT called for that
    side. The DB cursor stays NULL so Plan 03's header renders
    ``[unknown (sync pending)]`` rather than lying with ``[all read]``.
    NEVER convert None → 0; NEVER call apply_read_cursor with 0 as a
    stand-in. This consistency rule applies symmetrically to inbox AND
    outbox. It tightens Phase 38's inbox-side behaviour (which used
    ``or 0``) — documented behavioural change.

    All writes use monotonic UPDATE — ``MAX(COALESCE(existing, 0), incoming)``
    via the shared primitive — so a live MessageRead / outbox-read event
    that arrives during the bootstrap window cannot be overwritten by a
    stale bootstrap reply (designed race safety, not accidental).
    """
    del batch_size, batch_pause_seconds, failure_cooldown_seconds
    effective_success_recheck_seconds = (
        SchedulingConfig().read_position_reconciliation_seconds
        if success_recheck_seconds is None
        else success_recheck_seconds
    )

    now = int(time.time())
    dialog_id = int(selected.key.target.removeprefix("dialog:"))
    eligible = await writer.run(
        lambda writer_conn: _read_position_selected_is_due(writer_conn, dialog_id, max_dialogs, now=now)
    )
    if not eligible:
        logger.debug("initialize_read_positions — no due rows, skipping")
        return SliceOutcome(selected, SliceOutcomeKind.STALE)

    dialog_ids = [dialog_id]

    outcome = SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
    if shutdown_event.is_set():
        return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
    outcome = await _reconcile_read_position_batch(
        client,
        conn,
        dialog_ids,
        writer=writer,
        success_recheck_seconds=effective_success_recheck_seconds,
        selected=selected,
    )

    logger.info("initialize_read_positions completed dialog_id=%d", dialog_id)
    return outcome


async def _reconcile_read_position_batch(  # noqa: PLR0913
    client: _DaemonClient,
    conn: sqlite3.Connection,
    batch_ids: list[int],
    *,
    writer: SQLiteWriter,
    success_recheck_seconds: float,
    selected: WorkRevision,
) -> SliceOutcome:
    input_peers, _unresolved_ids = await _build_read_position_input_peers(client, batch_ids)
    if input_peers:
        token = client.capture_image_scope()
        if token is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        reservation = await writer.run(lambda owned: _reserve_read_position_observation(owned, selected))
        if reservation is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        order, reaction_boundary = reservation
        request_started_at = int(time.time())
        result = cast(_ReadPositionsResultLike, await client(GetPeerDialogsRequest(peers=input_peers)))
        messages = extract_received_messages(cast(list[object], getattr(result, "messages", [])))
        received = _ReadPositionMessages(messages, token, client.claim_image_scope, order, reaction_boundary)
        success_due_at = int(time.time()) + max(1, math.ceil(success_recheck_seconds))
        _, outcome = await writer.run(
            lambda owned: _apply_read_positions_from_dialogs(
                owned,
                result,
                request_started_at=request_started_at,
                success_due_at=success_due_at,
                selected=selected,
                received=received,
            )
        )
    else:
        outcome = SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)
    return outcome


def _reserve_read_position_observation(
    conn: sqlite3.Connection, selected: WorkRevision
) -> tuple[int, ReactionObservationBoundary] | None:
    with write_transaction(conn):
        dialog_id = int(selected.key.target.removeprefix("dialog:"))
        if repr(_read_position_business_state(conn, dialog_id)) != selected.revision:
            return None
        return allocate_observation_order(conn), allocate_observation_boundary(conn, ReactionAggregateSource.HISTORY)


def _read_position_selected_is_due(
    conn: sqlite3.Connection, dialog_id: int, max_dialogs: int | None, *, now: int
) -> bool:
    if max_dialogs is not None and max_dialogs < 0:
        raise ValueError("max_dialogs must be non-negative")
    due = _SELECT_READ_POSITION_WORK_SQL + (
        " AND (sd.read_position_next_attempt_at IS NULL OR sd.read_position_next_attempt_at <= ?)"
    )
    if max_dialogs is None:
        return conn.execute(due + " AND sd.dialog_id=?", (now, dialog_id)).fetchone() is not None
    if max_dialogs == 0:
        return False
    row = cast(
        tuple[int, int] | None,
        conn.execute(
            "SELECT COALESCE(read_position_next_attempt_at,0), COALESCE(read_position_attempt_count,0) "
            "FROM synced_dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    if row is None or conn.execute(due + " AND sd.dialog_id=?", (now, dialog_id)).fetchone() is None:
        return False
    ahead = due + (
        " AND (COALESCE(sd.read_position_next_attempt_at,0), "
        "COALESCE(sd.read_position_attempt_count,0), sd.dialog_id) < (?, ?, ?) LIMIT 1 OFFSET ?"
    )
    return conn.execute(ahead, (now, row[0], row[1], dialog_id, max_dialogs - 1)).fetchone() is None


async def _build_read_position_input_peers(
    client: _DaemonClient, batch_ids: list[int]
) -> tuple[list[TypeInputDialogPeer], list[int]]:
    input_peers: list[TypeInputDialogPeer] = []
    unresolved_ids: list[int] = []
    for dialog_id in batch_ids:
        try:
            peer = await client.get_input_entity(dialog_id)
            if peer is None:
                unresolved_ids.append(dialog_id)
                continue
            input_peer = cast(TypeInputPeer, peer)
            input_peers.append(InputDialogPeer(peer=input_peer))
        except TelegramRpcThrottled:
            raise
        except (RPCError, TypeError, ValueError) as exc:
            logger.debug("read_pos_bootstrap skip dialog_id=%d error=%s", dialog_id, exc)
            unresolved_ids.append(dialog_id)
    return input_peers, unresolved_ids


def _apply_read_positions_from_dialogs(  # noqa: PLR0913
    conn: sqlite3.Connection,
    result: _ReadPositionsResultLike,
    *,
    request_started_at: int | None = None,
    success_due_at: int | None = None,
    selected: WorkRevision,
    received: _ReadPositionMessages | None = None,
) -> tuple[int, SliceOutcome]:
    """Apply read cursors from a GetPeerDialogsRequest result."""
    filled = 0
    outcome = SliceOutcome(selected, SliceOutcomeKind.STALE)
    with write_transaction(conn):
        dialog_id = int(selected.key.target.removeprefix("dialog:"))
        before = _read_position_business_state(conn, dialog_id)
        if received is not None and not _apply_read_position_messages(conn, dialog_id, received):
            return 0, outcome
        if before is None or repr(before) != selected.revision:
            return 0, outcome
        for dialog in result.dialogs:
            if int(cast(int, telethon_utils.get_peer_id(dialog.peer))) != dialog_id:
                continue
            if _apply_read_position_dialog(
                conn,
                dialog,
                request_started_at=request_started_at,
                success_due_at=success_due_at,
            ):
                filled += 1
        after = _read_position_business_state(conn, dialog_id)
        if after is not None and after != before:
            outcome = SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, repr(after))
        else:
            outcome = SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)
    return filled, outcome


def _apply_read_position_messages(conn: sqlite3.Connection, dialog_id: int, received: _ReadPositionMessages) -> bool:
    if bound_profile_account(conn) != received.scope.scope.account_id or not received.claim_scope(received.scope):
        return False
    persist_received_messages(
        conn,
        received.messages,
        scope=received.scope,
        claim_scope=received.claim_scope,
        observation_order=received.order,
        expected_dialog_id=dialog_id,
        reaction_boundary=received.reaction_boundary,
    )
    return True


def _read_position_business_state(conn: sqlite3.Connection, dialog_id: int) -> tuple[object, ...] | None:
    row = cast(
        Sequence[object] | None,
        conn.execute(
            "SELECT sd.read_inbox_max_id, sd.read_outbox_max_id, COALESCE(d.unread_count,0) "
            "FROM synced_dialogs sd LEFT JOIN dialogs d ON d.dialog_id=sd.dialog_id WHERE sd.dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    return tuple(row) if row is not None else None


def _record_read_reconciliation_event(
    conn: sqlite3.Connection,
    dialog_id: int,
    state: _StoredReadPositionState,
    *,
    wrote_any: bool,
) -> None:
    after_row = cast(
        tuple[int | None, int | None, int | None] | None,
        conn.execute(
            "SELECT sd.read_inbox_max_id, sd.read_outbox_max_id, d.unread_count "
            "FROM synced_dialogs sd LEFT JOIN dialogs d ON d.dialog_id=sd.dialog_id WHERE sd.dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    try:
        record_runtime_observation(
            conn,
            kind="sync.read_reconciliation",
            dialog_id=dialog_id,
            outcome="applied" if wrote_any else "unchanged",
            payload={
                "cursor_before": state.inbox_max,
                "cursor_after": after_row[0] if after_row else None,
                "outbox_after": after_row[1] if after_row else None,
                "unread_after": after_row[2] if after_row else None,
            },
        )
    except Exception:
        logger.exception("runtime_event_record_failed kind=sync.read_reconciliation dialog_id=%d", dialog_id)


def _apply_read_position_dialog(
    conn: sqlite3.Connection,
    dialog: _ReadPositionDialogLike,
    *,
    request_started_at: int | None = None,
    success_due_at: int | None = None,
) -> bool:
    chat_id = int(cast(int, telethon_utils.get_peer_id(dialog.peer)))
    # D-03 LOCKED: None -> skip (preserve NULL). NEVER fold None -> 0; that
    # would lie with [all read] during the bootstrap window. 0 is a valid
    # distinct value (peer/me has read nothing) and is written as-is.
    inbox_max = cast(int | None, getattr(dialog, "read_inbox_max_id", None))
    outbox_max = cast(int | None, getattr(dialog, "read_outbox_max_id", None))
    state = _stored_reconcilable_read_position(conn, chat_id)
    if state is None:
        return False
    wrote_any = False
    if inbox_max is not None and apply_read_cursor(conn, chat_id, "inbox", inbox_max) > 0:
        wrote_any = True
    if outbox_max is not None and apply_read_cursor(conn, chat_id, "outbox", outbox_max) > 0:
        wrote_any = True
    _apply_reconciled_unread_count(
        conn,
        chat_id,
        dialog=dialog,
        state=state,
        inbox_max=inbox_max,
        request_started_at=request_started_at,
    )
    _schedule_read_position_result(
        conn,
        chat_id,
        inbox_max=inbox_max,
        outbox_max=outbox_max,
        success_due_at=success_due_at,
    )
    _record_read_reconciliation_event(conn, chat_id, state, wrote_any=wrote_any)
    return wrote_any


def _stored_reconcilable_read_position(conn: sqlite3.Connection, dialog_id: int) -> _StoredReadPositionState | None:
    row = cast(
        tuple[str, int | None, int | None] | None,
        conn.execute(
            "SELECT sd.status, sd.read_inbox_max_id, d.unread_count_observed_at "
            "FROM synced_dialogs sd "
            "JOIN full_history_enrollment fhe ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1 "
            "LEFT JOIN dialogs d ON d.dialog_id = sd.dialog_id "
            "WHERE sd.dialog_id = ?",
            (dialog_id,),
        ).fetchone(),
    )
    if row is None or row[0] != "synced":
        return None
    return _StoredReadPositionState(inbox_max=row[1], unread_observed_at=row[2])


def _apply_reconciled_unread_count(  # noqa: PLR0913
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    dialog: _ReadPositionDialogLike,
    state: _StoredReadPositionState,
    inbox_max: int | None,
    request_started_at: int | None,
) -> None:
    unread_count = getattr(dialog, "unread_count", None)
    if request_started_at is None or inbox_max is None:
        return
    if not isinstance(unread_count, int) or isinstance(unread_count, bool) or unread_count < 0:
        return
    if state.inbox_max is not None and inbox_max < state.inbox_max:
        return
    if state.unread_observed_at is not None and state.unread_observed_at >= request_started_at:
        return
    apply_reconciled_unread_count(
        conn,
        dialog_id,
        unread_count=unread_count,
        request_started_at=request_started_at,
    )


def _schedule_read_position_result(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    inbox_max: int | None,
    outbox_max: int | None,
    success_due_at: int | None,
) -> None:
    if inbox_max is None or outbox_max is None or success_due_at is None:
        return
    conn.execute(
        "UPDATE synced_dialogs SET read_position_next_attempt_at = ?, "
        "read_position_attempt_count = 0 WHERE dialog_id = ?",
        (success_due_at, dialog_id),
    )


# ---------------------------------------------------------------------------
# Heartbeat — standalone for testability (no nonlocal / closure)
# ---------------------------------------------------------------------------


def _fetch_heartbeat_stats(conn: sqlite3.Connection) -> dict[str, int]:
    stats_rows = cast(
        list[tuple[str, int]],
        conn.execute("SELECT status, COUNT(*) FROM synced_dialogs GROUP BY status").fetchall(),
    )
    return dict(stats_rows)


def _format_heartbeat_eta(sync_start: float, synced: int, total: int, now_mono: float) -> str:
    if synced <= 0 or synced >= total:
        return " eta=done" if synced >= total else ""

    remaining = total - synced
    elapsed = now_mono - sync_start
    secs_per_dialog = elapsed / synced
    eta_secs = int(remaining * secs_per_dialog)
    if eta_secs >= SECONDS_PER_HOUR:
        return f" eta={eta_secs // SECONDS_PER_HOUR}h{(eta_secs % SECONDS_PER_HOUR) // SECONDS_PER_MINUTE}m"
    if eta_secs >= SECONDS_PER_MINUTE:
        return f" eta={eta_secs // SECONDS_PER_MINUTE}m{eta_secs % SECONDS_PER_MINUTE}s"
    return f" eta={eta_secs}s"


async def _log_heartbeat(
    writer: SQLiteWriter,
    client: _DaemonClient,
    sync_start: float,
) -> None:
    """Log heartbeat with sync stats and ETA from sync.db."""
    if logger.isEnabledFor(logging.DEBUG):
        try:
            stats = await writer.run(_fetch_heartbeat_stats)
        except sqlite3.DatabaseError:
            logger.warning("heartbeat_stats_failed", exc_info=True)
            stats = {}
        synced = int(stats.get("synced", 0) or 0)
        syncing = int(stats.get("syncing", 0) or 0)
        total = synced + syncing + int(stats.get("not_synced", 0) or 0)
        logger.debug(
            "heartbeat — connected=%s dialogs=%d/%d%s",
            client.is_connected(),
            synced,
            total,
            _format_heartbeat_eta(sync_start, synced, total, time.monotonic()),
        )
    maybe_log_flood_wait_rollup(logger)


async def _run_daemon_lifetime(ctx: _SyncMainContext) -> None:
    """Keep local refresh and heartbeat work alive beside the coordinator."""
    sync_start = time.monotonic()
    next_draft_prune = sync_start
    next_hydration_snapshot = sync_start + 300
    prune_stall = _PruneStall()
    await _reconcile_initial_profile_history(ctx)
    while not ctx.shutdown_event.is_set():
        await _log_heartbeat(ctx.writer, ctx.client, sync_start)
        if time.monotonic() >= next_draft_prune:
            await ctx.writer.run(_prune_draft_retention)
            next_draft_prune = time.monotonic() + timedelta(hours=1).total_seconds()
        await ctx.mention_indexer.run(ctx.shutdown_event)
        await ctx.writer.run(
            partial(
                _prune_expired_messages,
                scheduling=ctx.scheduling,
                profiles=ctx.mention_indexer.profiles,
                stall=prune_stall,
            )
        )
        if time.monotonic() >= next_hydration_snapshot:
            await _record_hydration_progress(ctx)
            next_hydration_snapshot = time.monotonic() + 300
        if ctx.handler_manager is not None:
            await ctx.handler_manager.refresh_synced_dialogs()
        if ctx.coordinator is not None and not ctx.shutdown_event.is_set():
            await ctx.profile_owner.get().reconcile_history_profiles()
        shutdown_wait = asyncio.create_task(ctx.shutdown_event.wait())
        heartbeat_wait = asyncio.create_task(asyncio.sleep(HEARTBEAT_INTERVAL_S))
        try:
            await asyncio.wait((shutdown_wait, heartbeat_wait), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (shutdown_wait, heartbeat_wait):
                if not task.done():
                    task.cancel()


def _retention_policies(scheduling: SchedulingConfig) -> tuple[RetentionPolicy, ...]:
    return (non_member_policy(timedelta(days=scheduling.message_retention.non_member_days)),)


_PRUNE_STALL_WARNING_S = 60 * 60


@dataclass(slots=True)
class _PruneStall:
    """Since when unchecked messages hold pruning back; one warning an hour."""

    since: float | None = None
    warned_at: float = 0.0

    def blocked(self, now: float) -> None:
        if self.since is None:
            self.since = self.warned_at = now
        elif now - self.warned_at >= _PRUNE_STALL_WARNING_S:
            self.warned_at = now
            logger.warning("message_expiry_waits_for_mention_check blocked_seconds=%d", now - self.since)


def _prune_expired_messages(
    conn: sqlite3.Connection, *, scheduling: SchedulingConfig, profiles: tuple[MentionProfile, ...], stall: _PruneStall
) -> None:
    # A message that is not yet checked can be a mention that must stay.
    if mention_checks_unfinished(conn, profiles):
        stall.blocked(time.monotonic())
        return
    stall.since = None
    result = prune_expired(
        conn,
        _retention_policies(scheduling),
        now=int(time.time()),
        context=scheduling.message_retention.context_messages,
        limit=_EXPIRY_PRUNE_BATCH,
    )
    if result.removed or result.kept:
        logger.info("message_expiry removed=%d kept=%d", result.removed, result.kept)


async def _record_hydration_progress(ctx: _SyncMainContext) -> None:
    paused = ctx.client.account_safety_status() is not None
    observed_ms, snapshots = await ctx.writer.run(partial(_read_hydration_progress, paused=paused))
    for snapshot in snapshots:
        _observe_runtime(
            ctx, "hydration.queue_snapshot", "observed", None, payload=snapshot, observed_at_ms=observed_ms
        )
    logger.info("hydration_progress %s", "; ".join(progress_line(snapshot) for snapshot in snapshots))


def _read_hydration_progress(conn: sqlite3.Connection, *, paused: bool) -> tuple[int, list[dict[str, object]]]:
    observed_ms = int(time.time() * 1000)
    return observed_ms, queue_snapshots(conn, observed_ms // 1000, paused=paused)


def _prune_draft_retention(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        prune_draft_history(conn)
        prune_draft_operation_receipts(conn)


async def _reconcile_initial_profile_history(ctx: _SyncMainContext) -> None:
    if ctx.coordinator is None:
        return
    while not ctx.shutdown_event.is_set():
        if not await ctx.profile_owner.get().reconcile_history_profiles():
            return
        await asyncio.sleep(0)


def _create_tracked_task(  # noqa: PLR0913 - task lifecycle policy is explicit at registration
    ctx: _SyncMainContext,
    coro: Awaitable[object],
    *,
    name: str | None = None,
    critical: bool = False,
    fail_on_cancel: bool = False,
    demand_kind: DemandKind | None = None,
) -> asyncio.Task[object]:
    """Create an asyncio task and track it for shutdown cancellation."""
    concrete_coro = cast(Coroutine[object, object, object], coro)
    started = False

    async def run_with_demand() -> object:
        nonlocal started
        started = True
        if demand_kind is None:
            return await concrete_coro
        with demand_context(demand_kind):
            return await concrete_coro

    task = asyncio.get_running_loop().create_task(run_with_demand(), name=name, context=Context())
    ctx.background_tasks.add(task)

    def _on_done(t: asyncio.Task[object]) -> None:
        if not started:
            concrete_coro.close()
        ctx.background_tasks.discard(t)
        _handle_tracked_task_completion(ctx, t, critical=critical, fail_on_cancel=fail_on_cancel)

    task.add_done_callback(_on_done)
    return task


def _handle_tracked_task_completion(
    ctx: _SyncMainContext, task: asyncio.Task[object], *, critical: bool, fail_on_cancel: bool = False
) -> None:
    """Record and route an exception from a tracked background task."""
    exc = (
        RuntimeError("critical task cancelled unexpectedly")
        if task.cancelled() and fail_on_cancel and not ctx.shutdown_event.is_set()
        else None
        if task.cancelled()
        else task.exception()
    )
    if exc is None:
        return
    _observe_runtime(ctx, "runtime.task_failed", "failed", type(exc).__name__, payload={"task_name": task.get_name()})
    if critical:
        ctx.api_server._ready = False
        ctx.api_server.startup_detail = f"critical background task failed: {task.get_name()}"
        ctx.shutdown_request.request("critical_task_failed")
        logger.critical("critical_background_task_failed name=%s error=%s", task.get_name(), exc, exc_info=exc)
    else:
        logger.error("background_task_failed name=%s error=%s", task.get_name(), exc, exc_info=exc)


def _observe_runtime(  # noqa: PLR0913 - mirrors the bounded runtime-observation contract
    ctx: _SyncMainContext,
    kind: str,
    outcome: str,
    reason_code: str | None,
    *,
    duration_ms: float | None = None,
    payload: Mapping[str, object] | None = None,
    observed_at_ms: int | None = None,
) -> None:
    try:
        sink = ctx.rpc_observation_sink
        if sink is not None:
            sink.record(
                kind=kind,
                outcome=outcome,
                reason_code=reason_code,
                duration_ms=duration_ms,
                payload=payload,
                observed_at_ms=observed_at_ms,
            )
    except Exception:
        logger.exception("runtime_event_record_failed kind=%s", kind)


def _record_rpc_admission(
    observer: RpcAdmissionObservationAggregator,
    event: RpcAdmissionEvent,
    fatal_callback: Callable[[RpcAdmissionEvent], None] | None = None,
) -> None:
    """Persist bounded scheduler outcomes without Telegram request content."""
    if fatal_callback is not None and event.kind is RpcAdmissionEventKind.CLOSED and event.reason == "limiter_failure":
        fatal_callback(event)
    observer.observe(event)


def _mark_rpc_scheduler_failed(
    ctx: _SyncMainContext,
    failure_state: dict[str, str | None],
    event: RpcAdmissionEvent,
) -> None:
    """Fail daemon readiness when the account RPC arbiter closes on error."""
    if failure_state["detail"] is not None:
        return
    detail = "Telegram service is temporarily unavailable; daemon is shutting down"
    failure_state["detail"] = detail
    ctx.api_server._ready = False
    ctx.api_server.startup_detail = detail
    ctx.shutdown_request.request("rpc_scheduler_failed")
    logger.critical(
        "telegram_rpc_scheduler_failed_closed reason=%s source=%s service_class=%s",
        event.reason,
        event.source.value if event.source is not None else None,
        event.service_class.value if event.service_class is not None else None,
    )


async def _monitor_flood_wait_kill_switch(ctx: _SyncMainContext) -> None:
    """Stop acquisition owners while retaining passive delivery and local service."""
    await ctx.flood_wait_kill_switch_event.wait()
    status = flood_wait_kill_switch_status()
    if not status.open:
        return

    logger.critical("flood_wait_kill_switch_stopping_acquisition %s", status.detail())
    producers = [task for task in ctx.background_tasks if task.get_name() == "telegram_demand_coordinator"]
    for task in producers:
        task.cancel()
    await asyncio.gather(*producers, return_exceptions=True)
    observer = ctx.rpc_admission_observer
    if observer is not None:
        observer.flush()


async def _monitor_auto_resume(ctx: _SyncMainContext) -> None:
    """Request full lifecycle reconstruction only when the central gate permits it."""
    while not ctx.shutdown_event.is_set():
        started = time.monotonic()
        _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_EVALUATE_START)
        try:
            restart_due = await ctx.client.maintain_auto_resume()
        except asyncio.CancelledError:
            _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_EVALUATE_CANCELLED, started)
            raise
        except BaseException:
            _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_EVALUATE_FAILED, started)
            raise
        _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_EVALUATE_RETURN, started)
        if ctx.shutdown_event.is_set():
            return
        if restart_due:
            _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_RESTART)
            logger.info("automatic_sync_resume_restarting")
            ctx.shutdown_request.request("auto_resume_restart")
            return
        started = time.monotonic()
        _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_SLEEP_START)
        try:
            await sleep_through_flood(ctx.shutdown_event, 60)
        except asyncio.CancelledError:
            _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_SLEEP_CANCELLED, started)
            raise
        except BaseException:
            _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_SLEEP_FAILED, started)
            raise
        _observe_resume_monitor(ctx, RecoveryObservationEvent.MONITOR_SLEEP_RETURN, started)


def _observe_resume_monitor(
    ctx: _SyncMainContext, event: RecoveryObservationEvent, started: float | None = None
) -> None:
    try:
        observe = getattr(ctx.client, "observe_auto_resume", None)
        if observe is not None:
            observe(
                RecoveryStage.MONITOR,
                event,
                elapsed_ms=(time.monotonic() - started) * 1000 if started is not None else None,
            )
    except Exception:  # noqa: BLE001 - telemetry cannot affect the monitor.
        logger.warning("recovery_monitor_observer_failed")


def _install_flood_wait_kill_switch(config: McpTelegramConfig, event: asyncio.Event) -> None:
    policy_config = config.flood_wait
    configure_flood_wait_kill_switch(
        FloodWaitKillSwitchPolicy(
            enabled=policy_config.kill_switch_enabled,
            window_seconds=policy_config.kill_switch_window_seconds,
            max_events=policy_config.kill_switch_max_events,
            max_wait_seconds=policy_config.kill_switch_max_wait_seconds,
        ),
        event=event,
    )


def _message_fact_refresh_policy_from_config(
    config: McpTelegramConfig, *, scheduling: SchedulingConfig | None = None
) -> MessageFactRefreshPolicy:
    resolved = scheduling or resolve_scheduling_config(config.scheduling)
    return MessageFactRefreshPolicy(
        reaction_max_messages_per_cycle=resolved.message_fact_refresh_reaction_max_messages_per_cycle,
        reaction_detail_max_pages_per_cycle=resolved.reaction_detail_max_pages_per_cycle,
        reaction_detail_cycle_seconds=resolved.reaction_detail_cycle_seconds,
        read_at_max_messages_per_cycle=resolved.message_fact_refresh_read_at_max_messages_per_cycle,
        pause_seconds=resolved.message_fact_refresh_pause_seconds,
        read_at_ttl_seconds=config.freshness.read_receipts.read_at_ttl_seconds,
    )


def _recent_access_cooldown(scheduling: SchedulingConfig) -> int | None:
    return scheduling.access_probe_cooldown_seconds if scheduling.access_probe_enabled else None


def _access_probe_policy_from_scheduling(scheduling: SchedulingConfig) -> AccessProbePolicy:
    return AccessProbePolicy(
        enabled=scheduling.access_probe_enabled,
        cooldown_seconds=scheduling.access_probe_cooldown_seconds,
    )


def _create_telegram_client(
    config: McpTelegramConfig,
    conn: sqlite3.Connection,
    writer: SQLiteWriter,
) -> _DaemonClient:
    """Create the daemon-owned Telethon subclass with account-wide policy."""

    safety_store = make_rpc_safety_store(conn, writer)
    client = cast(
        _DaemonClient,
        create_client(
            catch_up=True,
            config=config,
            safety_store=safety_store,
        ),
    )
    client.configure_update_delivery(UpdateDeliveryRepository(writer))
    return client


async def _build_sync_main_context(shutdown_request: daemon_shutdown.ShutdownRequest) -> _SyncMainContext:
    config = load_config()
    scheduling = resolve_scheduling_config(config.scheduling)
    state_paths = StatePaths.from_state_dir(ensure_private_state_dir(config.state.dir))
    ensure_media_hmac_key(state_paths.state_dir)
    db_path = state_paths.sync_db_path
    async with AsyncExitStack() as cleanup:
        lease = ExitStack()
        cleanup.enter_context(lease)
        session_proof = lease.enter_context(telegram_session_lease(state_paths.state_dir))
        bootstrap = asyncio.create_task(
            asyncio.to_thread(_bootstrap_sync_database, db_path, state_paths.state_dir, config)
        )
        cancelled = False
        while not bootstrap.done():
            try:
                await asyncio.wait({bootstrap})
            except asyncio.CancelledError:
                cancelled = True
        bootstrap.result()
        if cancelled:
            raise asyncio.CancelledError
        writer = await SQLiteWriter.open(db_path)
        cleanup.push_async_callback(writer.aclose)
        conn = open_sync_db_reader(db_path)
        cleanup.callback(conn.close)
        ctx = await _compose_sync_main_context(
            config,
            scheduling,
            state_paths,
            writer,
            conn,
            session_proof=session_proof,
            cleanup=cleanup,
            shutdown_request=shutdown_request,
        )
        ctx.session_lease = lease
        cleanup.pop_all()
        return ctx


def _bootstrap_sync_database(db_path: Path, state_dir: Path, config: McpTelegramConfig) -> None:
    """Finish schema and legacy work before opening the runtime write owner."""
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        migrate_legacy_databases(
            conn,
            state_dir,
            telemetry_retention_ttl_seconds=config.telemetry.retention_ttl_seconds,
        )
        enable_runtime_writes(conn)
        startup_now_ms = int(time.time() * 1000)
        with write_transaction(conn):
            initialize_runtime_observation_coverage(conn, now_ms=startup_now_ms)
        while True:
            result = _prune_runtime_observations_batch(
                conn,
                ttl_seconds=config.telemetry.retention_ttl_seconds,
                row_cap=config.telemetry.runtime_observations.row_cap,
                now_ms=startup_now_ms,
            )
            if not result.has_more:
                break
        with write_transaction(conn):
            record_runtime_observation(conn, kind="runtime.started", outcome="observed")
        prepare_dm_deletion_reconciliation(conn)
        unregistered = count_unregistered_marks(conn, _retention_policies(resolve_scheduling_config(config.scheduling)))
        if unregistered:
            logger.warning("message_expiry_marks_unregistered_policy count=%d", unregistered)
    finally:
        conn.close()


async def _compose_sync_main_context(  # noqa: PLR0913, PLR0914, PLR0915 - composition root wires daemon-owned services
    config: McpTelegramConfig,
    scheduling: SchedulingConfig,
    state_paths: StatePaths,
    writer: SQLiteWriter,
    conn: sqlite3.Connection,
    *,
    session_proof: TelegramSessionLease,
    cleanup: AsyncExitStack,
    shutdown_request: daemon_shutdown.ShutdownRequest,
) -> _SyncMainContext:
    db_path = state_paths.sync_db_path

    # feedback.db has its own thread-owned connection and drains before shutdown.
    feedback_db_path = state_paths.feedback_db_path
    feedback_owner = await FeedbackThreadOwner.open(feedback_db_path)
    cleanup.push_async_callback(feedback_owner.aclose)
    feedback_service = feedback_owner
    logger.info("feedback.db ready at %s", feedback_db_path)

    shutdown_event = shutdown_request.event
    flood_wait_kill_switch_event = asyncio.Event()
    _install_flood_wait_kill_switch(config, flood_wait_kill_switch_event)

    client = _create_telegram_client(config, conn, writer)
    client.set_shutdown_requested(shutdown_event.is_set)
    rpc_observation_sink: RuntimeObservationSink | None = None

    async def close_client_and_observations() -> None:
        try:
            await _disconnect_telegram(client)
        finally:
            if rpc_observation_sink is not None:
                await rpc_observation_sink.aclose()

    cleanup.push_async_callback(client.close_rpc_scheduler)
    cleanup.push_async_callback(close_client_and_observations)
    client.bind_session_lease(session_proof)
    rpc_scheduler_failure: dict[str, str | None] = {"detail": None}

    def health_status() -> DaemonHealthStatus:
        if writer.failure is not None:
            return _RpcSchedulerFailureStatus("SQLite write owner is unavailable")
        if rpc_scheduler_failure["detail"] is not None:
            return _RpcSchedulerFailureStatus(rpc_scheduler_failure["detail"])
        safety = client.account_safety_status()
        if safety is not None:
            return _RpcSchedulerFailureStatus(str(safety["reason"]))
        return flood_wait_kill_switch_status()

    folder_repository = SQLiteFolderSnapshotRepository(conn)
    folder_refresher = FolderRefresher(
        TelethonTelegramFolderGateway(cast(FolderClient, client)),
        folder_repository,
        writer=writer,
        auth_scope=client.retained_auth_scope,
        capture_scope=client.capture_image_scope,
        claim_scope=client.claim_image_scope,
    )
    group_profile_port = TelethonGroupProfileGateway(client)
    from .folders.references import read_folder_reference

    reference_db_row = cast(tuple[int, str, str], conn.execute("PRAGMA database_list").fetchone())
    reference_db_path = Path(reference_db_row[2])

    def retained_reference(dialog_id: int) -> object:
        with closing(open_sync_db_reader(reference_db_path)) as reader:
            return read_folder_reference(reader, dialog_id, client.retained_auth_scope())

    user_profile_port = TelethonUserProfileGateway(client, retained_reference=retained_reference)
    folder_receipts = FolderReceiptOwner(writer, client)
    client.register_native_write_domain(
        "folder",
        NativeWriteDomainOwner(
            folder_receipts.verify_request,
            folder_receipts.bind_attempt,
            folder_receipts.record_wire_outcome,
            folder_receipts.validate_binding,
            folder_receipts.recover_binding,
            folder_receipts.preclaim,
            folder_receipts.notify_terminal,
        ),
    )
    note_authority = NoteWriteAuthority(
        writer,
        client.retained_auth_scope,
        user_profile_port.get_user_reference,
        capture_scope=client.capture_image_scope,
        claim_scope=client.claim_image_scope,
    )
    client.register_native_write_domain("contact_note", note_authority.domain)
    contact_authority = ContactWriteAuthority(
        writer,
        client.retained_auth_scope,
        user_profile_port.get_user_reference,
        capture_scope=client.capture_image_scope,
        claim_scope=client.claim_image_scope,
    )
    client.register_native_write_domain("contact", contact_authority.domain)
    contact_refresher = ContactCatalogueRefresher(
        cast(ContactCatalogueClient, client),
        conn,
        writer,
        capture_scope=client.capture_image_scope,
        claim_scope=client.claim_image_scope,
    )
    channel_profile_port = TelethonChannelProfileGateway(client, retained_reference=retained_reference)
    user_avatar_history_port = TelethonUserAvatarHistoryGateway(client)
    chat_avatar_history_port = TelethonChatAvatarHistoryGateway(client)

    async def logout_account() -> None:
        try:
            await client.logout_account()
        finally:
            if client.retained_auth_scope() is None:
                api_server._ready = False
                api_server.self_id = None
                api_server.self_profile = None
                await api_server._publish_auth_scope(None)

    api_policy = DaemonApiPolicy(
        read_at_ttl_seconds=config.freshness.read_receipts.read_at_ttl_seconds,
        deleted_message_visibility_seconds=config.freshness.inbox.deleted_message_visibility_seconds,
        entity_detail_ttl_seconds=config.freshness.entities.detail_ttl_seconds,
        user_directory_ttl_seconds=config.freshness.entities.user_directory_ttl_seconds,
        group_directory_ttl_seconds=config.freshness.entities.group_directory_ttl_seconds,
        resolver_enrichment_ttl_seconds=config.freshness.entities.resolver_enrichment_ttl_seconds,
        folder_snapshot_stale_after_seconds=config.scheduling.folder_projection.stale_threshold_seconds,
        telemetry=config.telemetry,
        slow_request_seconds=config.logging.daemon_api_slow_request_seconds,
        draft_response_budget_bytes=config.response.draft_response_budget_bytes,
        context_messages=config.scheduling.message_retention.context_messages,
        mention_profiles=config.mentions.profiles,
        entity_profile=RefreshLimits(
            foreground_resolve_seconds=config.entity_profile.foreground_resolve_seconds,
            foreground_refresh_wait_seconds=config.entity_profile.foreground_refresh_wait_seconds,
            per_rpc_seconds=config.entity_profile.rpc_timeout_seconds,
            whole_refresh_seconds=config.entity_profile.refresh_timeout_seconds,
        ),
        full_user_pair_enabled=config.entity_profile.full_user_pair_enabled,
        automatic_group_history=config.scheduling.automatic_group_history,
    )
    profile_owner = ProfileServiceOwner(
        conn,
        writer,
        client,
        ProfileIdentity(),
        request_log_suffix,
        telethon_utils.get_peer_id,
        api_policy.entity_detail_ttl_seconds,
        api_policy.entity_profile,
        api_policy.full_user_pair_enabled,
        group_profile_port,
        user_profile_port,
        channel_profile_port,
        user_avatar_history_port,
        chat_avatar_history_port,
    )

    folder_read_lock = asyncio.Lock()
    api_server = DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        shutdown_request.request,
        feedback_service,
        db_path,
        writer=writer,
        message_delivery_snapshot=client.message_delivery_snapshot,
        hydration_requester=lambda hydration_conn, dialog_id, due_at: reconcile_fact_hydration_jobs_for_dialog(
            hydration_conn,
            dialog_id,
            due_at=due_at,
            priority=HydrationPriority.BACKFILL,
        ),
        folder_projection_reproject=lambda: _ensure_folder_projection(db_path, writer, folder_read_lock),
        group_profile_port=group_profile_port,
        user_profile_port=user_profile_port,
        channel_profile_port=channel_profile_port,
        user_avatar_history_port=user_avatar_history_port,
        chat_avatar_history_port=chat_avatar_history_port,
        policy=api_policy,
        profile_owner=profile_owner,
        health_status=health_status,
        transport_connected=client.is_connected,
        account_safety_status=client.account_safety_status,
        account_recovery=client.authorize_account_recovery,
        account_logout=logout_account,
    )
    cleanup.push_async_callback(profile_owner.shutdown)
    cleanup.push_async_callback(api_server.shutdown)
    socket_path = state_paths.daemon_socket_path
    socket_path.unlink(missing_ok=True)
    old_umask = os.umask(0o177)
    try:
        unix_server = await asyncio.start_unix_server(
            api_server.handle_client,
            path=str(socket_path),
            limit=REQUEST_LIMIT,
        )
    finally:
        os.umask(old_umask)
        socket_path.chmod(0o600)
    cleanup.callback(socket_path.unlink, missing_ok=True)
    cleanup.push_async_callback(unix_server.wait_closed)
    cleanup.callback(unix_server.close)
    logger.info("daemon API listening on %s (not ready yet)", socket_path)
    rpc_observation_sink = RuntimeObservationSink(
        db_path,
        writer=writer,
        retention_ttl_seconds=config.telemetry.retention_ttl_seconds,
        policy=config.telemetry.runtime_observations,
    )
    rpc_observation_sink.attach_update_ring(client.update_ring())
    rpc_admission_observer = RpcAdmissionObservationAggregator(
        rpc_observation_sink,
        policy=config.telemetry.runtime_observations,
        method_names=client.rpc_observation_methods(),
    )
    api_server.bind_runtime_observation_sink(rpc_observation_sink)
    api_server.bind_profile_observer(rpc_admission_observer)
    ctx = _SyncMainContext(
        db_path=db_path,
        conn=conn,
        writer=writer,
        feedback_owner=feedback_owner,
        shutdown_event=shutdown_event,
        shutdown_request=shutdown_request,
        client=client,
        message_fact_refresh_policy=_message_fact_refresh_policy_from_config(config, scheduling=scheduling),
        api_server=api_server,
        profile_owner=profile_owner,
        user_profile_port=user_profile_port,
        folder_projection_worker=FolderProjectionWorker(
            folder_refresher,
            folder_repository,
            shutdown_event,
            config.scheduling.folder_projection,
            writer=writer,
        ),
        folder_receipt_owner=folder_receipts,
        note_write_authority=note_authority,
        contact_write_authority=contact_authority,
        contact_catalogue_refresher=contact_refresher,
        fact_hydration_worker=MessageFactHydrationWorker(
            client,
            conn,
            shutdown_event,
            writer=writer,
            handlers=(
                MediaFactHydrationHandler(batch_size=scheduling.fact_hydration.batch_size),
                RichCompositionHydrationHandler(batch_size=scheduling.fact_hydration.batch_size),
                TranscriptionHydrationHandler(
                    recheck_delay_seconds=scheduling.fact_hydration.transcription_recheck_delay_seconds,
                ),
            ),
            interval_seconds=scheduling.fact_hydration.interval_seconds,
            max_requests_per_cycle=scheduling.fact_hydration.max_requests_per_cycle,
            max_jobs_per_cycle=scheduling.fact_hydration.max_jobs_per_cycle,
            pause_between_requests_seconds=scheduling.fact_hydration.pause_between_requests_seconds,
            retry_delay_seconds=scheduling.fact_hydration.retry_delay_seconds,
            circuit_retry_seconds=scheduling.fact_hydration.circuit_retry_seconds,
            max_attempts=scheduling.fact_hydration.max_attempts,
            backfill_debt_limit=scheduling.fact_hydration.backfill_debt_limit,
        ),
        socket_path=socket_path,
        self_profile_cadence=SQLiteSelfProfileCadence(
            conn,
            scheduling.self_profile_refresh_seconds,
            writer,
        ),
        rpc_observation_sink=rpc_observation_sink,
        rpc_admission_observer=rpc_admission_observer,
        unix_server=unix_server,
        scheduling=scheduling,
        mention_indexer=MentionIndexer(writer, db_path, config.mentions.profiles),
        media_limits=MediaLimits(
            max_bytes=config.media.max_bytes,
            ttl_seconds=config.media.ttl_seconds,
            max_total_bytes=config.media.max_total_bytes,
        ),
        media_public_base_url=config.media.public_base_url,
        media_wait_seconds=config.media.wait_seconds,
        flood_wait_kill_switch_event=flood_wait_kill_switch_event,
    )
    folder_receipts.bind_terminal_offer(partial(_offer_folder_verification, ctx))

    client.set_rpc_admission_observer(
        partial(
            _record_rpc_admission,
            rpc_admission_observer,
            fatal_callback=partial(_mark_rpc_scheduler_failed, ctx, rpc_scheduler_failure),
        )
    )
    client.set_rpc_request_observer(rpc_admission_observer.observe_rpc_event)
    client.set_message_delivery_observer(rpc_admission_observer.delivery)
    client.set_flood_event_observer(rpc_admission_observer.observe_flood_wait)
    recovery_observer = RecoveryObservationAdapter(
        rpc_observation_sink,
        summary_interval_seconds=config.telemetry.runtime_observations.rpc_summary_interval_seconds,
    )
    client.set_recovery_observer(recovery_observer.observe)
    return ctx


async def _ensure_folder_projection(db_path: Path, writer: SQLiteWriter, read_lock: asyncio.Lock) -> int | None:
    def read_expiry() -> int | None:
        with closing(open_sync_db_reader(db_path)) as reader:
            return SQLiteFolderSnapshotRepository(reader).next_mute_expiry()

    async with read_lock:
        task = asyncio.create_task(asyncio.to_thread(read_expiry))
        try:
            expiry = await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()
            raise
    now = int(time.time())
    if expiry is None or now < expiry:
        return None
    return await writer.run(lambda conn: SQLiteFolderSnapshotRepository(conn).ensure_mute_projection(now=now))


async def _connect_telegram(ctx: _SyncMainContext) -> bool:
    if ctx.shutdown_event.is_set():
        return False
    try:
        ctx.api_server.startup_detail = "connecting to Telegram"
        _ = ctx.api_server.startup_detail
        await ctx.client.prepare_startup_safety()
        if ctx.shutdown_event.is_set():
            return False
        await ctx.client.connect()
    except (TimeoutError, OSError) as exc:
        await ctx.client.fail_startup_recovery(exc)
        ctx.api_server.startup_detail = f"connection failed: {exc}"
        logger.exception("sync-daemon connection failed: %s", exc)
        retained_scope = ctx.client.retained_auth_scope()
        if retained_scope is not None:
            ctx.api_server.self_id = retained_scope.account_id
            await ctx.api_server._publish_auth_scope(retained_scope)
            ctx.api_server._ready = True
        await ctx.shutdown_event.wait()
        return False
    except (TelegramRpcThrottled, RpcAdmissionError) as exc:
        await ctx.client.fail_startup_recovery()
        ctx.api_server.startup_detail = f"Telegram admission unavailable: {exc}"
        ctx.api_server._ready = False
        retained_scope = ctx.client.retained_auth_scope()
        if retained_scope is not None:
            ctx.api_server.self_id = retained_scope.account_id
            await ctx.api_server._publish_auth_scope(retained_scope)
            ctx.api_server._ready = True
        logger.warning("sync-daemon Telegram admission unavailable: %s", exc)
        await ctx.shutdown_event.wait()
        return False

    logger.info("sync-daemon started — connected=%s", ctx.client.is_connected())
    return True


async def _acquire_startup_identity_before_updates(
    ctx: _SyncMainContext,
    directory: CanonicalDialogDirectory,
) -> StartupIdentityState:
    """Run the established classified startup identity path while updates wait."""
    startup = StartupIdentityState.begin()
    recovery_trial = ctx.client.automatic_trial_active()

    async def publish(profile: object, account_id: int) -> None:
        await directory.bind_account_id(account_id)
        await _publish_startup_identity(ctx, profile, account_id)

    async def get_verified_self() -> object:
        profile = await ctx.client.get_me()
        account_id = getattr(profile, "id", None)
        if type(account_id) is not int or account_id < 1:
            raise RuntimeError("startup Telegram account identity is invalid")
        await ctx.client.verify_startup_account(account_id)
        await _bind_peer_access(ctx)
        return profile

    adapter = SelfProfileMaintenanceDemandAdapter(
        SelfProfileMaintenanceDependencies(
            cadence=ctx.self_profile_cadence,
            get_me=get_verified_self,
            update_profile=lambda profile: _update_self_profile(ctx.api_server, cast(_MeLike, profile)),
            startup=startup,
            publish_startup_identity=publish,
        ),
        account_id=None,
    )
    limit = demand_contract(DemandKind.SELF_PROFILE_MAINTENANCE).max_rpc_attempts_per_slice
    if limit is None:
        raise RuntimeError("startup identity has no RPC attempt bound")
    budget = RpcAttemptBudget(1 if recovery_trial else limit)
    deadline = asyncio.get_running_loop().time() + startup.remaining(time.time())
    try:
        if recovery_trial:
            ctx.client.bind_auto_resume_identity()
        with demand_context(DemandKind.SELF_PROFILE_MAINTENANCE, deadline=deadline):
            async with asyncio.timeout_at(deadline):
                while startup.pending:
                    if ctx.shutdown_event.is_set():
                        raise asyncio.CancelledError
                    await _run_startup_identity_slice(adapter, budget, ctx.shutdown_event)
    except TimeoutError:
        startup.fail("startup identity deadline expired")
    startup.result()
    return startup


async def _acquire_identity_or_hold(
    ctx: _SyncMainContext, directory: CanonicalDialogDirectory
) -> StartupIdentityState | None:
    trial = ctx.client.automatic_trial_active()
    try:
        return await _acquire_startup_identity_before_updates(ctx, directory)
    except (StartupIdentityUnavailableError, TelegramRpcThrottled, RpcAdmissionError) as exc:
        if not trial:
            raise
        cause = exc.__cause__ if isinstance(exc.__cause__, (TimeoutError, OSError)) else None
        await ctx.client.fail_startup_recovery(cause)
        ctx.api_server.startup_detail = "Telegram identity unavailable during recovery"
        ctx.api_server._ready = False
        retained_scope = ctx.client.retained_auth_scope()
        if retained_scope is not None:
            ctx.api_server.self_id = retained_scope.account_id
            await ctx.api_server._publish_auth_scope(retained_scope)
            ctx.api_server._ready = True
        await ctx.shutdown_event.wait()
        return None


async def _run_startup_identity_slice(
    adapter: SelfProfileMaintenanceDemandAdapter,
    budget: RpcAttemptBudget,
    shutdown_event: asyncio.Event,
) -> None:
    """Run one startup identity slice and handle admission backoff."""
    try:
        await adapter.run_startup(budget)
    except TelegramRpcAdmissionDeferred as exc:
        if await sleep_through_flood(shutdown_event, exc.retry_after_seconds or 1):
            raise asyncio.CancelledError from None
    except TelegramRpcThrottled as exc:
        if exc.latched:
            raise
        if await sleep_through_flood(shutdown_event, exc.retry_after_seconds or 1):
            raise asyncio.CancelledError from None
    except RpcAdmissionClosedError:
        raise
    else:
        await asyncio.sleep(0)


async def _wait_for_startup_identity(
    startup: StartupIdentityState,
    shutdown_event: asyncio.Event,
) -> StartupIdentityResult:
    """Wait for coordinator publication, shutdown, or the contract-derived bound."""
    settled_wait = asyncio.create_task(startup.done_event.wait())
    shutdown_wait = asyncio.create_task(shutdown_event.wait())
    expiry_wait = asyncio.create_task(asyncio.sleep(startup.remaining(time.time())))
    try:
        await asyncio.wait(
            (settled_wait, shutdown_wait, expiry_wait),
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for task in (settled_wait, shutdown_wait, expiry_wait):
            if not task.done():
                task.cancel()

    if shutdown_event.is_set():
        raise asyncio.CancelledError
    if startup.done_event.is_set():
        return startup.result()
    startup.fail("startup identity deadline expired")
    return startup.result()


async def _prime_runtime(ctx: _SyncMainContext) -> None:
    """Wait for coordinator-owned startup identity before enabling readers."""
    if ctx.shutdown_event.is_set():
        return
    if ctx.coordinator is None or ctx.demand_runtime is None:
        raise RuntimeError("demand runtime is unavailable")
    ctx.api_server.startup_detail = "fetching account info"
    _ = ctx.api_server.startup_detail

    ctx.coordinator.offer(DemandKind.SELF_PROFILE_MAINTENANCE)
    identity = await _wait_for_startup_identity(ctx.demand_runtime.startup_identity, ctx.shutdown_event)
    assert ctx.api_server.self_id is not None
    assert ctx.api_server.self_id == identity.account_id
    # The directory's account fence is durable and must settle before event
    # ownership and API readiness can expose the authenticated account.
    await ctx.demand_runtime.dialog_directory.bind_account_id(ctx.api_server.self_id)
    assert ctx.handler_manager is not None
    ctx.handler_manager.set_self_id(ctx.api_server.self_id)
    logger.info("daemon self_id cached: %s", ctx.api_server.self_id)

    ctx.api_server.startup_detail = "refreshing Telegram folders"
    ctx.coordinator.offer(DemandKind.FOLDER_SNAPSHOT)

    # Normalize old DM direction once the durable account identity is known.
    try:
        count = await ctx.writer.run(lambda conn: _backfill_outgoing_dm(conn, identity.account_id))
        if count > 0:
            logger.info("backfilled out=1 on %d historical outgoing DM rows", count)
    except Exception:
        logger.warning("out=1 backfill skipped — non-fatal", exc_info=True)

    if ctx.shutdown_event.is_set():
        return
    ctx.api_server._ready = True
    logger.info("daemon ready — serving requests on %s", ctx.socket_path)


def _backfill_outgoing_dm(conn: sqlite3.Connection, self_id: int) -> int:
    with write_transaction(conn):
        if bound_profile_account(conn) != self_id:
            raise ValueError("outgoing normalization requires the bound account")
        receipt = cast(
            tuple[str, ...] | None,
            conn.execute("SELECT value FROM daemon_state WHERE key='outgoing_dm_normalized_v1'").fetchone(),
        )
        if receipt is not None and receipt[0] == str(self_id):
            return 0
        count = conn.execute(
            "UPDATE messages SET out = 1 WHERE out = 0 AND dialog_id > 0 AND sender_id = ? "
            "AND (dialog_id != ? OR NOT EXISTS (SELECT 1 FROM message_forwards f "
            "WHERE f.dialog_id = messages.dialog_id AND f.message_id = messages.message_id))",
            (self_id, self_id),
        ).rowcount
        conn.execute(
            "INSERT INTO daemon_state(key,value) VALUES('outgoing_dm_normalized_v1',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(self_id),),
        )
        return count


def _offer_startup_demands(ctx: _SyncMainContext) -> None:
    """Wake all durable startup slices through the process-wide coordinator."""
    if ctx.coordinator is None:
        raise RuntimeError("demand coordinator is unavailable")
    for kind in (
        DemandKind.FULL_SYNC_DM_ENROLLMENT,
        DemandKind.DIALOG_BOOTSTRAP,
        DemandKind.FULL_SYNC_PAGE,
        DemandKind.READ_RECEIPT_BATCH,
        DemandKind.DRAFT_SNAPSHOT,
        DemandKind.TOPIC_SNAPSHOT,
    ):
        ctx.coordinator.offer(kind)


def capture_auth_scope(profile: object, client: object) -> TelegramAuthScope | None:
    """Read account and primary permanent-session identity without an RPC."""
    account_id = getattr(profile, "id", None)
    session = getattr(client, "session", None)
    dc_id = getattr(session, "dc_id", None)
    auth_key = getattr(session, "auth_key", None)
    auth_key_id = getattr(auth_key, "key_id", None)
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value <= 0
        for value in (account_id, dc_id, auth_key_id)
    ):
        return None
    account_id = cast(int, account_id)
    dc_id = cast(int, dc_id)
    auth_key_id = cast(int, auth_key_id)
    try:
        return TelegramAuthScope(
            version=AUTH_SCOPE_VERSION,
            account_id=account_id,
            dc_id=dc_id,
            auth_key_id=auth_key_id,
        )
    except ValueError:
        return None


async def _update_self_profile(api_server: DaemonAPIServer, me: _MeLike) -> None:
    """Atomically replace the account identity exposed to local readers."""
    self_id = int(me.id)
    api_server.self_id = self_id
    premium = getattr(me, "premium", None)
    if isinstance(me, User):
        premium = bool(premium)
    api_server.self_profile = {
        "id": self_id,
        "first_name": getattr(me, "first_name", None),
        "last_name": getattr(me, "last_name", None),
        "username": getattr(me, "username", None),
        "premium": premium if type(premium) is bool else None,
    }
    await api_server._publish_auth_scope(capture_auth_scope(me, api_server._client))


async def _publish_startup_identity(ctx: _SyncMainContext, profile: object, account_id: int) -> None:
    """Publish all startup identity facts before waking the readiness waiter."""
    await _update_self_profile(ctx.api_server, cast(_MeLike, profile))
    if ctx.api_server.self_id != account_id:
        raise RuntimeError("published startup account does not match verified identity")
    if ctx.coordinator is not None:
        _start_note_receipt_recovery(ctx)


async def _update_verified_self_profile(ctx: _SyncMainContext, profile: object) -> None:
    await _update_self_profile(ctx.api_server, cast(_MeLike, profile))
    scope = ctx.client.retained_auth_scope()
    if scope is not None and ctx.api_server._auth_scope == scope and ctx.coordinator is not None:
        _start_note_receipt_recovery(ctx)


def _build_message_fact_refresh_dependencies(ctx: _SyncMainContext) -> MessageFactRefreshDeps:
    conn = open_sync_db_reader(ctx.db_path)
    read_at_callback: Callable[[Mapping[str, object]], None] | None = None
    reaction_callback: Callable[[str, str], None] | None = None
    sink = ctx.rpc_observation_sink
    if sink is not None:

        def record_read_at_cycle(payload: Mapping[str, object]) -> None:
            result_count = sum(int(cast(int, payload.get(name, 0))) for name in ("complete", "missing", "unavailable"))
            sink.record(
                kind="message_fact.read_at",
                outcome="completed",
                result_count=result_count,
                payload=payload,
            )

        read_at_callback = record_read_at_cycle

        def record_reaction_observation(kind: str, outcome: str) -> None:
            sink.record(kind=kind, outcome=outcome)

        reaction_callback = record_reaction_observation

    return MessageFactRefreshDeps(
        conn,
        ReactionDetailRefresher(
            conn,
            TelethonTelegramReactionGateway(ctx.client),
            writer=ctx.writer,
            policy=ReactionDetailPolicy(
                unavailable_retry_seconds=ctx.scheduling.reaction_detail_unavailable_retry_seconds,
            ),
            observation_sink=reaction_callback,
        ),
        TelethonTelegramReadReceiptGateway(ctx.client),
        read_at_observer=read_at_callback,
        writer=ctx.writer,
    )


def _build_demand_runtime(
    ctx: _SyncMainContext,
    history_runtime: _HistorySyncRuntime,
    dialog_directory: CanonicalDialogDirectory,
    startup_identity: StartupIdentityState,
) -> _DemandRuntime:
    """Build the exhaustive durable coordinator after event handlers exist."""
    if ctx.handler_manager is None:
        raise RuntimeError("event handlers must be constructed before demand composition")
    entity_service = ctx.profile_owner.get()
    entity_refresh_coordinator = entity_service.refresh_coordinator
    if entity_refresh_coordinator is None:
        raise RuntimeError("entity profile refresh coordinator is unavailable")

    message_fact_refresh_deps = _build_message_fact_refresh_dependencies(ctx)
    scheduled_reconciler = ScheduledMessageReconciler(
        ctx.client,
        ctx.conn,
        ctx.shutdown_event,
        writer=ctx.writer,
        policy=ScheduledReconciliationPolicy(
            activity_rpc_timeout_seconds=ctx.scheduling.activity_rpc_timeout_seconds,
        ),
        mutation_fence=ctx.scheduled_mutation_fence,
    )
    if ctx.api_server.self_id is not None:
        scheduled_reconciler.bind_account_id(ctx.api_server.self_id)
    dialog_reconciliation_worker = DialogReconciliationWorker(
        ctx.client,
        ctx.conn,
        ctx.shutdown_event,
        writer=ctx.writer,
        profile_owner_account_id=ctx.api_server.self_id,
        access_loss_observer=partial(_observe_access_loss, ctx.rpc_admission_observer),
    )

    async def read_receipt_batch(selected: WorkRevision) -> SliceOutcome:
        return await _initialize_read_positions(
            ctx.client,
            ctx.conn,
            ctx.shutdown_event,
            writer=ctx.writer,
            max_dialogs=ctx.scheduling.read_position_reconciliation_max_dialogs_per_pass,
            failure_cooldown_seconds=ctx.scheduling.read_position_reconciliation_failure_cooldown_seconds,
            batch_size=ctx.scheduling.read_position_reconciliation_batch_size,
            batch_pause_seconds=ctx.scheduling.read_position_reconciliation_batch_pause_seconds,
            success_recheck_seconds=ctx.scheduling.read_position_reconciliation_seconds,
            selected=selected,
        )

    async def publish_startup_identity(profile: object, account_id: int) -> None:
        await _publish_startup_identity(ctx, profile, account_id)
        scheduled_reconciler.bind_account_id(account_id)

    draft_owner = ctx.draft_owner
    if draft_owner is None:
        raise RuntimeError("draft owner must be registered before demand composition")

    account_id = ctx.api_server.self_id
    if account_id is None:
        raise RuntimeError("demand composition requires the verified startup account")
    ctx.fact_hydration_worker.bind_account_id(account_id)
    image_directory = ctx.db_path.parent / "message-media"
    image_sources = ActiveSources()
    image_scope = ImageScope(ctx.client.capture_image_scope, ctx.client.claim_image_scope, image_sources)
    membership_observer = ctx.rpc_admission_observer
    image_worker = MessageImageWorker(
        ctx.conn,
        ctx.writer,
        image_directory,
        image_scope,
        cast(TelegramImageGateway, ctx.client),
        membership_observer=(
            lambda counts: membership_observer.observe_membership(counts.as_observation(), source="message_membership")
        )
        if membership_observer is not None
        else None,
        limits=ctx.media_limits,
    )

    def offer_image() -> None:
        if ctx.coordinator is not None:
            ctx.coordinator.offer(DemandKind.MESSAGE_MEDIA_ACQUISITION)

    image_service = MessageImageService(
        ctx.conn,
        ctx.writer,
        image_directory,
        image_scope,
        offer_image,
        options=MediaServiceOptions(
            limits=ctx.media_limits,
            public_base_url=ctx.media_public_base_url,
            wait_seconds=ctx.media_wait_seconds,
            hmac_secret_loader=lambda: ensure_media_hmac_key(ctx.db_path.parent),
        ),
    )
    ctx.image_service = image_service
    ctx.image_worker = image_worker
    ctx.image_sources = image_sources
    try:
        dependencies = DemandCompositionDependencies(
            account_id=account_id,
            client=cast(DemandCompositionClient, ctx.client),
            conn=ctx.conn,
            writer=ctx.writer,
            db_path=ctx.db_path,
            shutdown_event=ctx.shutdown_event,
            full_sync_worker=history_runtime.full_sync_worker,
            delta_sync_worker=history_runtime.delta_sync_worker,
            access_probe=history_runtime.access_probe,
            dm_gap_scanner=cast(DmGapScanPage, ctx.handler_manager),
            dialog_directory=dialog_directory,
            dialog_reconciliation_worker=dialog_reconciliation_worker,
            entity_refresh_coordinator=entity_refresh_coordinator,
            fact_hydration_worker=ctx.fact_hydration_worker,
            folder_projection_worker=ctx.folder_projection_worker,
            contact_catalogue_refresher=cast(ContactCatalogueRefresher, ctx.contact_catalogue_refresher),
            folder_verification=ctx.folder_command_owner,
            message_fact_refresh_deps=message_fact_refresh_deps,
            message_fact_refresh_policy=ctx.message_fact_refresh_policy,
            scheduled_reconciler=scheduled_reconciler,
            access_probe_policy=_access_probe_policy_from_scheduling(ctx.scheduling),
            hot_sweep_policy=ctx.scheduling.activity_hot_sweep,
            cold_backfill_pacing=ColdBackfillPacing.from_scheduling(ctx.scheduling),
            activity_rpc_timeout_seconds=ctx.scheduling.activity_rpc_timeout_seconds,
            read_receipt_batch=read_receipt_batch,
            self_profile_cadence=ctx.self_profile_cadence,
            update_self_profile=lambda me: _update_verified_self_profile(ctx, me),
            startup_identity=startup_identity,
            publish_startup_identity=publish_startup_identity,
            draft_owner=draft_owner,
            linked_chat_fact_refresh_port=ctx.handler_manager,
            image_worker=image_worker,
            context_messages=ctx.scheduling.message_retention.context_messages,
            context_inaccessible_retry=timedelta(days=ctx.scheduling.message_retention.context_inaccessible_retry_days),
            startup_detail_setter=lambda detail: setattr(ctx.api_server, "startup_detail", detail),
        )
        coordinator = build_durable_coordinator(
            dependencies,
            observer=ctx.rpc_admission_observer,
            request_shutdown=partial(ctx.shutdown_request.request, "rpc_admission_closed"),
        )
        coordinator.bind_canonical_progress(ctx.client.note_canonical_progress)
        coordinator.defer_retained_shutdown_until_transport_settles()
    except BaseException:
        message_fact_refresh_deps.conn.close()
        raise
    return _DemandRuntime(
        coordinator=coordinator,
        scheduled_reconciler=scheduled_reconciler,
        dialog_reconciliation_worker=dialog_reconciliation_worker,
        dialog_directory=dialog_directory,
        message_fact_refresh_deps=message_fact_refresh_deps,
        read_receipt_batch=read_receipt_batch,
        startup_identity=startup_identity,
        draft_owner=draft_owner,
    )


def _ensure_demand_runtime(
    ctx: _SyncMainContext,
    history_runtime: _HistorySyncRuntime,
    dialog_directory: CanonicalDialogDirectory,
    startup_identity: StartupIdentityState,
) -> _DemandRuntime:
    """Install and wire the single process-wide durable coordinator."""
    if ctx.demand_runtime is not None:
        return ctx.demand_runtime
    demand_runtime = _build_demand_runtime(
        ctx,
        history_runtime,
        dialog_directory,
        startup_identity,
    )
    ctx.demand_runtime = demand_runtime
    ctx.coordinator = demand_runtime.coordinator
    ctx.client.set_scheduled_continuity_recovery(demand_runtime.scheduled_reconciler.invalidate_continuity)
    ctx.api_server.bind_demand_sink(demand_runtime.coordinator)
    ctx.api_server.bind_profile_job_inspector(demand_runtime.coordinator.inspect_work)
    if ctx.handler_manager is not None:
        ctx.handler_manager.bind_demand_sink(demand_runtime.coordinator)
    if ctx.draft_owner is not None:
        ctx.draft_owner.bind_demand_sink(demand_runtime.coordinator)
    ctx.profile_owner.get()
    for producer in (ctx.fact_hydration_worker, ctx.folder_projection_worker):
        bind = getattr(producer, "bind_demand_sink", None)
        if callable(bind):
            bind(demand_runtime.coordinator)
    return demand_runtime


async def _stop_daemon_api(ctx: _SyncMainContext) -> None:
    if ctx.unix_server is not None:
        ctx.unix_server.close()
    shutdown_clients = getattr(ctx.api_server, "shutdown_clients", None)
    if shutdown_clients is not None:
        await shutdown_clients()
    shutdown = getattr(ctx.api_server, "shutdown", None)
    if shutdown is not None:
        await shutdown()
    await ctx.profile_owner.shutdown()
    if ctx.unix_server is not None:
        await ctx.unix_server.wait_closed()
    ctx.socket_path.unlink(missing_ok=True)


async def _cancel_background_tasks(ctx: _SyncMainContext) -> None:
    draft_owner = cast(DraftMessageOwner | None, getattr(ctx, "draft_owner", None))
    if draft_owner is not None:
        draft_owner.unregister()
    if ctx.handler_manager is not None:
        ctx.handler_manager.unregister()
    if ctx.coordinator is not None:
        ctx.coordinator.shutdown()
    for task in ctx.background_tasks:
        task.cancel()
    for task in list(ctx.background_tasks):
        try:
            await task
        except asyncio.CancelledError:
            pass  # expected on shutdown; task was cancelled cleanly
        except Exception:
            logger.warning("background_task_shutdown_error name=%s", task.get_name(), exc_info=True)
    ctx.background_tasks.clear()
    demand_runtime = cast(_DemandRuntime | None, getattr(ctx, "demand_runtime", None))
    if demand_runtime is not None:
        demand_runtime.message_fact_refresh_deps.conn.close()


async def _stop_image_sources(ctx: _SyncMainContext) -> None:
    image_worker = cast(MessageImageWorker | None, getattr(ctx, "image_worker", None))
    try:
        if image_worker is not None:
            await image_worker.close()
    finally:
        if getattr(ctx, "image_sources_bound", False):
            assert ctx.image_sources is not None
            await ctx.writer.run(ctx.image_sources.unbind)
            ctx.image_sources_bound = False
        if getattr(ctx, "peer_access_bound", False):
            assert ctx.peer_access is not None
            await ctx.writer.run(ctx.peer_access.unbind)
            ctx.peer_access_bound = False


async def _close_runtime_connections(ctx: _SyncMainContext) -> None:
    try:
        try:
            await ctx.feedback_owner.aclose()
        except Exception:
            logger.warning("feedback owner shutdown failed", exc_info=True)
    finally:
        try:
            try:
                await ctx.writer.run(lambda conn: _record_stopped(conn, ctx.shutdown_request.reason_code))
            except Exception:
                logger.exception("runtime_event_record_failed kind=runtime.stopped")
        finally:
            try:
                await ctx.writer.aclose()
            finally:
                try:
                    ctx.conn.close()
                finally:
                    if ctx.session_lease is not None:
                        ctx.session_lease.close()
                        ctx.session_lease = None


def _record_stopped(conn: sqlite3.Connection, reason_code: str | None) -> None:
    with write_transaction(conn):
        record_runtime_observation(conn, kind="runtime.stopped", outcome="observed", reason_code=reason_code)


async def _persist_runtime_observation_loss(ctx: _SyncMainContext) -> None:
    """Persist a content-free boundary when the async telemetry sink lost rows."""
    sink = ctx.rpc_observation_sink
    if sink is None:
        return
    counts = _runtime_observation_loss_counts(sink)
    if not any(counts):
        return
    await ctx.writer.run(lambda conn: _write_runtime_observation_loss(conn, counts))


def _write_runtime_observation_loss(conn: sqlite3.Connection, counts: tuple[int, int, int, int, int]) -> None:
    queue_full_drops, _shutdown_drops, _startup_drops, _rejected_submissions, writer_failures = counts
    with write_transaction(conn):
        try:
            record_runtime_observation(
                conn,
                kind="runtime.telemetry_loss",
                outcome="loss",
                payload={
                    "queue_full_drops": queue_full_drops,
                    "shutdown_grace_drops": counts[1],
                    "startup_drops": counts[2],
                    "rejected_submissions": counts[3],
                    "writer_failures": writer_failures,
                },
            )
        except sqlite3.Error:
            logger.debug("runtime_observation_loss_event_failed")
        conn.executemany(
            "INSERT OR REPLACE INTO daemon_state(key,value) VALUES (?,?)",
            (
                ("runtime_observations_last_loss_ms", str(int(time.time() * 1000))),
                ("runtime_observations_last_queue_full_drops", str(queue_full_drops)),
                ("runtime_observations_last_writer_failures", str(writer_failures)),
            ),
        )


def _runtime_observation_loss_counts(sink: object) -> tuple[int, int, int, int, int]:
    """Read sink loss counters once, tolerating sinks from older runtimes."""
    return (
        int(getattr(sink, "queue_full_drops", 0) or 0),
        int(getattr(sink, "shutdown_grace_drops", 0) or 0),
        int(getattr(sink, "startup_drops", 0) or 0),
        int(getattr(sink, "rejected_submissions", 0) or 0),
        int(getattr(sink, "permanent_failures", 0) or 0),
    )


async def _run_shutdown_stage(
    label: str,
    operation: Callable[[], Awaitable[object]],
    primary: BaseException | None,
) -> BaseException | None:
    try:
        await operation()
    except BaseException as exc:
        logger.exception("daemon_shutdown_stage_failed stage=%s", label)
        return primary if primary is not None else exc
    return primary


async def _disconnect_telegram(client: _DaemonClient) -> None:
    disconnect = asyncio.ensure_future(client.disconnect())
    cancelled = False
    while not disconnect.done():
        try:
            await asyncio.wait({disconnect})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        try:
            disconnect.result()
        except BaseException:
            logger.exception("telegram_disconnect_failed_after_cancellation")
        raise asyncio.CancelledError
    disconnect.result()


async def _shutdown_sync_main_context(ctx: _SyncMainContext) -> None:
    shutdown_event = cast(asyncio.Event | None, getattr(ctx, "shutdown_event", None))
    if shutdown_event is not None:
        shutdown_event.set()
    ctx.client.close_update_delivery()

    async def detach_observer() -> None:
        ctx.client.set_rpc_admission_observer(None)
        ctx.client.set_message_delivery_observer(None)
        ctx.client.set_rpc_request_observer(None)
        ctx.client.set_flood_event_observer(None)
        ctx.client.set_recovery_observer(None)

    async def drain_telemetry() -> None:
        if ctx.rpc_admission_observer is not None:
            ctx.rpc_admission_observer.flush()
        if ctx.rpc_observation_sink is not None:
            try:
                await ctx.rpc_observation_sink.aclose()
            finally:
                await _persist_runtime_observation_loss(ctx)

    async def close_runtime_connections() -> None:
        await _close_runtime_connections(ctx)

    async def settle_retained_work() -> None:
        if ctx.coordinator is not None:
            ctx.coordinator.retained_transport_settled()

    stages: tuple[tuple[str, Callable[[], Awaitable[object]]], ...] = (
        ("telegram_disconnect", lambda: _disconnect_telegram(ctx.client)),
        ("rpc_scheduler", lambda: ctx.client.close_rpc_scheduler()),
        ("retained_work", settle_retained_work),
        ("daemon_api", lambda: _stop_daemon_api(ctx)),
        ("background_tasks", lambda: _cancel_background_tasks(ctx)),
        ("image_sources", lambda: _stop_image_sources(ctx)),
        ("rpc_observer_detach", detach_observer),
        ("telemetry", drain_telemetry),
        ("runtime_connections", close_runtime_connections),
    )
    primary: BaseException | None = None
    for label, operation in stages:
        primary = await _run_shutdown_stage(label, operation, primary)
    logger.info("sync-daemon stopped")
    if primary is not None:
        raise primary


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def _monitor_sqlite_writer(ctx: _SyncMainContext) -> None:
    failure = await ctx.writer.wait_failed()
    raise RuntimeError("SQLite write owner failed") from failure


def _start_runtime_monitors(ctx: _SyncMainContext) -> None:
    """Keep local safety monitoring live even while connection startup is held."""
    _create_tracked_task(ctx, _monitor_sqlite_writer(ctx), name="sqlite_write_owner", critical=True)
    _create_tracked_task(ctx, ctx.client.wait_update_delivery_failure(), name="update_delivery", critical=True)
    _create_tracked_task(ctx, _monitor_flood_wait_kill_switch(ctx), name="flood_wait_kill_switch_monitor")
    _create_tracked_task(ctx, _monitor_auto_resume(ctx), name="automatic_sync_resume_monitor", critical=True)


async def _bind_peer_access(ctx: _SyncMainContext) -> None:
    scope = ctx.client.retained_auth_scope()
    if scope is None:
        raise RuntimeError("peer access requires a verified account")
    access = PeerAccess(scope)
    ctx.peer_access = access

    def bind_peer_access(conn: sqlite3.Connection) -> None:
        access.bind(conn)
        ctx.peer_access_bound = True

    await ctx.writer.run(bind_peer_access)
    ctx.client.bind_peer_access(access)


async def _release_updates_after_replay(ctx: _SyncMainContext, barrier: UpdateProcessingBarrier) -> None:
    """Bind owners before replay, and start background acquisitions only after restoration."""
    barrier.open()
    assert ctx.api_server.self_id is not None
    await ctx.client.start_update_delivery(ctx.api_server.self_id)
    await ctx.client.finish_startup_auto_resume()
    assert ctx.coordinator is not None
    if ctx.image_worker is None:
        raise RuntimeError("message image worker is unavailable")
    if ctx.image_sources is None:
        raise RuntimeError("message image source registry is unavailable")

    def bind_image_sources(conn: sqlite3.Connection) -> None:
        assert ctx.image_sources is not None
        ctx.image_sources.bind(conn)
        ctx.image_sources_bound = True

    await ctx.writer.run(bind_image_sources)
    await ctx.image_worker.reconcile_files()
    if ctx.image_service is None:
        raise RuntimeError("message image service is unavailable")
    ctx.api_server.bind_message_image_service(ctx.image_service)
    await _start_self_profile_after_replay(ctx)
    recovery = HeldActivityRecovery(
        cast(ActivityClient, ctx.client),
        ctx.writer,
        ctx.shutdown_event,
        ctx.api_server.self_id,
        ctx.scheduling.activity_hot_sweep.base_due_seconds,
    )
    _create_tracked_task(ctx, recovery.run(), name="held_activity_recovery", critical=True)
    _create_tracked_task(
        ctx,
        ctx.coordinator.run(),
        name="telegram_demand_coordinator",
        critical=True,
    )


async def _start_self_profile_after_replay(ctx: _SyncMainContext) -> None:
    assert ctx.demand_runtime is not None
    assert ctx.coordinator is not None
    identity = ctx.demand_runtime.startup_identity.result()
    if identity.account_id != ctx.api_server.self_id:
        raise RuntimeError("startup identity changed before self-profile admission")
    scope = ctx.api_server._auth_scope
    if scope is None or scope.account_id != identity.account_id:
        raise RuntimeError("startup authentication scope is unavailable")
    kind = classify_dialog_type(identity.profile)

    def queue_self(conn: sqlite3.Connection) -> bool:
        with write_transaction(conn):
            if ctx.api_server._auth_scope != scope:
                raise RuntimeError("authentication scope changed before self-profile admission")
            return admit_self_profile(
                conn,
                identity.account_id,
                kind=kind,
                now=int(time.time()),
                pair_mode="enabled" if ctx.api_server._policy.full_user_pair_enabled else "disabled",
            )

    await ctx.writer.run(queue_self)
    await ctx.self_profile_cadence.mark_refreshed(time.time())
    ctx.coordinator.offer(DemandKind.ENTITY_PROFILE_REFRESH)


async def _bind_draft_commands(ctx: _SyncMainContext) -> None:
    owner = ctx.draft_owner
    account_id = ctx.api_server.self_id
    assert owner is not None and account_id is not None
    await owner.bind_account(account_id)

    async def resolve_peer(scope: DraftScope) -> object | None:
        dialog = read_dialog_identities(ctx.conn, [scope.dialog_id]).get(scope.dialog_id)
        if dialog is None or dialog.dialog_type is DialogType.UNKNOWN:
            raise DraftCommandError("dialog_unavailable", "Exact dialog type is not retained; check list_dialogs.")
        has_topics = _draft_has_topics(ctx.conn, scope.dialog_id, dialog.dialog_type)
        if has_topics and scope.top_message_id is None:
            raise DraftCommandError("topic_required", "Choose an explicit topic, including topic_id=1 for General.")
        if not has_topics and scope.top_message_id is not None:
            raise DraftCommandError(
                "topic_mismatch", "No topic capability is retained for this dialog; check list_topics."
            )
        if scope.top_message_id is not None and not _topic_available(ctx.conn, scope.dialog_id, scope.top_message_id):
            raise DraftCommandError(
                "topic_unavailable", "Exact topic is not retained or is inaccessible; check list_topics."
            )
        return ctx.client.retained_draft_peer(scope.dialog_id)

    def settle_interrupted(conn: sqlite3.Connection) -> None:
        with write_transaction(conn):
            interrupt_draft_operations(conn, account_id)

    await ctx.writer.run(settle_interrupted)
    ctx.api_server.bind_draft_commands(
        DraftCommandOwner(
            ctx.client,
            ctx.conn,
            writer=ctx.writer,
            account_id=account_id,
            resolve_peer=resolve_peer,
            preflight=owner.refresh_for_mutation,
            request_recovery=owner.request_recovery,
            postflight=owner.refresh_after_mutation,
        )
    )


def _topic_available(conn: sqlite3.Connection, dialog_id: int, topic_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM topic_metadata WHERE dialog_id=? AND topic_id=? AND is_deleted=0 "
            "AND inaccessible_error IS NULL",
            (dialog_id, topic_id),
        ).fetchone()
        is not None
    )


def _validate_scheduled_topic(
    conn: sqlite3.Connection,
    dialog_id: int,
    dialog_type: DialogType,
    topic_id: int | None,
) -> None:
    try:
        has_topics = _draft_has_topics(conn, dialog_id, dialog_type)
    except DraftCommandError as error:
        raise ScheduledCommandError(error.reason, str(error)) from error
    if has_topics and topic_id is None:
        raise ScheduledCommandError("topic_required", "Choose an explicit topic, including topic_id=1 for General.")
    if not has_topics and topic_id is not None:
        raise ScheduledCommandError("topic_mismatch", "No topic capability is retained; check list_topics.")
    if topic_id is not None and not _topic_available(conn, dialog_id, topic_id):
        raise ScheduledCommandError("topic_unavailable", "Exact topic is not retained or is inaccessible.")


async def _bind_scheduled_commands(ctx: _SyncMainContext) -> None:
    account_id = ctx.api_server.self_id
    runtime = ctx.demand_runtime
    assert account_id is not None and runtime is not None

    async def resolve_peer(dialog_id: int, topic_id: int | None) -> object | None:
        if dialog_id == account_id:
            if topic_id is not None:
                raise ScheduledCommandError("topic_mismatch", "Saved Messages has no topic scope.")
            return InputPeerSelf()
        dialog = read_dialog_identities(ctx.conn, [dialog_id]).get(dialog_id)
        if dialog is None or dialog.dialog_type is DialogType.UNKNOWN:
            raise ScheduledCommandError("dialog_unavailable", "Exact dialog type is not retained; check list_dialogs.")
        _validate_scheduled_topic(ctx.conn, dialog_id, dialog.dialog_type, topic_id)
        return ctx.client.retained_draft_peer(dialog_id)

    async def request_recovery(dialog_id: int, reason: str) -> None:
        await runtime.scheduled_reconciler.invalidate_continuity(dialog_id, reason)
        runtime.coordinator.offer(DemandKind.SCHEDULED_DISCOVERY)

    def wake_recovery() -> None:
        runtime.coordinator.offer(DemandKind.SCHEDULED_DISCOVERY)

    async def prioritize_baseline(selected_account_id: int, dialog_id: int) -> bool:
        if ctx.shutdown_event.is_set() or runtime.coordinator.state in {
            CoordinatorState.STOPPING,
            CoordinatorState.STOPPED,
        }:
            return False
        eligible = await runtime.scheduled_reconciler.prioritize_baseline(selected_account_id, dialog_id)
        if not eligible:
            return False
        if ctx.shutdown_event.is_set() or runtime.coordinator.state in {
            CoordinatorState.STOPPING,
            CoordinatorState.STOPPED,
        }:
            runtime.scheduled_reconciler.clear_baseline_priority(dialog_id)
            return False
        runtime.coordinator.offer(DemandKind.SCHEDULED_DISCOVERY)
        return True

    async def scheduled_postflight(dialog_id: int) -> bool:
        await runtime.scheduled_reconciler.invalidate_continuity(dialog_id, "scheduled_post_write")
        with demand_context(DemandKind.SCHEDULED_DISCOVERY):
            with rpc_attempt_budget(RpcAttemptBudget(1)):
                _, receipt = await runtime.scheduled_reconciler._run_demand_slice_with_receipt(
                    DemandKind.SCHEDULED_DISCOVERY, dialog_id
                )
        return receipt is not None

    def interrupted_targets(conn: sqlite3.Connection) -> tuple[int, ...]:
        rows = cast(
            list[tuple[int]],
            conn.execute(
                "SELECT DISTINCT dialog_id FROM scheduled_operation_receipts WHERE account_id=? AND outcome='pending'",
                (account_id,),
            ).fetchall(),
        )
        return tuple(row[0] for row in rows)

    # Persist recovery first: a crash during startup must retain either pending
    # receipts or a recovery obligation, never an unknown write with complete coverage.
    for dialog_id in await ctx.writer.run(interrupted_targets):
        await request_recovery(dialog_id, "scheduled_mutation_interrupted")

    def settle_interrupted(conn: sqlite3.Connection) -> None:
        with write_transaction(conn):
            settle_interrupted_scheduled_operations(conn, account_id)

    await ctx.writer.run(settle_interrupted)

    def current_premium() -> bool | None:
        profile = ctx.api_server.self_profile
        premium = None if profile is None else profile.get("premium")
        return premium if type(premium) is bool else None

    ctx.api_server.bind_scheduled_commands(
        ScheduledCommandOwner(
            ctx.client,
            ctx.conn,
            writer=ctx.writer,
            account_id=account_id,
            fence=ctx.scheduled_mutation_fence,
            resolve_peer=resolve_peer,
            account_is_premium=current_premium,
            request_recovery=request_recovery,
            prioritize_baseline=prioritize_baseline,
            postflight=scheduled_postflight,
            wake_recovery=wake_recovery,
        )
    )


def _draft_has_topics(conn: sqlite3.Connection, dialog_id: int, kind: DialogType) -> bool:
    capability = TopicCatalogRepository(conn).known_capability(dialog_id)
    if kind is DialogType.BOT and capability is None:
        raise DraftCommandError(
            "topic_capability_unknown", "Bot topic capability has not been observed; wait for dialog synchronization."
        )
    return kind is DialogType.FORUM or capability is True


def _bind_event_observers(ctx: _SyncMainContext) -> None:
    assert ctx.handler_manager is not None
    if ctx.rpc_observation_sink is not None:
        ctx.handler_manager.bind_observation_sink(ctx.rpc_observation_sink)
    observer = ctx.rpc_admission_observer
    if observer is not None:
        ctx.handler_manager.bind_membership_observer(
            lambda counts: observer.observe_membership(counts.as_observation(), source="message_membership")
        )
        ctx.handler_manager.bind_access_loss_observer(partial(_observe_access_loss, observer))


def _recover_native_management_receipts(conn: sqlite3.Connection, scope: TelegramAuthScope) -> None:
    from .contact_notes.receipts import recover_interrupted_operations as recover_notes
    from .contacts.receipts import recover_interrupted_operations as recover_contacts
    from .folders.command_receipts import recover_interrupted_operations as recover_folders

    recover_notes(conn, scope)
    recover_contacts(conn, scope)
    recover_folders(conn, scope, int(time.time()))


def _start_note_receipt_recovery(ctx: _SyncMainContext) -> None:
    token = ctx.client.capture_image_scope()
    if token is None or token == ctx.note_recovery_token:
        return
    previous = ctx.note_recovery_task
    if previous is not None and not previous.done():
        previous.cancel()
    ctx.note_recovery_token = token
    ctx.note_recovery_task = _create_tracked_task(
        ctx, _restart_note_receipt_recovery(ctx, token, previous), name="native_note_receipt_recovery", critical=True
    )


async def _restart_note_receipt_recovery(
    ctx: _SyncMainContext, token: ScopeToken, previous: asyncio.Task[object] | None
) -> None:
    if previous is not None:
        await asyncio.gather(previous, return_exceptions=True)
    await _reconcile_note_receipts(ctx, token)


async def _reconcile_note_receipts(ctx: _SyncMainContext, token: ScopeToken) -> None:
    """Offer a finite startup population to the existing bounded profile owner."""
    account_id = token.scope.account_id
    upper = await ctx.writer.run(partial(_note_recovery_watermark, account_id=account_id))
    if upper is None:
        return
    after = 0
    service = ctx.profile_owner.get()
    while ctx.client.claim_image_scope(token) and not ctx.shutdown_event.is_set():
        rows = await ctx.writer.run(partial(_unresolved_note_batch, account_id=account_id, after=after, upper=upper))
        if not rows:
            return
        for entity_id in rows:
            if not ctx.client.claim_image_scope(token) or ctx.shutdown_event.is_set():
                return
            await service.request_note_reconciliation(entity_id)
        after = rows[-1]


def _note_recovery_watermark(conn: sqlite3.Connection, account_id: int) -> int | None:
    row = cast(
        tuple[int | None] | None,
        conn.execute(
            "SELECT MAX(entity_id) FROM (SELECT account_id,entity_id,outcome,verification FROM contact_note_operation_receipts "
            "UNION ALL SELECT account_id,entity_id,outcome,verification FROM contact_operation_receipts) WHERE account_id=? AND "
            "outcome IN ('unknown','acknowledged') AND verification IN ('pending','unavailable')",
            (account_id,),
        ).fetchone(),
    )
    return None if row is None or row[0] is None else int(row[0])


def _unresolved_note_batch(conn: sqlite3.Connection, account_id: int, after: int, upper: int) -> list[int]:
    rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT DISTINCT entity_id FROM (SELECT account_id,entity_id,outcome,verification FROM contact_note_operation_receipts "
            "UNION ALL SELECT account_id,entity_id,outcome,verification FROM contact_operation_receipts) "
            "WHERE account_id=? AND entity_id>? AND entity_id<=? AND "
            "outcome IN ('unknown','acknowledged') AND verification IN ('pending','unavailable') "
            "ORDER BY entity_id LIMIT 32",
            (account_id, after, upper),
        ).fetchall(),
    )
    return [int(row[0]) for row in rows]


def _contact_command_callbacks(
    ctx: _SyncMainContext,
    gateway: UserProfilePort,
    reconcile_profile: Callable[[int], Awaitable[bool]],
) -> tuple[Callable[[int], InputUser | None], Callable[[int], Awaitable[bool]]]:
    async def reconcile(entity_id: int) -> bool:
        try:
            return await reconcile_profile(entity_id)
        except Exception:
            ctx.shutdown_request.request("native_reconciliation_failed")
            raise

    def resolve(entity_id: int) -> InputUser | None:
        reference = gateway.get_user_reference(entity_id)
        return None if reference is None or reference.is_self else InputUser(reference.user_id, reference.access_hash)

    return resolve, reconcile


def _compose_note_command_owner(ctx: _SyncMainContext) -> ContactNoteCommandOwner:
    gateway = cast(TelethonUserProfileGateway, ctx.user_profile_port)
    if ctx.note_write_authority is None:
        raise RuntimeError("note write authority unavailable during command composition")
    entity_service = ctx.profile_owner.get()

    resolve_user, request_reconciliation = _contact_command_callbacks(
        ctx, gateway, entity_service.request_note_reconciliation
    )
    ctx.note_write_authority.bind_reconciliation(request_reconciliation)

    return ContactNoteCommandOwner(
        ctx.client,
        ctx.conn,
        writer=ctx.writer,
        identity=ctx.client.retained_auth_scope,
        resolve_input_user=resolve_user,
        acquire_command_profile=entity_service.acquire_command_profile,
        request_reconciliation=request_reconciliation,
        acquire_config=gateway.fetch_contact_note_limit,
        authority=ctx.note_write_authority,
        peer_guard=ctx.contact_peer_guard,
    )


def _compose_contact_command_owner(ctx: _SyncMainContext) -> ContactCommandOwner:
    gateway = cast(TelethonUserProfileGateway, ctx.user_profile_port)
    authority = ctx.contact_write_authority
    if authority is None:
        raise RuntimeError("contact write authority unavailable during command composition")
    service = ctx.profile_owner.get()

    resolve, reconcile = _contact_command_callbacks(ctx, gateway, service.request_note_reconciliation)
    authority.bind_reconciliation(reconcile)

    return ContactCommandOwner(
        ctx.client,
        ctx.conn,
        writer=ctx.writer,
        authority=authority,
        guard=ctx.contact_peer_guard,
        identity=ctx.client.retained_auth_scope,
        resolve=resolve,
        acquire=service.acquire_contact_command_profile,
        reconcile=reconcile,
    )


def _offer_folder_verification(ctx: _SyncMainContext) -> None:
    if ctx.coordinator is not None:
        try:
            ctx.coordinator.offer(DemandKind.FOLDER_SNAPSHOT)
        except Exception:
            ctx.shutdown_request.request("native_reconciliation_failed")
            raise


def _observe_access_loss(observer: RpcAdmissionObservationAggregator | None, counts: MembershipSignalCounts) -> None:
    if observer is not None:
        observer.observe_membership(counts.as_observation(), source="access_loss")


async def _compose_native_management(ctx: _SyncMainContext) -> None:
    """Recover receipts for the verified account before admitting commands."""
    assert ctx.api_server.self_id is not None
    scope = ctx.client.retained_auth_scope()
    if scope is None or scope.account_id != ctx.api_server.self_id:
        raise RuntimeError("verified account scope unavailable during receipt recovery")
    await ctx.writer.run(lambda conn: _recover_native_management_receipts(conn, scope))
    if ctx.folder_receipt_owner is None:
        raise RuntimeError("folder receipt owner unavailable during command composition")
    ctx.folder_command_owner = FolderCommandOwner(
        ctx.client,
        ctx.writer,
        ctx.folder_projection_worker,
        ctx.conn,
        ctx.folder_receipt_owner,
        offer_verification=partial(_offer_folder_verification, ctx),
    )
    ctx.note_command_owner = _compose_note_command_owner(ctx)
    ctx.contact_command_owner = _compose_contact_command_owner(ctx)
    from .contacts.repository import request_contact_catalogue

    def request_catalogue(conn: sqlite3.Connection) -> None:
        with write_transaction(conn):
            request_contact_catalogue(conn, scope.account_id)

    await ctx.writer.run(request_catalogue)


def _bind_native_management(ctx: _SyncMainContext) -> None:
    assert ctx.folder_command_owner is not None and ctx.note_command_owner is not None
    assert ctx.contact_command_owner is not None
    ctx.api_server.bind_folder_commands(ctx.folder_command_owner)
    ctx.api_server.bind_contact_note_commands(ctx.note_command_owner)
    ctx.api_server.bind_contact_commands(ctx.contact_command_owner)


async def sync_main() -> None:  # noqa: PLR0915 - composition root owns startup sequencing
    """Main entry point for the sync daemon process.

    Orchestrates: DB init → FTS backfill → Telegram connect → wire services →
    sync loop → cleanup.
    """
    shutdown_request = daemon_shutdown.register_shutdown_handler(asyncio.get_running_loop())
    try:
        ctx = await _build_sync_main_context(shutdown_request)
    except BaseException:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
        raise
    try:
        if shutdown_request.event.is_set():
            return
        _start_runtime_monitors(ctx)

        update_barrier = UpdateProcessingBarrier(closed=True)
        ctx.draft_owner = DraftMessageOwner(
            ctx.client,
            SQLiteDraftProjection(ctx.conn, ctx.scheduling.draft_recovery),
            ctx.shutdown_event,
            update_barrier,
            writer=ctx.writer,
            observe=partial(_observe_runtime, ctx),
        )
        ctx.draft_owner.register()
        ctx.handler_manager = EventHandlerManager(
            ctx.client,
            ctx.conn,
            ctx.shutdown_event,
            update_barrier=update_barrier,
            writer=ctx.writer,
            scheduled_mutation_fence=ctx.scheduled_mutation_fence,
            profile_pair_mode="enabled" if ctx.api_server._policy.full_user_pair_enabled else "disabled",
            profile_detail_ttl_seconds=ctx.api_server._policy.entity_detail_ttl_seconds,
        )
        ctx.api_server.bind_channel_deletion_verifier(ctx.handler_manager.verify_channel_deletions)
        _bind_event_observers(ctx)
        ctx.handler_manager.register()
        logger.info("event handlers registered behind startup account barrier")

        if not await _connect_telegram(ctx):
            return

        dialog_directory = CanonicalDialogDirectory(
            ctx.client,
            ctx.db_path,
            ctx.shutdown_event,
            writer=ctx.writer,
            startup_detail_setter=lambda detail: setattr(ctx.api_server, "startup_detail", detail),
        )
        startup_identity = await _acquire_identity_or_hold(ctx, dialog_directory)
        if startup_identity is None:
            return
        assert ctx.api_server.self_id is not None
        await _compose_native_management(ctx)
        ctx.handler_manager.set_self_id(ctx.api_server.self_id)
        await _bind_draft_commands(ctx)
        draft_owner = ctx.draft_owner
        assert draft_owner is not None

        full_history_port = TelethonFullHistoryPageAdapter(
            ctx.client,
            entity_lookup_context=lambda: acquisition_context(AcquisitionKind.ENTITY_LOOKUP),
        )
        forward_gap_port = TelethonForwardGapPageAdapter(ctx.client)
        history_access_probe = TelethonHistoryAccessProbe(ctx.client)
        delta_worker = DeltaSyncWorker(forward_gap_port, ctx.conn, ctx.shutdown_event, writer=ctx.writer)
        worker = FullSyncWorker(
            full_history_port,
            ctx.conn,
            ctx.shutdown_event,
            total_messages_probe=history_access_probe,
            automatic_group_history=ctx.scheduling.automatic_group_history,
            recent_history=ctx.scheduling.recent_history,
            recent_history_port=TelethonFullHistoryPageAdapter(ctx.client, resolve_forward_names=False),
            recent_history_access_cooldown_seconds=_recent_access_cooldown(ctx.scheduling),
            writer=ctx.writer,
        )
        history_runtime = _HistorySyncRuntime(worker, delta_worker, history_access_probe)
        _ensure_demand_runtime(
            ctx,
            history_runtime,
            dialog_directory,
            startup_identity,
        )
        _start_note_receipt_recovery(ctx)
        _bind_native_management(ctx)
        await _bind_scheduled_commands(ctx)
        await draft_owner.request_recovery("startup")
        await ctx.writer.run(lambda conn: TopicCatalogRepository(conn).bootstrap())
        await _release_updates_after_replay(ctx, update_barrier)

        async def recover_projections() -> None:
            try:
                await draft_owner.request_recovery("reconnect_observed")
                await ctx.writer.run(lambda conn: TopicCatalogRepository(conn).request_recovery())
            except sqlite3.OperationalError as exc:
                raise ContinuityRecoveryUnavailableError from exc
            if ctx.coordinator is not None:
                ctx.coordinator.offer(DemandKind.TOPIC_SNAPSHOT)

        # Keep the reconnect signal consumer live. Initial catch-up is already
        # retained by Telethon behind the startup barrier; an early signal
        # remains pending on the client's event until this task starts.
        _create_tracked_task(
            ctx,
            run_reconnect_catch_up_loop(
                ctx.client,
                ctx.shutdown_event,
                interval_seconds=ctx.scheduling.reconnect_catch_up_interval_seconds,
                observe=lambda kind, outcome, reason: _observe_runtime(ctx, kind, outcome, reason),
                on_reconnect=recover_projections,
            ),
            name="reconnect_catch_up_loop",
            critical=True,
            fail_on_cancel=True,
        )

        await _prime_runtime(ctx)
        if shutdown_request.event.is_set():
            return
        _offer_startup_demands(ctx)
        await _run_daemon_lifetime(ctx)
    except BaseException as exc:
        shutdown_request.request(f"top_level_{type(exc).__name__}")
        await _run_shutdown_stage("startup_recovery", ctx.client.fail_startup_recovery, exc)
        raise
    finally:
        try:
            await _shutdown_sync_main_context(ctx)
        finally:
            asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)


_SYNC_MAIN = sync_main
