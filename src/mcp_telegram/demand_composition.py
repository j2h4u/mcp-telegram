"""Daemon composition for the process-wide Telegram demand coordinator."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, cast

from mcp_telegram.activity_cold_backfill import ColdBackfillPacing, ColdPeerPageDemandAdapter
from mcp_telegram.activity_hot_sweep import HotActivityDemandAdapter, HotSweepPolicy
from mcp_telegram.activity_substrate import ActivityClient
from mcp_telegram.activity_sync import ArchiveBackfillDemandAdapter, ArchiveIncrementalDemandAdapter
from mcp_telegram.contacts.demand import ContactCatalogueDemandAdapter
from mcp_telegram.contacts.refresh import ContactCatalogueRefresher
from mcp_telegram.conversation_context import ConversationContextDemandAdapter
from mcp_telegram.delta_sync import (
    AccessProbe,
    AccessProbePolicy,
    DeltaAccessProbeDemandAdapter,
    DeltaGapFillDemandAdapter,
    DeltaSyncWorker,
    DmDeletionReconciliationDemandAdapter,
    DmGapScanPage,
)
from mcp_telegram.dialog_directory import (
    CanonicalDialogDirectory,
    CanonicalDialogDirectoryDemandAdapter,
)
from mcp_telegram.dialog_sync import (
    DialogLightReconciliationDemandAdapter,
    DialogReconciliationWorker,
)
from mcp_telegram.drafts.owner import DraftMessageOwner
from mcp_telegram.entity_profile.membership import MembershipSignalCounts
from mcp_telegram.entity_profile.refresh import EntityProfileDemandAdapter, EntityRefreshCoordinator
from mcp_telegram.fact_hydration import FactHydrationDemandAdapter, MessageFactHydrationWorker
from mcp_telegram.folders.reference_demand import FolderPeerMetadataDemandAdapter
from mcp_telegram.folders.worker import FolderProjectionDemandAdapter, FolderProjectionWorker, FolderVerification
from mcp_telegram.hydration_queue import HydrationPriority
from mcp_telegram.image_authorization import ScopeToken
from mcp_telegram.linked_chat_fact import LinkedChatWork, linked_chat_fact_owner
from mcp_telegram.message_fact_refresh import (
    MessageFactRefreshDemandAdapter,
    MessageFactRefreshDeps,
    MessageFactRefreshPolicy,
    ReadReceiptDemandAdapter,
)
from mcp_telegram.scheduled_messages import (
    ScheduledDiscoveryDemandAdapter,
    ScheduledMessageReconciler,
    ScheduledRepairDemandAdapter,
)
from mcp_telegram.self_profile_maintenance import (
    SelfProfileCadenceState,
    SelfProfileMaintenanceDemandAdapter,
    SelfProfileMaintenanceDependencies,
)
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.startup_identity import StartupIdentityState
from mcp_telegram.sync_db import SyncDatabaseConnection, open_sync_db_reader
from mcp_telegram.sync_worker import FullSyncDemandAdapter, FullSyncDmEnrollmentDemandAdapter, FullSyncWorker
from mcp_telegram.telegram_demand import (
    AcquisitionKind,
    DeltaGapFillObservationHook,
    DemandObservationHook,
    DemandStatus,
    DurableDemandAdapter,
    RpcAttemptBudget,
    RpcRetryAuthorization,
    acquisition_context,
    durable_demand_context,
)
from mcp_telegram.telegram_demand_coordinator import TelegramDemandCoordinator, validate_durable_adapters
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from mcp_telegram.telegram_rpc_consumers import DemandKind, demand_freshness_seconds
from mcp_telegram.telegram_rpc_scheduler import (
    TelegramRpcAdmissionDeferred,
    TelegramRpcMethodRecoveryPending,
    TelegramRpcThrottled,
    rpc_attempt_budget,
)
from mcp_telegram.topics.demand import TopicSnapshotDemandAdapter
from mcp_telegram.topics.telegram_adapter import TelethonTelegramTopicGateway, TopicClient


class DemandCompositionClient(ActivityClient, Protocol):
    def capture_image_scope(self) -> ScopeToken | None: ...

    def claim_image_scope(self, token: ScopeToken) -> bool: ...

    async def get_me(self) -> object: ...

    def rpc_eligibility(
        self, method_key: str | None = None
    ) -> TelegramRpcThrottled | TelegramRpcMethodRecoveryPending | None: ...

    def prepare_durable_retry(
        self, budget: RpcAttemptBudget, method_key: str | None
    ) -> RpcRetryAuthorization | None: ...

    def admission_expired_deferral(self, method_key: str | None) -> TelegramRpcAdmissionDeferred: ...

    def set_rpc_eligibility_observer(self, observer: Callable[[str | None], None] | None) -> None: ...


class DemandCompositionObserver(DemandObservationHook, DeltaGapFillObservationHook, Protocol):
    """Observer hooks consumed by coordinator and delta gap-fill adapters."""


class LinkedChatFactRefreshPort(Protocol):
    async def retry_one_pending_linked_chat_fact(self, budget: RpcAttemptBudget) -> SliceOutcome: ...


@dataclass(frozen=True, slots=True)
class DemandCompositionDependencies:
    """Daemon-owned objects required to construct every durable adapter."""

    client: DemandCompositionClient
    conn: SyncDatabaseConnection
    account_id: int
    writer: SQLiteWriter
    db_path: Path
    shutdown_event: asyncio.Event
    full_sync_worker: FullSyncWorker
    delta_sync_worker: DeltaSyncWorker
    access_probe: AccessProbe
    dm_gap_scanner: DmGapScanPage
    dialog_directory: CanonicalDialogDirectory
    dialog_reconciliation_worker: DialogReconciliationWorker
    entity_refresh_coordinator: EntityRefreshCoordinator
    fact_hydration_worker: MessageFactHydrationWorker
    folder_projection_worker: FolderProjectionWorker
    contact_catalogue_refresher: ContactCatalogueRefresher
    message_fact_refresh_deps: MessageFactRefreshDeps
    message_fact_refresh_policy: MessageFactRefreshPolicy
    scheduled_reconciler: ScheduledMessageReconciler
    access_probe_policy: AccessProbePolicy
    hot_sweep_policy: HotSweepPolicy
    cold_backfill_pacing: ColdBackfillPacing
    activity_rpc_timeout_seconds: float
    read_receipt_batch: Callable[[WorkRevision], Awaitable[SliceOutcome]]
    self_profile_cadence: SelfProfileCadenceState
    update_self_profile: Callable[[object], Awaitable[None]]
    startup_identity: StartupIdentityState
    publish_startup_identity: Callable[[object, int], Awaitable[None]]
    draft_owner: DraftMessageOwner
    linked_chat_fact_refresh_port: LinkedChatFactRefreshPort
    image_worker: DurableDemandAdapter
    context_messages: int
    context_inaccessible_retry: timedelta
    startup_detail_setter: Callable[[str], None] | None = None
    folder_verification: FolderVerification | None = None


class LinkedChatFactDemandAdapter(DurableDemandAdapter):
    """Retry one durable linked-chat fact demand with the coordinator's RPC budget."""

    demand_kind = DemandKind.LINKED_CHAT_REFRESH

    def __init__(self, port: LinkedChatFactRefreshPort, conn: SyncDatabaseConnection, *, account_id: int) -> None:
        self._port = port
        self._conn = conn
        if type(account_id) is not int or account_id <= 0:
            raise ValueError("account_id must be a positive integer")
        self._account_id = account_id

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        del now
        for work in linked_chat_fact_owner.pending_work(self._conn):
            selected = self._selected(work)
            if selected not in excluded:
                return DemandStatus(float(work.retry_at), selected=selected)
        return None

    def _selected(self, work: LinkedChatWork) -> WorkRevision:
        return WorkRevision(
            WorkKey(self.demand_kind, self._account_id, str(work.channel_id)),
            repr((work.generation, work.generation)),
        )

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected = budget.selected
        if selected is None:
            raise ValueError("linked-chat demand requires a selected revision")
        status = next(
            (
                DemandStatus(float(work.retry_at), selected=selected)
                for work in linked_chat_fact_owner.pending_work(self._conn)
                if self._selected(work) == selected
            ),
            None,
        )
        if status is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if budget.exhausted and not budget.can_prepare_retry:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        if not status.is_ready(time.time()):
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        with durable_demand_context(self.demand_kind):
            with acquisition_context(AcquisitionKind.LINKED_CHAT_RESOLUTION):
                with rpc_attempt_budget(budget):
                    return await self._port.retry_one_pending_linked_chat_fact(budget)


def build_durable_adapter_map(
    dependencies: DemandCompositionDependencies,
    *,
    observer: DeltaGapFillObservationHook | None = None,
) -> Mapping[DemandKind, DurableDemandAdapter]:
    """Build and validate the exhaustive durable adapter map."""
    observe_membership = getattr(observer, "observe_membership", None)

    def membership_observer(counts: MembershipSignalCounts) -> None:
        if callable(observe_membership):
            observe_membership(counts.as_observation(), source="message_membership")

    def access_loss_observer(counts: MembershipSignalCounts) -> None:
        if callable(observe_membership):
            observe_membership(counts.as_observation(), source="access_loss")

    def read_full_sync_validation(
        action: Callable[[SyncDatabaseConnection], SliceOutcome | None],
    ) -> SliceOutcome | None:
        with closing(open_sync_db_reader(dependencies.db_path)) as conn:
            return action(conn)

    adapters: dict[DemandKind, DurableDemandAdapter] = {
        DemandKind.MESSAGE_MEDIA_ACQUISITION: dependencies.image_worker,
        DemandKind.TOPIC_SNAPSHOT: TopicSnapshotDemandAdapter(
            TelethonTelegramTopicGateway(cast(TopicClient, dependencies.client)),
            dependencies.conn,
            writer=dependencies.writer,
            account_id=dependencies.account_id,
            capture_scope=dependencies.client.capture_image_scope,
            claim_scope=dependencies.client.claim_image_scope,
        ),
        DemandKind.ENTITY_PROFILE_REFRESH: EntityProfileDemandAdapter(dependencies.entity_refresh_coordinator),
        DemandKind.DELTA_GAP_FILL: DeltaGapFillDemandAdapter(
            dependencies.delta_sync_worker,
            account_id=dependencies.account_id,
            observer=observer,
            membership_observer=membership_observer,
            access_loss_observer=access_loss_observer,
        ),
        DemandKind.DM_DELETION_RECONCILIATION: DmDeletionReconciliationDemandAdapter(
            dependencies.conn,
            dependencies.dm_gap_scanner,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
        ),
        DemandKind.DELTA_ACCESS_PROBE: DeltaAccessProbeDemandAdapter(
            dependencies.delta_sync_worker,
            dependencies.access_probe_policy,
            dependencies.access_probe,
            account_id=dependencies.account_id,
            observer=observer,
            membership_observer=membership_observer,
            access_loss_observer=access_loss_observer,
        ),
        DemandKind.HOT_ACTIVITY_PAGE: HotActivityDemandAdapter(
            dependencies.client,
            dependencies.conn,
            dependencies.shutdown_event,
            dependencies.hot_sweep_policy,
            dependencies.activity_rpc_timeout_seconds,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
            membership_observer=membership_observer,
        ),
        DemandKind.LIVE_HYDRATION_BATCH: FactHydrationDemandAdapter(
            dependencies.fact_hydration_worker,
            HydrationPriority.FOREGROUND,
            account_id=dependencies.account_id,
        ),
        DemandKind.FULL_SYNC_DM_ENROLLMENT: FullSyncDmEnrollmentDemandAdapter(
            dependencies.full_sync_worker, account_id=dependencies.account_id
        ),
        DemandKind.FULL_SYNC_PAGE: FullSyncDemandAdapter(
            dependencies.full_sync_worker,
            account_id=dependencies.account_id,
            membership_observer=membership_observer,
            access_loss_observer=access_loss_observer,
            validation_reader=read_full_sync_validation,
        ),
        DemandKind.DIALOG_BOOTSTRAP: CanonicalDialogDirectoryDemandAdapter(
            dependencies.dialog_directory,
            dependencies.conn,
        ),
        DemandKind.DIALOG_LIGHT_RECONCILIATION: DialogLightReconciliationDemandAdapter(
            dependencies.dialog_reconciliation_worker, account_id=dependencies.account_id
        ),
        DemandKind.FOLDER_PEER_METADATA: FolderPeerMetadataDemandAdapter(
            dependencies.client, dependencies.conn, dependencies.writer, dependencies.account_id
        ),
        DemandKind.ARCHIVE_BACKFILL: ArchiveBackfillDemandAdapter(
            dependencies.client,
            dependencies.conn,
            dependencies.shutdown_event,
            dependencies.activity_rpc_timeout_seconds,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
            capture_scope=dependencies.client.capture_image_scope,
            claim_scope=dependencies.client.claim_image_scope,
            membership_observer=membership_observer,
        ),
        DemandKind.ARCHIVE_INCREMENTAL: ArchiveIncrementalDemandAdapter(
            dependencies.client,
            dependencies.conn,
            dependencies.shutdown_event,
            demand_freshness_seconds(DemandKind.ARCHIVE_INCREMENTAL),
            dependencies.activity_rpc_timeout_seconds,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
            capture_scope=dependencies.client.capture_image_scope,
            claim_scope=dependencies.client.claim_image_scope,
            membership_observer=membership_observer,
        ),
        DemandKind.COLD_PEER_PAGE: ColdPeerPageDemandAdapter(
            dependencies.client,
            dependencies.conn,
            dependencies.shutdown_event,
            dependencies.cold_backfill_pacing,
            dependencies.activity_rpc_timeout_seconds,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
            membership_observer=membership_observer,
        ),
        DemandKind.CONVERSATION_CONTEXT_PAGE: ConversationContextDemandAdapter(
            dependencies.client,
            dependencies.conn,
            db_path=dependencies.db_path,
            writer=dependencies.writer,
            account_id=dependencies.account_id,
            context=dependencies.context_messages,
            inaccessible_retry=dependencies.context_inaccessible_retry,
        ),
        DemandKind.BACKFILL_HYDRATION_BATCH: FactHydrationDemandAdapter(
            dependencies.fact_hydration_worker,
            HydrationPriority.BACKFILL,
            account_id=dependencies.account_id,
        ),
        DemandKind.FOLDER_SNAPSHOT: FolderProjectionDemandAdapter(
            dependencies.folder_projection_worker,
            account_id=dependencies.account_id,
            verification=dependencies.folder_verification,
        ),
        DemandKind.CONTACT_CATALOGUE: ContactCatalogueDemandAdapter(
            dependencies.conn, dependencies.account_id, dependencies.contact_catalogue_refresher
        ),
        DemandKind.MESSAGE_FACT_REFRESH: MessageFactRefreshDemandAdapter(
            dependencies.message_fact_refresh_deps,
            dependencies.message_fact_refresh_policy,
            account_id=dependencies.account_id,
            shutdown_event=dependencies.shutdown_event,
        ),
        DemandKind.READ_RECEIPT_BATCH: ReadReceiptDemandAdapter(
            dependencies.conn,
            dependencies.read_receipt_batch,
            account_id=dependencies.account_id,
            writer=dependencies.writer,
        ),
        DemandKind.SCHEDULED_REPAIR: ScheduledRepairDemandAdapter(
            dependencies.scheduled_reconciler, account_id=dependencies.account_id
        ),
        DemandKind.SCHEDULED_DISCOVERY: ScheduledDiscoveryDemandAdapter(
            dependencies.scheduled_reconciler, account_id=dependencies.account_id
        ),
        DemandKind.DRAFT_SNAPSHOT: dependencies.draft_owner,
        DemandKind.SELF_PROFILE_MAINTENANCE: SelfProfileMaintenanceDemandAdapter(
            SelfProfileMaintenanceDependencies(
                cadence=dependencies.self_profile_cadence,
                get_me=dependencies.client.get_me,
                update_profile=dependencies.update_self_profile,
                startup=dependencies.startup_identity,
                publish_startup_identity=dependencies.publish_startup_identity,
            ),
            account_id=dependencies.account_id,
        ),
        DemandKind.LINKED_CHAT_REFRESH: LinkedChatFactDemandAdapter(
            dependencies.linked_chat_fact_refresh_port,
            dependencies.conn,
            account_id=dependencies.account_id,
        ),
    }
    validate_durable_adapters(adapters)
    for kind, adapter in adapters.items():
        if getattr(adapter, "demand_kind", None) is not kind:
            raise RuntimeError(f"durable adapter {kind.value} declares the wrong demand kind")
    return MappingProxyType(adapters)


def build_durable_coordinator(
    dependencies: DemandCompositionDependencies,
    *,
    observer: DemandCompositionObserver | None = None,
    request_shutdown: Callable[[], None] | None = None,
) -> TelegramDemandCoordinator:
    """Construct the sole durable executor over the exhaustive adapter map."""
    adapters = build_durable_adapter_map(dependencies, observer=observer)

    def snapshot_reader(
        snapshot: Callable[[SyncDatabaseConnection, float, frozenset[WorkRevision]], DemandStatus | None],
    ) -> Callable[[float, frozenset[WorkRevision]], DemandStatus | None]:
        def read(now: float, excluded: frozenset[WorkRevision]) -> DemandStatus | None:
            with closing(open_sync_db_reader(dependencies.db_path)) as conn:
                return snapshot(conn, now, excluded)

        return read

    status_readers = {
        DemandKind.MESSAGE_FACT_REFRESH: snapshot_reader(
            cast(MessageFactRefreshDemandAdapter, adapters[DemandKind.MESSAGE_FACT_REFRESH]).snapshot_status
        ),
        DemandKind.READ_RECEIPT_BATCH: snapshot_reader(
            cast(ReadReceiptDemandAdapter, adapters[DemandKind.READ_RECEIPT_BATCH]).snapshot_status
        ),
        DemandKind.FULL_SYNC_PAGE: snapshot_reader(
            cast(FullSyncDemandAdapter, adapters[DemandKind.FULL_SYNC_PAGE]).snapshot_status
        ),
        DemandKind.DELTA_GAP_FILL: snapshot_reader(
            cast(DeltaGapFillDemandAdapter, adapters[DemandKind.DELTA_GAP_FILL]).snapshot_status
        ),
        DemandKind.DIALOG_LIGHT_RECONCILIATION: snapshot_reader(
            cast(
                DialogLightReconciliationDemandAdapter, adapters[DemandKind.DIALOG_LIGHT_RECONCILIATION]
            ).snapshot_status
        ),
        DemandKind.DELTA_ACCESS_PROBE: snapshot_reader(
            cast(DeltaAccessProbeDemandAdapter, adapters[DemandKind.DELTA_ACCESS_PROBE]).snapshot_status
        ),
        DemandKind.DM_DELETION_RECONCILIATION: snapshot_reader(
            cast(DmDeletionReconciliationDemandAdapter, adapters[DemandKind.DM_DELETION_RECONCILIATION]).snapshot_status
        ),
    }
    coordinator = TelegramDemandCoordinator(
        adapters,
        dependencies.shutdown_event,
        request_shutdown=request_shutdown,
        observer=observer,
        rpc_eligibility=dependencies.client.rpc_eligibility,
        prepare_durable_retry=dependencies.client.prepare_durable_retry,
        status_readers=status_readers,
    )
    cast(CanonicalDialogDirectoryDemandAdapter, adapters[DemandKind.DIALOG_BOOTSTRAP]).bind_demand_sink(coordinator)
    dependencies.client.set_rpc_eligibility_observer(coordinator.eligibility_changed)
    return coordinator


__all__ = [
    "DemandCompositionClient",
    "DemandCompositionDependencies",
    "build_durable_adapter_map",
    "build_durable_coordinator",
]
