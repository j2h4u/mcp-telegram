"""Lifecycle owner for the one account-wide Telegram draft projection."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol, cast

from mcp_telegram.delivered_update import delivered_observed_datetime, fail_delivered_update
from mcp_telegram.demand_wiring import DemandOfferSink, offer_durable_demand
from mcp_telegram.drafts.contracts import DraftApplyResult, DraftObservation, DraftObservationSource, SnapshotCoverage
from mcp_telegram.drafts.ports import (
    DraftPreflightBusyError,
    DraftPreflightSupersededError,
    DraftProjectionRepository,
    DraftSnapshotGateway,
)
from mcp_telegram.drafts.telethon_adapter import (
    TelethonDraftSnapshotGateway,
    draft_update_event,
    normalize_update_draft,
)
from mcp_telegram.event_handlers import UpdateProcessingBarrier
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.telegram_demand import (
    DemandStatus,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    durable_demand_context,
)
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from mcp_telegram.telegram_rpc_consumers import DemandKind
from mcp_telegram.telegram_rpc_scheduler import (
    TelegramRpcAdmissionDeferred,
    TelegramRpcMethodRecoveryPending,
    rpc_attempt_budget,
)

logger = logging.getLogger(__name__)


class _DraftEventClient(Protocol):
    def add_event_handler(self, callback: object, event: object) -> None: ...

    def remove_event_handler(self, callback: object) -> None: ...


class RuntimeObserver(Protocol):
    """Receive content-free lifecycle observations from draft ownership."""

    def __call__(  # noqa: PLR0913 - mirrors the bounded runtime-observation contract
        self,
        kind: str,
        outcome: str,
        reason_code: str | None,
        *,
        duration_ms: float | None = None,
        payload: Mapping[str, object] | None = None,
        observed_at_ms: int | None = None,
    ) -> None: ...


def _utc_now_ms() -> int:
    return int(time.time() * 1000)


# Canonical retrospective p95 predicate: kind="draft.observed", outcome="applied",
# duration_ms IS NOT NULL, payload.publication_changed=true, and
# payload.barrier_gated=false.  duration_ms is the only latency source; UTC
# fields only delimit the retrospective window. barrier_gated=false deliberately
# measures steady-state callback-to-commit; startup-gated updates remain
# queryable separately with barrier_gated=true.
_REALTIME_LATENCY_BASIS = "callback_to_commit_monotonic"


class DraftMessageOwner:
    """Own raw draft ingestion, durable recovery, and account binding.

    The owner intentionally has no dialog traversal or peer enrichment path:
    ``UpdateDraftMessage`` already supplies every identity used in the local
    draft scope.  It also never interprets callback arrival as a revision.
    """

    demand_kind = DemandKind.DRAFT_SNAPSHOT

    def __init__(  # noqa: PLR0913 - lifecycle dependencies are intentionally explicit
        self,
        client: object,
        repository: DraftProjectionRepository,
        shutdown_event: asyncio.Event,
        update_barrier: UpdateProcessingBarrier,
        *,
        writer: SQLiteWriter,
        observe: RuntimeObserver | None = None,
        snapshot_gateway_factory: Callable[[object, int], DraftSnapshotGateway] = TelethonDraftSnapshotGateway,
        monotonic_clock: Callable[[], float] = time.monotonic,
        utc_now_ms: Callable[[], int] = _utc_now_ms,
    ) -> None:
        self._client = client
        self._event_client = cast(_DraftEventClient, client)
        self._repository = repository
        self._writer = writer
        self._shutdown_event = shutdown_event
        self._update_barrier = update_barrier
        self._observe = observe
        self._snapshot_gateway_factory = snapshot_gateway_factory
        self._monotonic_clock = monotonic_clock
        self._utc_now_ms = utc_now_ms
        self._account_id: int | None = None
        self._snapshot_gateway: DraftSnapshotGateway | None = None
        self._demand_sink: DemandOfferSink | None = None
        self._registered = False
        self._snapshot_lock = asyncio.Lock()

    def register(self) -> None:
        """Register the barrier-gated raw callback before the client connects."""
        if self._registered:
            return
        self._event_client.add_event_handler(self.on_raw_draft_update, draft_update_event())
        self._registered = True

    def unregister(self) -> None:
        """Detach the raw callback during daemon shutdown."""
        if not self._registered:
            return
        self._event_client.remove_event_handler(self.on_raw_draft_update)
        self._registered = False

    async def bind_account(self, account_id: int) -> None:
        """Fence all subsequent observations to the authenticated account."""
        if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
            raise ValueError("account_id must be positive")
        if self._account_id is not None and self._account_id != account_id:
            raise RuntimeError("draft owner cannot change account within one daemon lifetime")
        await self._writer.run(lambda conn: self._repository.for_connection(conn).bind_account(account_id))
        self._account_id = account_id
        self._snapshot_gateway = self._snapshot_gateway_factory(self._client, account_id)

    def bind_demand_sink(self, sink: DemandOfferSink) -> None:
        """Attach the process-wide coordinator after durable composition exists."""
        self._demand_sink = sink

    async def request_recovery(self, reason: str) -> None:
        """Durably coalesce a startup, reconnect, or ambiguity recovery signal."""
        if self._account_id is None:
            return
        observed_at = datetime.now(UTC)
        await self._writer.run(
            lambda conn: self._repository.for_connection(conn).mark_recovery_needed(
                reason=reason, observed_at=observed_at
            )
        )
        sink = self._demand_sink
        if sink is not None:
            offer_durable_demand(sink, self.demand_kind)
        self._record("draft.recovery", "requested", reason)

    async def refresh_for_mutation(self) -> bool:
        """Publish one explicit preflight through the existing snapshot owner."""
        if self._snapshot_lock.locked():
            raise DraftPreflightBusyError("draft reconciliation is already in progress; retry after it completes")
        async with self._snapshot_lock:
            try:
                return await self._refresh_mutation_snapshot()
            finally:
                self._offer_pending()

    async def refresh_after_mutation(self, deadline: float) -> bool:
        """Wait within the original command deadline, then acquire a fresh snapshot."""
        async with asyncio.timeout_at(deadline):
            await self._snapshot_lock.acquire()
        try:
            due_at = self._repository.recovery_due_at()
            if due_at is not None:
                remaining = max(0.0, due_at - time.time())
                if remaining:
                    async with asyncio.timeout_at(deadline):
                        await asyncio.sleep(remaining)
            return await self._refresh_mutation_snapshot()
        finally:
            self._snapshot_lock.release()
            self._offer_pending()

    def _offer_pending(self) -> None:
        if self._demand_sink is not None:
            offer_durable_demand(self._demand_sink, self.demand_kind)

    async def _refresh_mutation_snapshot(self) -> bool:
        gateway = self._snapshot_gateway
        if gateway is None or self._shutdown_event.is_set():
            raise RuntimeError("draft synchronization is not ready")
        now = time.time()
        claim = await self._claim_with_custody(
            self._writer.run(lambda conn: self._repository.for_connection(conn).claim_mutation_preflight(now=now)), now
        )
        if claim is None:
            raise DraftPreflightBusyError("draft reconciliation is already in progress; retry after it completes")
        try:
            coverage, observations = await gateway.fetch_all_drafts()
            result = await self._publish_snapshot(coverage, observations, claim, now)
        except BaseException:
            await self._release_claim_owned(claim, now)
            raise
        if result.decision == "snapshot_superseded":
            raise DraftPreflightSupersededError("draft snapshot was superseded by newer evidence")
        return result.accepted

    async def on_raw_draft_update(self, update: object) -> None:
        """Report required callback failures before Telethon can swallow them."""
        try:
            await self._apply_raw_draft_update(update)
        except BaseException:
            fail_delivered_update()
            raise

    async def _apply_raw_draft_update(self, update: object) -> None:
        """Persist one raw update after the startup account barrier opens.

        This callback deliberately performs no Telegram RPC and no peer lookup.
        """
        barrier_gated = not self._update_barrier.is_open
        receipt_monotonic = self._monotonic_clock()
        receipt_utc_ms = self._utc_now_ms()
        await self._update_barrier.wait(self._shutdown_event)
        account_id = self._account_id
        if account_id is None:
            fail_delivered_update()
            await self.request_recovery("account_unbound")
            return
        observation = normalize_update_draft(
            update,
            account_id=account_id,
            source=DraftObservationSource.REALTIME,
            observed_at=delivered_observed_datetime(),
        )
        if observation is None:
            await self.request_recovery("normalization_incomplete")
            return
        try:
            result = await self._writer.run(
                lambda conn: self._repository.for_connection(conn).apply_realtime(observation)
            )
        except Exception:  # noqa: BLE001 - recovery preserves the next authoritative path
            fail_delivered_update()
            await self.request_recovery("realtime_persistence_failed")
            self._record("draft.observed", "deferred", "persistence_failed")
            return
        if observation.ambiguity or result.ambiguous:
            await self.request_recovery("ambiguous_realtime")
        duration_ms: float | None = None
        payload: Mapping[str, object] | None = None
        commit_utc_ms: int | None = None
        if result.accepted:
            commit_utc_ms = self._utc_now_ms()
            duration_ms = max(0.0, (self._monotonic_clock() - receipt_monotonic) * 1000)
            payload = {
                "barrier_gated": barrier_gated,
                "commit_utc_ms": commit_utc_ms,
                "latency_basis": _REALTIME_LATENCY_BASIS,
                "publication_changed": result.publication_changed,
                "receipt_utc_ms": receipt_utc_ms,
            }
        self._record(
            "draft.observed",
            "applied" if result.accepted else "ignored",
            result.decision or observation.disposition.value,
            duration_ms=duration_ms,
            payload=payload,
            observed_at_ms=commit_utc_ms,
        )

    def _selected(self) -> WorkRevision | None:
        account_id = self._account_id
        if account_id is None:
            return None
        due_at = self._repository.recovery_due_at()
        revision = self._repository.recovery_revision(account_id)
        if due_at is None or revision is None:
            return None
        return WorkRevision(WorkKey(self.demand_kind, account_id, "account-draft-recovery"), repr(revision))

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        """Expose only a durable repository request to the coordinator."""
        if self._snapshot_lock.locked():
            return None
        return self._durable_status(now, excluded=excluded)

    def _durable_status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        if self._account_id is None:
            return None
        due_at = self._repository.recovery_due_at()
        selected = self._selected()
        return (
            None
            if due_at is None or selected is None or selected in excluded
            else DemandStatus(release_at=due_at, selected=selected)
        )

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        """Apply one account-wide snapshot without allowing a stale baseline to win."""
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected = budget.selected
        if selected is None:
            raise ValueError("draft demand requires a selected revision")
        if self._snapshot_lock.locked():
            return SliceOutcome(selected, SliceOutcomeKind.RETRYABLE_FAILURE)
        async with self._snapshot_lock:
            try:
                return await self._run_snapshot_slice(budget, selected)
            finally:
                self._offer_pending()

    async def _run_snapshot_slice(self, budget: RpcAttemptBudget, selected: WorkRevision) -> SliceOutcome:
        current = self._slice_status(selected, budget)
        if isinstance(current, SliceOutcome):
            return current
        snapshot_run = await self._prepare_snapshot_run(budget)
        if snapshot_run is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        gateway, claim_token = snapshot_run
        fetched = await self._fetch_snapshot(gateway, claim_token, current.release_at, budget, selected)
        if isinstance(fetched, SliceOutcome):
            return fetched
        coverage, observations = fetched
        try:
            result = await self._publish_snapshot(coverage, observations, claim_token, current.release_at)
        except BaseException:
            await self._release_claim_owned(claim_token, current.release_at)
            raise
        if not result.accepted:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if result.work_revision is None:
            raise RuntimeError("accepted draft snapshot has no committed work revision")
        return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, result.work_revision)

    def _slice_status(self, selected: WorkRevision, budget: RpcAttemptBudget) -> DemandStatus | SliceOutcome:
        current = self._durable_status(time.time())
        if current is None or current.selected != selected:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if not current.is_ready(time.time()) or (budget.exhausted and not budget.can_prepare_retry):
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        return current

    async def _fetch_snapshot(
        self,
        gateway: DraftSnapshotGateway,
        claim_token: int,
        due_at: float,
        budget: RpcAttemptBudget,
        selected: WorkRevision,
    ) -> tuple[SnapshotCoverage, tuple[DraftObservation, ...]] | SliceOutcome:
        try:
            with durable_demand_context(self.demand_kind):
                with rpc_attempt_budget(budget):
                    return await gateway.fetch_all_drafts()
        except TelegramRpcAdmissionDeferred, TelegramRpcMethodRecoveryPending:
            await self._release_claim_owned(claim_token, due_at)
            raise
        except RpcAttemptBudgetExhaustedError:
            await self._release_claim_owned(claim_token, due_at)
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        except BaseException:
            await self._release_claim_owned(claim_token, due_at)
            raise

    async def _prepare_snapshot_run(
        self,
        budget: RpcAttemptBudget,
    ) -> tuple[DraftSnapshotGateway, int] | None:
        account_id = self._account_id
        gateway = self._snapshot_gateway
        now = time.time()
        if account_id is None or gateway is None or (budget.exhausted and not budget.can_prepare_retry):
            return None
        status = self._durable_status(now)
        if status is None or not status.is_ready(now):
            return None
        claim_token = await self._claim_with_custody(
            self._writer.run(lambda conn: self._repository.for_connection(conn).claim_recovery(now=now)), now
        )
        if claim_token is None:
            return None
        return gateway, claim_token

    async def _claim_with_custody(self, claim: Awaitable[int | None], due_at: float) -> int | None:
        task = asyncio.ensure_future(claim)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001 - inspect the finished storage task below
                    break
            try:
                token = task.result()
            except Exception as error:  # noqa: BLE001 - cancellation remains authoritative after storage drain
                logger.error("draft_claim_drain_failed error_type=%s", type(error).__name__)
                raise asyncio.CancelledError from None
            if token is not None:
                await self._release_claim_owned(token, due_at)
            raise

    async def _release_claim_owned(self, claim_token: int, due_at: float) -> None:
        task = asyncio.create_task(self._release_claim(claim_token, due_at))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                continue
            except Exception:  # noqa: BLE001 - inspect the finished storage task below
                break
        try:
            task.result()
        except Exception as error:
            if not cancelled:
                raise
            logger.error("draft_release_drain_failed error_type=%s", type(error).__name__)
        if cancelled:
            raise asyncio.CancelledError

    async def _publish_snapshot(
        self,
        coverage: SnapshotCoverage,
        observations: tuple[DraftObservation, ...],
        claim_token: int,
        due_at: float,
    ) -> DraftApplyResult:
        if not coverage.authoritative:
            reason = _snapshot_recovery_reason(coverage)
            await self._release_claim_owned(claim_token, due_at)
            self._record("draft.recovery", "deferred", reason)
            return DraftApplyResult(accepted=False, decision=reason)
        publication = asyncio.create_task(
            self._writer.run(
                lambda conn: self._repository.for_connection(conn).apply_snapshot(
                    observations, coverage, claim_token=claim_token
                )
            )
        )
        try:
            result = await asyncio.shield(publication)
        except asyncio.CancelledError:
            while not publication.done():
                try:
                    await asyncio.shield(publication)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001 - inspect the finished storage task below
                    break
            try:
                publication.result()
            except Exception as error:  # noqa: BLE001 - cancellation remains authoritative after storage drain
                logger.error("draft_publication_drain_failed error_type=%s", type(error).__name__)
            raise
        if result.ambiguous or not result.accepted:
            await self._release_claim_owned(claim_token, due_at)
        self._record("draft.recovery", "applied" if result.accepted else "ignored", result.decision)
        return result

    async def _release_claim(self, claim_token: int, due_at: float) -> None:
        """Restore the selected durable request after a slice did not publish."""
        await self._writer.run(
            lambda conn: self._repository.for_connection(conn).release_recovery_claim(
                claim_token=claim_token, due_at=due_at
            )
        )
        sink = self._demand_sink
        if sink is not None:
            offer_durable_demand(sink, self.demand_kind)
        self._record("draft.recovery", "deferred", "claim_released")

    def _record(  # noqa: PLR0913 - mirrors the bounded runtime-observation contract
        self,
        kind: str,
        outcome: str,
        reason_code: str | None,
        *,
        duration_ms: float | None = None,
        payload: Mapping[str, object] | None = None,
        observed_at_ms: int | None = None,
    ) -> None:
        observer = self._observe
        if observer is not None:
            observer(
                kind,
                outcome,
                reason_code,
                duration_ms=duration_ms,
                payload=payload,
                observed_at_ms=observed_at_ms,
            )


__all__ = ["DraftMessageOwner", "RuntimeObserver"]


def _snapshot_recovery_reason(coverage: SnapshotCoverage) -> str:
    if coverage.unexpected_update_count:
        return "snapshot_unexpected_update"
    if not coverage.response_complete or coverage.has_updates_too_long:
        return "snapshot_coverage_incomplete"
    if coverage.source_order_at is None:
        return "snapshot_source_order_missing"
    return "snapshot_invalid"
