"""DeltaSyncWorker — forward gap-fill engine for v1.5 Persistent Sync.

Fetches messages newer than the committed forward cursor per dialog in bounded
maintenance cycles. Idempotent: dialogs with no gap complete instantly when
the forward history port returns an empty page.

Architecture:
- Mirrors FullSyncWorker structural pattern (history port/conn/shutdown_event).
- Fetches forward pages vs FullSyncWorker's backward pages.
- Runs as a paced background maintenance loop, not as a blocking startup sweep.
- Only processes dialogs with status='synced' — FullSyncWorker handles
  'syncing' and 'not_synced' dialogs.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import wraps
from typing import Protocol, cast

from .access_lifecycle import (
    AccessLossResult,
    complete_access_revalidation,
    record_access_recovery_observation,
    restore_access_after_revalidation,
    set_access_lost,
    stamp_access_revalidation,
)
from .dialog_identity import ensure_dialog_identity_baseline
from .entity_profile.membership import MembershipSignalCounts
from .entity_profile.repository import bound_profile_account
from .flood import TelegramRpcThrottled, _raise_if_latched
from .history_enrollment import full_history_enabled, request_delta_refresh
from .hydration_queue import HydrationPriority
from .image_authorization import ScopeToken
from .message_contracts import ExtractedMessage
from .message_deletion_evidence import DmScanReceipt
from .message_history.contracts import (
    MESSAGE_HISTORY_PAGE_SIZE,
    HistoryAccessObservation,
    HistoryAccessProbeResult,
    MessageHistoryAccessLostError,
    MessageHistoryUnavailableError,
)
from .message_history.identity_intake import publish_page_identities
from .message_history.ports import ForwardGapPagePort
from .messages.sqlite_bundle import (
    ReceivedMessageScopeChangedError,
    insert_messages_with_fts,
    persist_received_messages,
)
from .observation_order import allocate_observation_order
from .reactions.contracts import ReactionAggregateSource, ReactionObservationBoundary
from .reactions.persistence import allocate_observation_boundary
from .sqlite_writer import SQLiteWriter
from .sync_read_model import (
    DM_DELETION_POLICY_VERSION,
    DM_DELETION_RECONCILIATION_STATE_KEY,
    DmDeletionCheckpoint,
    InvalidDmDeletionCheckpointError,
    decode_dm_deletion_checkpoint,
    dm_deletion_reconciliation_is_blocked,
    encode_dm_deletion_checkpoint,
)
from .sync_transactions import note_activity_fact_change, require_write_transaction, write_transaction
from .telegram_demand import (
    AcquisitionKind,
    DeltaGapFillObservationHook,
    DemandStatus,
    DemandToken,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    RpcReadTimeoutError,
    UnclassifiedTelegramDemandError,
    acquisition_context,
    current_demand_token,
    durable_demand_context,
)
from .telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from .telegram_rpc_consumers import DemandKind
from .telegram_rpc_scheduler import (
    RpcAdmissionClosedError,
    RpcAdmissionExpiredError,
    RpcAdmissionSaturatedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcSource,
    rpc_attempt_budget,
    rpc_scope,
)

logger = logging.getLogger(__name__)


def _target_dialog_id(target: str, expected_prefix: str) -> int | None:
    prefix, separator, raw_dialog_id = target.partition(":")
    if prefix != expected_prefix or not separator:
        return None
    try:
        dialog_id = int(raw_dialog_id)
    except ValueError:
        return None
    return dialog_id if dialog_id != 0 and str(dialog_id) == raw_dialog_id else None


@contextmanager
def _delta_demand_scope(kind: DemandKind, acquisition_kind: AcquisitionKind) -> Iterator[None]:
    """Install a precise root for direct calls while preserving an adapter root."""
    try:
        token = current_demand_token()
    except UnclassifiedTelegramDemandError:
        with durable_demand_context(kind):
            with acquisition_context(acquisition_kind):
                yield
        return
    if token.kind is not kind and not (
        kind is DemandKind.DELTA_GAP_FILL and token.kind is DemandKind.DELTA_ACCESS_PROBE
    ):
        raise UnclassifiedTelegramDemandError("delta worker inherited an incompatible demand root")
    else:
        with acquisition_context(acquisition_kind):
            yield


@contextmanager
def _delta_root_scope(kind: DemandKind) -> Iterator[None]:
    """Reuse the coordinator's bounded root or create one for direct calls."""
    with durable_demand_context(kind):
        yield


def _delta_rpc_scope[**P, R](
    kind: DemandKind,
    acquisition_kind: AcquisitionKind,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Give delta and access-recovery operations precise demand identity."""

    def decorate(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @wraps(func)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            with _delta_demand_scope(kind, acquisition_kind):
                with rpc_scope(TelegramRpcSource.DELTA_SYNC):
                    return await func(*args, **kwargs)

        return wrapped

    return decorate


# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccessProbePolicy:
    """Budgeted cold policy for access-lost archive revalidation."""

    enabled: bool
    cooldown_seconds: int


# Automatic forward-delta fallback cadence, measured from the durable
# last_delta_checked_at (or last_synced_at when no delta checkpoint exists).
DELTA_AUTOMATIC_REFRESH_INTERVAL_S: int = 2 * 60 * 60
_DM_GAP_SCAN_RPC_CHUNK = 100
_DM_GAP_SCAN_PERIOD_S = 7 * 24 * 60 * 60
_DM_GAP_SCAN_STATE_KEY = DM_DELETION_RECONCILIATION_STATE_KEY
_DM_GAP_SCAN_POLICY_VERSION = DM_DELETION_POLICY_VERSION

_SELECT_SYNCED_DIALOGS_FOR_DELTA_SQL = """
SELECT sd.dialog_id, sd.last_synced_at, sd.last_delta_checked_at, sd.delta_refresh_requested_at, sd.delta_message_id, sd.delta_retry_at, sd.delta_refresh_generation,
       COALESCE(g.value, 0), COALESCE(pc.value, 0)
FROM synced_dialogs sd
LEFT JOIN daemon_state g ON g.key = 'delta_completion_generation:' || sd.dialog_id
LEFT JOIN daemon_state pc ON pc.key = 'delta_peer_cursor'
JOIN full_history_enrollment fhe ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1
WHERE sd.status = 'synced'
"""


def _delta_completion_generation_key(dialog_id: int) -> str:
    return f"delta_completion_generation:{dialog_id}"


def _delta_completion_generation(conn: sqlite3.Connection, dialog_id: int) -> int:
    row = cast(
        tuple[str | None] | None,
        conn.execute(
            "SELECT value FROM daemon_state WHERE key=?", (_delta_completion_generation_key(dialog_id),)
        ).fetchone(),
    )
    return int(row[0]) if row and row[0] is not None else 0


def _delta_selection_is_current(
    conn: sqlite3.Connection,
    dialog_id: int,
    expected_cursor: int,
    generation: int,
    expected_completion_generation: int | None,
) -> bool:
    row = cast(
        tuple[int, int | None] | None,
        conn.execute(
            "SELECT COALESCE(delta_message_id,0),delta_refresh_generation FROM synced_dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    return (
        row is not None
        and (int(row[0]), int(row[1] or 0)) == (expected_cursor, generation)
        and (
            expected_completion_generation is None
            or _delta_completion_generation(conn, dialog_id) == expected_completion_generation
        )
    )


# Stamp delta checkpoint on successful delta completion.
# Distinct from FullSyncWorker's _UPDATE_PROGRESS_DONE_SQL (different column set).
_UPDATE_DELTA_CHECKPOINT_SQL = (
    "UPDATE synced_dialogs "
    "SET last_synced_at = ?, last_delta_checked_at = ?, delta_refresh_requested_at = CASE WHEN delta_refresh_generation=? THEN NULL ELSE delta_refresh_requested_at END "
    "WHERE dialog_id = ? AND EXISTS (SELECT 1 FROM full_history_enrollment WHERE dialog_id = ? AND enabled = 1)"
)

_SELECT_DM_GAP_DIALOGS_SQL = """
SELECT sd.dialog_id
  FROM synced_dialogs AS sd
  JOIN full_history_enrollment AS fhe
    ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1
  JOIN entities AS entity ON entity.id = sd.dialog_id
 WHERE sd.status = 'synced'
   AND entity.type IN ('user', 'bot')

 ORDER BY sd.dialog_id
"""


_DmGapScanState = DmDeletionCheckpoint


class DmGapScanStateError(RuntimeError):
    """Persisted DM reconciliation state is invalid and must fail closed."""


class DmGapScanStaleError(DmGapScanStateError):
    """The selected DM scan revision was replaced before its commit."""


class DmGapScanPage(Protocol):
    """Event-handler seam for one bounded Telegram deletion lookup page."""

    def run_dm_gap_scan_page(self, dialog_id: int, message_ids: Sequence[int]) -> Awaitable[DmScanReceipt]: ...


def _delta_gap_fill_error_result(exc: BaseException) -> tuple[str, str]:
    for error_type, result in (
        (TelegramRpcAdmissionDeferred, ("deferred", "admission_deferred")),
        (RpcAdmissionSaturatedError, ("deferred", "admission_saturated")),
        (RpcAdmissionExpiredError, ("deferred", "admission_expired")),
        (RpcAttemptBudgetExhaustedError, ("deferred", "budget_exhausted")),
        (RpcReadTimeoutError, ("deferred", "sender_timeout")),
        (TelegramRpcThrottled, ("deferred", "flood_wait")),
        (asyncio.CancelledError, ("failed", "cancelled")),
        (MessageHistoryUnavailableError, ("failed", "history_unavailable")),
    ):
        if isinstance(exc, error_type):
            return result
    return "failed", "error"


def _load_dm_gap_scan_state(conn: sqlite3.Connection) -> _DmGapScanState | None:
    row = cast(
        tuple[object, ...] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key = ?", (_DM_GAP_SCAN_STATE_KEY,)).fetchone(),
    )
    return decode_dm_deletion_checkpoint(row)


def _dm_gap_scan_revision(state: _DmGapScanState | None) -> str:
    if state is None:
        return "idle"
    return repr((state.generation, state.dialog_id_cursor, state.message_cursor, state.policy_version, state.status))


def _store_dm_gap_scan_state(conn: sqlite3.Connection, state: _DmGapScanState) -> None:
    require_write_transaction(conn)
    conn.execute(
        "INSERT OR REPLACE INTO daemon_state(key, value) VALUES (?, ?)",
        (_DM_GAP_SCAN_STATE_KEY, encode_dm_deletion_checkpoint(state)),
    )


def _dm_gap_scan_dialog_ids(conn: sqlite3.Connection) -> tuple[int, ...]:
    rows = cast(Sequence[tuple[object]], conn.execute(_SELECT_DM_GAP_DIALOGS_SQL).fetchall())
    return tuple(int(cast(int, dialog_id)) for (dialog_id,) in rows)


def _dm_gap_scan_page_ids(
    conn: sqlite3.Connection,
    dialog_id: int,
    scan_started_at: int,
    message_cursor: int,
) -> tuple[int, ...]:
    rows = cast(
        Sequence[tuple[object]],
        conn.execute(
            "SELECT message_id FROM messages "
            "WHERE dialog_id = ? AND is_deleted = 0 AND sent_at < ? AND message_id > ? "
            "ORDER BY message_id LIMIT ?",
            (dialog_id, scan_started_at, message_cursor, _DM_GAP_SCAN_RPC_CHUNK),
        ).fetchall(),
    )
    return tuple(int(cast(int, message_id)) for (message_id,) in rows)


def _dm_scan_transition(
    state: _DmGapScanState,
    *,
    status: str,
    reason: str | None,
    changed_at: int,
) -> _DmGapScanState:
    return _DmGapScanState(
        status,
        state.generation,
        state.scan_started_at,
        state.dialog_id_cursor,
        state.message_cursor,
        state.next_run_at,
        _DM_GAP_SCAN_POLICY_VERSION,
        reason,
        changed_at,
    )


def _prepare_legacy_dm_scan_state(state: _DmGapScanState, changed_at: int) -> _DmGapScanState:
    if state.status == "running":
        return _dm_scan_transition(state, status="suspended", reason="legacy_generation_review", changed_at=changed_at)
    return _dm_scan_transition(state, status=state.status, reason=None, changed_at=changed_at)


def prepare_dm_deletion_reconciliation(conn: sqlite3.Connection, *, now: int | None = None) -> None:
    """Quarantine unfinished legacy work and interrupted claims before registration."""
    with write_transaction(conn):
        try:
            state = _load_dm_gap_scan_state(conn)
        except InvalidDmDeletionCheckpointError:
            logger.warning("dm_deletion_reconciliation_checkpoint_invalid_during_prepare")
            return
        if state is None:
            return
        changed_at = int(time.time()) if now is None else now
        if changed_at < 0:
            raise ValueError("now must be non-negative")

        if state.policy_version is None:
            state = _prepare_legacy_dm_scan_state(state, changed_at)
        elif state.status == "verifying":
            state = _dm_scan_transition(state, status="suspended", reason="interrupted", changed_at=changed_at)
        else:
            return

        _store_dm_gap_scan_state(conn, state)


class AccessProbe(Protocol):
    """Existing narrow access probe kept separate from paged history ports."""

    def capture_scope(self) -> ScopeToken | None: ...

    def claim_scope(self, token: ScopeToken) -> bool: ...

    async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult: ...


@dataclass(frozen=True, slots=True)
class _ProbeError:
    observed_at: int
    order: int
    error: BaseException
    scope: ScopeToken


@dataclass(frozen=True, slots=True)
class _DeltaFetchOutcome:
    rows: list[ExtractedMessage]
    result: int | None = None
    completed: bool = True
    reaction_observed_at: int | None = None
    observation_order: int | None = None


@dataclass(frozen=True, slots=True)
class _DeltaGapFillSliceOutcome:
    outcome: str
    attempts_before: int
    recovery_completed: bool | None = None


def _delta_skip_anchor(last_synced_at: int | None, last_delta_checked_at: int | None) -> int | None:
    """Return the durable checkpoint anchoring the automatic refresh cadence."""
    if last_delta_checked_at is not None:
        return last_delta_checked_at
    return last_synced_at


def _delta_release_at(
    last_synced_at: int | None,
    last_delta_checked_at: int | None,
    refresh_requested_at: int | None,
) -> float:
    if refresh_requested_at is not None:
        return float(refresh_requested_at)
    anchor = _delta_skip_anchor(last_synced_at, last_delta_checked_at)
    if anchor is None:
        return 0.0
    return float(anchor + DELTA_AUTOMATIC_REFRESH_INTERVAL_S)


# ---------------------------------------------------------------------------
# DeltaSyncWorker
# ---------------------------------------------------------------------------


class DeltaSyncWorker:
    """Forward gap-fill engine for one bounded page per demand slice."""

    def __init__(
        self,
        history_port: ForwardGapPagePort,
        conn: sqlite3.Connection,
        shutdown_event: asyncio.Event,
        *,
        writer: SQLiteWriter,
    ) -> None:
        self._history_port = history_port
        self._conn = conn
        self._writer = writer
        self._shutdown_event = shutdown_event
        self._last_delta_slice_completed = False
        self._last_delta_slice_observation_order: int | None = None
        self._last_delta_slice_succeeded = False
        self._last_delta_slice_stale = False
        self._last_delta_slice_committed_revision: str | None = None
        self._last_delta_slice_error: BaseException | None = None
        self._last_delta_slice_access_lost = False
        self._last_delta_slice_skipped = False
        self._last_delta_page_metrics: dict[str, int] = {}
        self._delta_gap_fill_observation_enabled = False

    def _stamp_delta_checkpoint(
        self, conn: sqlite3.Connection, dialog_id: int, checked_at: int, generation: int
    ) -> None:
        require_write_transaction(conn)
        result = conn.execute(_UPDATE_DELTA_CHECKPOINT_SQL, (checked_at, checked_at, generation, dialog_id, dialog_id))
        if result.rowcount:
            key = _delta_completion_generation_key(dialog_id)
            row = cast(tuple[str] | None, conn.execute("SELECT value FROM daemon_state WHERE key=?", (key,)).fetchone())
            completed = int(row[0]) if row and row[0] is not None else 0
            conn.execute("INSERT OR REPLACE INTO daemon_state(key,value) VALUES(?,?)", (key, str(completed + 1)))

    @_delta_rpc_scope(DemandKind.DELTA_GAP_FILL, AcquisitionKind.MESSAGE_HISTORY_PAGE)
    async def fetch_delta_slice_for_dialog(  # noqa: PLR0913
        self,
        dialog_id: int,
        *,
        expected_completion_generation: int | None = None,
        expected_revision: str | None = None,
        profile_owner_account_id: int | None = None,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        access_loss_observer: Callable[[MembershipSignalCounts], None] | None = None,
        recovery: _DurableAccessRecovery | None = None,
    ) -> int:
        """Fetch and commit one resumable forward-history page."""
        self._reset_delta_slice_state()

        def read_start(conn: sqlite3.Connection) -> tuple[int, int] | None:
            if not full_history_enabled(conn, dialog_id):
                return None
            row = cast(
                tuple[int, int | None] | None,
                conn.execute(
                    "SELECT COALESCE(delta_message_id,0),delta_refresh_generation FROM synced_dialogs WHERE dialog_id=?",
                    (dialog_id,),
                ).fetchone(),
            )
            if row is None:
                return None
            cursor, generation = int(row[0]), int(row[1] or 0)
            if expected_revision is not None and expected_revision != (
                f"{cursor}:{generation}:{_delta_completion_generation(conn, dialog_id)}"
            ):
                return None
            return cursor, generation

        start = await self._writer.run(read_start)
        if start is None:
            self._last_delta_slice_stale = True
            return 0
        cursor, generation = start
        outcome = await self._collect_delta_slice(
            dialog_id,
            cursor,
            generation,
            profile_owner_account_id,
            access_loss_observer,
            expected_completion_generation=expected_completion_generation,
            recovery=recovery,
        )
        if outcome.result is not None:
            return outcome.result
        return await self._commit_delta_slice(
            dialog_id,
            outcome,
            generation,
            cursor,
            expected_completion_generation,
            profile_owner_account_id,
            membership_observer,
            recovery,
        )

    def _reset_delta_slice_state(self) -> None:
        self._last_delta_slice_completed = False
        self._last_delta_slice_observation_order = None
        self._last_delta_slice_succeeded = False
        self._last_delta_slice_stale = False
        self._last_delta_slice_committed_revision = None
        self._last_delta_slice_error = None
        self._last_delta_slice_access_lost = False
        self._last_delta_slice_skipped = False
        self._last_delta_page_metrics = {}

    async def _collect_delta_slice(  # noqa: PLR0913
        self,
        dialog_id: int,
        max_known_id: int,
        generation: int,
        owner: int | None,
        observer: Callable[[MembershipSignalCounts], None] | None,
        *,
        expected_completion_generation: int | None = None,
        recovery: _DurableAccessRecovery | None = None,
    ) -> _DeltaFetchOutcome:
        scope = self._history_port.capture_scope()
        if scope is None or (owner is not None and scope.scope.account_id != owner):
            self._last_delta_slice_stale = True
            return _DeltaFetchOutcome([], 0)

        observation = await self._writer.run(
            lambda conn: self._prepare_delta_observation(
                conn, dialog_id, max_known_id, generation, scope, expected_completion_generation, recovery
            )
        )
        if observation is None or not self._history_port.claim_scope(scope):
            self._last_delta_slice_stale = True
            return _DeltaFetchOutcome([], 0)
        return await self._collect_delta_slice_scoped(
            dialog_id, max_known_id, generation, owner, observer, scope, observation
        )

    @staticmethod
    def _prepare_delta_observation(  # noqa: PLR0913, PLR0917
        conn: sqlite3.Connection,
        dialog_id: int,
        max_known_id: int,
        generation: int,
        scope: ScopeToken,
        expected_completion_generation: int | None,
        recovery: _DurableAccessRecovery | None,
    ) -> tuple[int, int, int] | None:
        with write_transaction(conn):
            if recovery is not None and (
                not full_history_enabled(conn, dialog_id)
                or bound_profile_account(conn) != scope.scope.account_id
                or not _recovery_is_current(conn, recovery)
            ):
                return None
            if expected_completion_generation is not None and (
                not full_history_enabled(conn, dialog_id)
                or bound_profile_account(conn) != scope.scope.account_id
                or conn.execute(
                    "SELECT 1 FROM synced_dialogs WHERE dialog_id=? AND status='synced'", (dialog_id,)
                ).fetchone()
                is None
                or not _delta_selection_is_current(
                    conn, dialog_id, max_known_id, generation, expected_completion_generation
                )
            ):
                return None
            identity_revision = ensure_dialog_identity_baseline(conn, dialog_id)
            return identity_revision, int(time.time()), allocate_observation_order(conn)

    async def _collect_delta_slice_scoped(  # noqa: PLR0911, PLR0913, PLR0917 - distinct RPC outcomes
        self,
        dialog_id: int,
        max_known_id: int,
        generation: int,
        owner: int | None,
        observer: Callable[[MembershipSignalCounts], None] | None,
        scope: ScopeToken,
        observation: tuple[int, int, int],
    ) -> _DeltaFetchOutcome:
        identity_revision, reaction_observed_at, observation_order = observation
        try:
            page = await self._history_port.fetch_page(
                dialog_id,
                after_message_id=max_known_id,
                should_stop=self._shutdown_event.is_set,
            )
        except TelegramRpcAdmissionDeferred as exc:
            self._last_delta_slice_error = exc
            return _DeltaFetchOutcome([], 0)
        except (RpcAdmissionSaturatedError, RpcAdmissionExpiredError) as exc:
            self._last_delta_slice_error = exc
            return _DeltaFetchOutcome([], 0)
        except TelegramRpcThrottled as exc:
            _raise_if_latched(exc)
            self._last_delta_slice_error = exc
            return _DeltaFetchOutcome([], 0)
        except MessageHistoryAccessLostError as exc:
            await self._handle_delta_access_loss(dialog_id, exc, generation, owner, observation_order, observer)
            return _DeltaFetchOutcome([], 0)
        except (MessageHistoryUnavailableError, TimeoutError) as exc:
            logger.warning("delta_slice_rpc_error dialog_id=%d error=%s", dialog_id, exc)
            self._last_delta_slice_error = exc
            return _DeltaFetchOutcome([], 0)

        accepted = await self._writer.run(
            lambda conn: publish_page_identities(
                conn,
                self._history_port,
                scope,
                page,
                dialog_id=dialog_id,
                identity_revision=identity_revision,
                observation_order=observation_order,
            )
        )
        if not accepted:
            self._last_delta_slice_stale = True
            return _DeltaFetchOutcome([], 0)
        rows = [replace(row, observation_order=observation_order) for row in page.messages]
        if self._delta_gap_fill_observation_enabled:
            unique_keys = {(row.message.dialog_id, row.message.message_id) for row in rows}
            self._last_delta_page_metrics = {
                "page_count": 1,
                "empty_page_count": int(not rows),
                "fetched_count": len(rows),
                "duplicate_count": len(rows) - len(unique_keys),
                "preexisting_key_count": 0,
                "new_key_count": 0,
                "uncommitted_unique_count": len(unique_keys),
            }
        return _DeltaFetchOutcome(
            rows,
            completed=page.complete,
            reaction_observed_at=reaction_observed_at,
            observation_order=observation_order,
        )

    async def _handle_delta_access_loss(  # noqa: PLR0913, PLR0917
        self,
        dialog_id: int,
        error: MessageHistoryAccessLostError,
        generation: int,
        owner: int | None,
        observation_order: int,
        observer: Callable[[MembershipSignalCounts], None] | None,
    ) -> None:
        observed_at = int(time.time())
        result = await self._writer.run(
            lambda conn: self._persist_access_loss(
                conn, dialog_id, error.reason_code, generation, owner, observation_order, observed_at
            )
        )
        if observer is not None:
            try:
                observer(result.membership_counts)
            except Exception:  # noqa: BLE001
                logger.debug("membership_observation_failed")
        self._last_delta_slice_access_lost = result.changed
        self._last_delta_slice_stale = not result.changed

    def _persist_access_loss(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        dialog_id: int,
        reason: str,
        generation: int,
        owner: int | None,
        order: int,
        observed_at: int,
    ) -> AccessLossResult:
        with write_transaction(conn):
            return set_access_lost(
                conn,
                dialog_id,
                observed_at,
                reason=reason,
                access_scope="history",
                refresh_generation=generation,
                profile_owner_account_id=owner,
                observation_order=order,
                membership_revision_at=observed_at,
                processing_at=int(time.time()),
            )

    async def _commit_delta_slice(  # noqa: PLR0913, PLR0917
        self,
        dialog_id: int,
        outcome: _DeltaFetchOutcome,
        generation: int,
        expected_cursor: int,
        expected_completion_generation: int | None,
        profile_owner_account_id: int | None = None,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        recovery: _DurableAccessRecovery | None = None,
    ) -> int:
        continuation_required = not outcome.completed or len(outcome.rows) == MESSAGE_HISTORY_PAGE_SIZE
        now = int(time.time())
        staged: list[MembershipSignalCounts] = []
        unique_message_ids, existing_ids, committed_new_count, committed_revision = await self._writer.run(
            lambda conn: self._commit_delta_transaction(
                conn,
                dialog_id,
                outcome,
                continuation_required,
                now,
                generation,
                expected_cursor,
                expected_completion_generation,
                profile_owner_account_id,
                staged,
                recovery,
            )
        )
        if membership_observer is not None:
            for counts in staged:
                try:
                    membership_observer(counts)
                except Exception:  # noqa: BLE001 - observability must not affect committed work
                    logger.debug("membership_observation_failed")
        self._record_uncommitted_delta_counts(unique_message_ids, existing_ids)
        if committed_new_count is None:
            self._last_delta_slice_stale = True
            return 0
        self._last_delta_slice_observation_order = outcome.observation_order
        self._last_delta_slice_completed = not continuation_required
        self._last_delta_slice_succeeded = True
        self._last_delta_slice_committed_revision = committed_revision
        if self._delta_gap_fill_observation_enabled and outcome.rows:
            self._last_delta_page_metrics.update(
                new_key_count=committed_new_count,
                uncommitted_unique_count=len(unique_message_ids) - len(existing_ids) - committed_new_count,
            )
        return len(outcome.rows)

    def _commit_delta_transaction(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        dialog_id: int,
        outcome: _DeltaFetchOutcome,
        continuation_required: bool,
        now: int,
        generation: int,
        expected_cursor: int,
        expected_completion_generation: int | None,
        profile_owner_account_id: int | None = None,
        membership_staged: list[MembershipSignalCounts] | None = None,
        recovery: _DurableAccessRecovery | None = None,
    ) -> tuple[list[int], set[int], int | None, str | None]:
        with write_transaction(conn):
            if not _delta_selection_is_current(
                conn, dialog_id, expected_cursor, generation, expected_completion_generation
            ):
                return [], set(), None, None
            if not full_history_enabled(conn, dialog_id):
                return [], set(), None, None
            if recovery is not None and not self._record_current_recovery(
                conn, dialog_id, recovery, outcome.observation_order, profile_owner_account_id
            ):
                return [], set(), None, None
            unique_message_ids, existing_ids = self._existing_delta_message_ids(conn, dialog_id, outcome.rows)
            committed_new_count = self._insert_delta_messages(
                conn,
                dialog_id,
                outcome,
                unique_message_ids,
                existing_ids,
                now,
                profile_owner_account_id,
                membership_staged,
            )
            next_cursor = max((row.message.message_id for row in outcome.rows), default=0)
            conn.execute(
                "UPDATE synced_dialogs SET delta_message_id = MAX(COALESCE(delta_message_id, 0), ?) "
                "WHERE dialog_id = ?",
                (next_cursor, dialog_id),
            )
            if next_cursor > expected_cursor:
                note_activity_fact_change(dialog_id)
            self._persist_delta_continuation(conn, dialog_id, continuation_required, now, generation)
            current = cast(
                tuple[int, int | None] | None,
                conn.execute(
                    "SELECT COALESCE(delta_message_id,0),delta_refresh_generation FROM synced_dialogs WHERE dialog_id=?",
                    (dialog_id,),
                ).fetchone(),
            )
            revision = (
                (f"{int(current[0] or 0)}:{int(current[1] or 0)}:{_delta_completion_generation(conn, dialog_id)}")
                if current is not None
                else None
            )
        return unique_message_ids, existing_ids, committed_new_count, revision

    @staticmethod
    def _record_current_recovery(
        conn: sqlite3.Connection,
        dialog_id: int,
        recovery: _DurableAccessRecovery,
        observation_order: int | None,
        profile_owner_account_id: int | None,
    ) -> bool:
        return (
            _recovery_is_current(conn, recovery)
            and observation_order is not None
            and bound_profile_account(conn) == profile_owner_account_id
            and record_access_recovery_observation(conn, dialog_id, observation_order)
        )

    def _persist_delta_continuation(
        self, conn: sqlite3.Connection, dialog_id: int, continuation_required: bool, now: int, generation: int
    ) -> None:
        if not continuation_required:
            self._stamp_delta_checkpoint(conn, dialog_id, now, generation)
            return
        requested = cast(
            tuple[int | None] | None,
            conn.execute(
                "SELECT delta_refresh_requested_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
            ).fetchone(),
        )
        if requested is None:
            return
        requested_at = requested[0]
        if requested_at is None:
            request_delta_refresh(conn, dialog_id, now)

    def _existing_delta_message_ids(
        self, conn: sqlite3.Connection, dialog_id: int, rows: Sequence[ExtractedMessage]
    ) -> tuple[list[int], set[int]]:
        if not self._delta_gap_fill_observation_enabled:
            return [], set()
        unique_message_ids = sorted({row.message.message_id for row in rows})
        if not unique_message_ids:
            return unique_message_ids, set()
        placeholders = ",".join("?" for _ in unique_message_ids)
        rows_found = cast(
            Sequence[tuple[int]],
            conn.execute(
                f"SELECT message_id FROM messages WHERE dialog_id=? AND message_id IN ({placeholders})",
                (dialog_id, *unique_message_ids),
            ).fetchall(),
        )
        existing_ids = {message_id for (message_id,) in rows_found}
        return unique_message_ids, existing_ids

    def _record_uncommitted_delta_counts(self, unique_message_ids: Sequence[int], existing_ids: set[int]) -> None:
        if not self._delta_gap_fill_observation_enabled:
            return
        self._last_delta_page_metrics.update(
            preexisting_key_count=len(existing_ids),
            new_key_count=0,
            uncommitted_unique_count=len(unique_message_ids) - len(existing_ids),
        )

    def _insert_delta_messages(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        dialog_id: int,
        outcome: _DeltaFetchOutcome,
        unique_message_ids: Sequence[int],
        existing_ids: set[int],
        now: int,
        profile_owner_account_id: int | None = None,
        membership_staged: list[MembershipSignalCounts] | None = None,
    ) -> int:
        require_write_transaction(conn)
        if not outcome.rows:
            return 0
        result = insert_messages_with_fts(
            conn,
            outcome.rows,
            priority=HydrationPriority.BACKFILL,
            reaction_source=ReactionAggregateSource.DELTA,
            reaction_observed_at=outcome.reaction_observed_at or now,
            profile_owner_account_id=profile_owner_account_id,
        )
        if membership_staged is not None:
            membership_staged.append(result.membership_counts)
        if not self._delta_gap_fill_observation_enabled:
            return 0
        # INSERT OR REPLACE publishes every unique fetched key; only absent keys count.
        return len(unique_message_ids) - len(existing_ids)


def _delta_gap_fill_slice_metrics(
    worker: DeltaSyncWorker,
    budget: RpcAttemptBudget,
    slice_outcome: _DeltaGapFillSliceOutcome,
) -> dict[str, int]:
    page = worker._last_delta_page_metrics
    attempts = max(0, budget.attempts - slice_outcome.attempts_before)
    recovery = slice_outcome.recovery_completed is not None
    terminal = (
        worker._last_delta_slice_completed
        if slice_outcome.recovery_completed is None
        else slice_outcome.recovery_completed
    ) and not worker._last_delta_slice_skipped
    return {
        "slice_count": 1,
        "completed": int(slice_outcome.outcome == "completed"),
        "deferred": int(slice_outcome.outcome == "deferred"),
        "failed": int(slice_outcome.outcome == "failed"),
        "scheduled": int(not recovery),
        "recovery": int(recovery),
        "actual_attempts": attempts,
        "attempted_slices": int(attempts > 0),
        "page_count": page.get("page_count", 0),
        "empty_page_count": page.get("empty_page_count", 0),
        "fetched_count": page.get("fetched_count", 0),
        "new_key_count": page.get("new_key_count", 0),
        "preexisting_key_count": page.get("preexisting_key_count", 0),
        "uncommitted_unique_count": page.get("uncommitted_unique_count", 0),
        "duplicate_count": page.get("duplicate_count", 0),
        "continuation_count": int(worker._last_delta_slice_succeeded and not terminal),
        "terminal_count": int(terminal),
        "recovery_completion_count": int(slice_outcome.recovery_completed is True),
    }


class DeltaGapFillDemandAdapter:
    """One-page durable adapter for forward history gap fill."""

    demand_kind = DemandKind.DELTA_GAP_FILL

    def __init__(
        self,
        worker: DeltaSyncWorker,
        *,
        account_id: int,
        observer: DeltaGapFillObservationHook | None = None,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        access_loss_observer: Callable[[MembershipSignalCounts], None] | None = None,
    ) -> None:
        self._access_loss_observer = access_loss_observer
        self._membership_observer = membership_observer
        self._worker = worker
        self._account_id = account_id
        self._observer = observer
        if observer is not None:
            self._worker._delta_gap_fill_observation_enabled = True

    def _observe_forward_slice(
        self, budget: RpcAttemptBudget, attempts_before: int, *, outcome: str, reason: str, recovery: bool = False
    ) -> None:
        if self._observer is None:
            return
        metrics = _delta_gap_fill_slice_metrics(
            self._worker,
            budget,
            _DeltaGapFillSliceOutcome(outcome, attempts_before, True if recovery else None),
        )
        try:
            self._observer.observe_delta_gap_fill(metrics, reason=reason)
        except Exception:  # noqa: BLE001 - telemetry cannot change sync behavior
            logger.debug("delta_gap_fill_observation_failed")

    async def _run_forward_slice(
        self, budget: RpcAttemptBudget, dialog_id: int, expected_completion_generation: int
    ) -> None:
        attempts_before = budget.attempts
        outcome, reason = "completed", "completed"
        try:
            await self._worker.fetch_delta_slice_for_dialog(
                dialog_id,
                expected_completion_generation=expected_completion_generation,
                expected_revision=budget.selected.revision if budget.selected is not None else None,
                profile_owner_account_id=self._account_id,
                membership_observer=self._membership_observer,
                access_loss_observer=self._access_loss_observer,
            )
            if self._worker._last_delta_slice_error is not None:
                raise self._worker._last_delta_slice_error
            if self._worker._last_delta_slice_access_lost:
                outcome, reason = "failed", "access_lost"
            elif self._worker._last_delta_slice_completed:
                if self._worker._last_delta_page_metrics.get("empty_page_count", 0):
                    reason = "empty_page"
                else:
                    reason = "terminal" if self._worker._last_delta_page_metrics.get("page_count", 0) else "completed"
            elif self._worker._last_delta_slice_succeeded:
                reason = "continuation"
        except BaseException as exc:
            outcome, reason = _delta_gap_fill_error_result(exc)
            raise
        finally:
            self._observe_forward_slice(budget, attempts_before, outcome=outcome, reason=reason)

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        """Report the oldest local delta release boundary without writes."""
        return self.snapshot_status(self._worker._conn, now, excluded)

    def snapshot_status(
        self, conn: sqlite3.Connection, now: float, excluded: frozenset[WorkRevision]
    ) -> DemandStatus | None:
        rows = cast(
            list[
                tuple[int, int | None, int | None, int | None, int | None, int | None, int | None, str | int, str | int]
            ],
            conn.execute(_SELECT_SYNCED_DIALOGS_FOR_DELTA_SQL).fetchall(),
        )
        peer_cursor = int(rows[0][8]) if rows else 0
        candidates = [self._candidate(row, excluded) for row in rows]
        usable = [candidate for candidate in candidates if candidate is not None]
        if not usable:
            return None
        ready = [item for item in usable if item[0] <= now]
        release, _, selected = min(ready or usable, key=lambda item: (item[1] <= peer_cursor, item[1]))
        return DemandStatus(release_at=release, selected=selected)

    def _candidate(
        self,
        row: tuple[int, int | None, int | None, int | None, int | None, int | None, int | None, str | int, str | int],
        excluded: frozenset[WorkRevision],
    ) -> tuple[float, int, WorkRevision] | None:
        dialog_id, last_synced, last_checked, requested, cursor, retry, generation, completion, _ = row
        dialog_id = int(dialog_id)
        selected = WorkRevision(
            WorkKey(self.demand_kind, self._account_id, f"dialog:{dialog_id}"),
            f"{int(cursor or 0)}:{int(generation or 0)}:{int(completion or 0)}",
        )
        if selected in excluded:
            return None
        release = max(0.0 if cursor is None else _delta_release_at(last_synced, last_checked, requested), retry or 0)
        return release, dialog_id, selected

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        """Fetch one due dialog page and leave continuation in domain state."""
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected = budget.selected
        if selected is None:
            raise RuntimeError("delta gap slice requires an owner-selected revision")
        now = time.time()
        validation = await self._worker._writer.run(lambda conn: self._validate_selected(conn, selected, now))
        if validation is not None:
            return validation
        dialog_id = int(selected.key.target.split(":", 1)[1])
        await self._dispatch_slice(selected, budget, dialog_id)
        return self._slice_outcome(selected)

    def _validate_selected(self, conn: sqlite3.Connection, selected: WorkRevision, now: float) -> SliceOutcome | None:
        if selected.key.account_id != self._account_id or selected.key.demand_kind is not self.demand_kind:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        dialog_id = _target_dialog_id(selected.key.target, "dialog")
        if dialog_id is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        row = cast(
            tuple[int, int | None, int | None, int | None, int | None, int | None, int | None, str | int, str | int]
            | None,
            conn.execute(_SELECT_SYNCED_DIALOGS_FOR_DELTA_SQL + " AND sd.dialog_id = ?", (dialog_id,)).fetchone(),
        )
        candidate = self._candidate(row, frozenset()) if row else None
        if candidate is None or candidate[2] != selected:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if candidate[0] > now:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        return None

    async def _dispatch_slice(self, selected: WorkRevision, budget: RpcAttemptBudget, dialog_id: int) -> None:
        with _delta_root_scope(DemandKind.DELTA_GAP_FILL):
            with rpc_attempt_budget(budget):
                await self._worker._writer.run(lambda conn: self._persist_peer_cursor(conn, dialog_id))
                try:
                    await self._run_forward_slice(budget, dialog_id, int(selected.revision.rsplit(":", 1)[1]))
                except MessageHistoryUnavailableError, TimeoutError:
                    return
                await self._worker._writer.run(lambda conn: self._persist_retry(conn, dialog_id, None))

    @staticmethod
    def _persist_peer_cursor(conn: sqlite3.Connection, dialog_id: int) -> None:
        with write_transaction(conn):
            conn.execute(
                "INSERT OR REPLACE INTO daemon_state(key,value) VALUES('delta_peer_cursor',?)", (str(dialog_id),)
            )

    def _slice_outcome(self, selected: WorkRevision) -> SliceOutcome:
        error = self._worker._last_delta_slice_error
        if isinstance(
            error,
            (TelegramRpcThrottled, TelegramRpcAdmissionDeferred, RpcAdmissionSaturatedError, RpcAdmissionExpiredError),
        ):
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        if isinstance(error, TimeoutError):
            raise error
        if isinstance(error, MessageHistoryUnavailableError):
            return SliceOutcome(selected, SliceOutcomeKind.RETRYABLE_FAILURE)
        if error is not None or self._worker._last_delta_slice_access_lost:
            return SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)
        if self._worker._last_delta_slice_stale:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        revision = self._worker._last_delta_slice_committed_revision
        if self._worker._last_delta_slice_succeeded and revision is not None and revision != selected.revision:
            return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, revision)
        return SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)

    def _persist_retry(self, conn: sqlite3.Connection, dialog_id: int, retry_at: int | None) -> None:
        with write_transaction(conn):
            conn.execute("UPDATE synced_dialogs SET delta_retry_at=? WHERE dialog_id=?", (retry_at, dialog_id))


class DmDeletionReconciliationDemandAdapter:
    """Durable owner for bounded weekly DM deletion verification pages."""

    demand_kind = DemandKind.DM_DELETION_RECONCILIATION

    def __init__(
        self, conn: sqlite3.Connection, scanner: DmGapScanPage, *, writer: SQLiteWriter, account_id: int
    ) -> None:
        self._conn = conn
        self._writer = writer
        self._scanner = scanner
        self._account_id = account_id

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        """Project local scan state to coordinator readiness without writes."""
        return self.snapshot_status(self._conn, now, excluded)

    def snapshot_status(
        self, conn: sqlite3.Connection, now: float, excluded: frozenset[WorkRevision]
    ) -> DemandStatus | None:
        try:
            state = _load_dm_gap_scan_state(conn)
        except InvalidDmDeletionCheckpointError:
            logger.warning("dm_deletion_reconciliation_checkpoint_invalid")
            return None
        if dm_deletion_reconciliation_is_blocked(state):
            return None
        release_at = (
            float(state.next_run_at)
            if state is not None and state.status != "running" and state.next_run_at > now
            else 0.0
        )
        revision = _dm_gap_scan_revision(state)
        selected = WorkRevision(WorkKey(self.demand_kind, self._account_id, "dm-gap-scan"), revision)
        return None if selected in excluded else DemandStatus(release_at=release_at, selected=selected)

    def _start_scan(self, conn: sqlite3.Connection, now: int) -> _DmGapScanState | None:
        with write_transaction(conn):
            state = _load_dm_gap_scan_state(conn)
            if state is None or (state.status == "idle" and state.next_run_at <= now):
                generation = 1 if state is None else state.generation + 1
                state = _DmGapScanState(
                    "running",
                    generation,
                    now,
                    None,
                    0,
                    0,
                    _DM_GAP_SCAN_POLICY_VERSION,
                    None,
                    now,
                )
                _store_dm_gap_scan_state(conn, state)
            if state.status == "idle":
                return None
            if state.status != "running" or state.policy_version != _DM_GAP_SCAN_POLICY_VERSION:
                return None
            return state

    @staticmethod
    def _next_dialog(state: _DmGapScanState, dialog_ids: Sequence[int]) -> int | None:
        if state.message_cursor > 0 and state.dialog_id_cursor in dialog_ids:
            return state.dialog_id_cursor
        return next(
            (
                candidate
                for candidate in dialog_ids
                if state.dialog_id_cursor is None or candidate > state.dialog_id_cursor
            ),
            None,
        )

    def _write_transition(
        self, conn: sqlite3.Connection, old_state: _DmGapScanState, new_state: _DmGapScanState
    ) -> None:
        with write_transaction(conn):
            current = _load_dm_gap_scan_state(conn)
            if current != old_state:
                raise DmGapScanStaleError("DM deletion reconciliation state changed during a slice")
            _store_dm_gap_scan_state(conn, new_state)

    def _suspend_after_throttle(self, conn: sqlite3.Connection, state: _DmGapScanState, now: int) -> None:
        suspended = _DmGapScanState(
            "suspended",
            state.generation,
            state.scan_started_at,
            state.dialog_id_cursor,
            state.message_cursor,
            state.next_run_at,
            _DM_GAP_SCAN_POLICY_VERSION,
            "account_throttle",
            now,
        )
        self._write_transition(conn, state, suspended)

    @staticmethod
    def _has_zero_dispatches(budget: RpcAttemptBudget, token: DemandToken | None) -> bool:
        if budget.attempts != 0 or token is None:
            return False
        return token.attempt_evidence.actual_attempts == 0

    def _restore_after_proven_defer(self, conn: sqlite3.Connection, state: _DmGapScanState, now: int) -> None:
        running = _DmGapScanState(
            "running",
            state.generation,
            state.scan_started_at,
            state.dialog_id_cursor,
            state.message_cursor,
            state.next_run_at,
            _DM_GAP_SCAN_POLICY_VERSION,
            None,
            now,
        )
        self._write_transition(conn, state, running)

    def _complete_scan(self, conn: sqlite3.Connection, state: _DmGapScanState, now: int) -> None:
        completed = _DmGapScanState(
            "idle",
            state.generation,
            state.scan_started_at,
            None,
            0,
            now + _DM_GAP_SCAN_PERIOD_S,
            _DM_GAP_SCAN_POLICY_VERSION,
            None,
            now,
        )
        self._write_transition(conn, state, completed)

    def _advance_empty_dialog(self, conn: sqlite3.Connection, state: _DmGapScanState, dialog_id: int, now: int) -> None:
        advanced = _DmGapScanState(
            "running",
            state.generation,
            state.scan_started_at,
            dialog_id,
            0,
            0,
            _DM_GAP_SCAN_POLICY_VERSION,
            None,
            now,
        )
        self._write_transition(conn, state, advanced)

    def _claim_page(self, conn: sqlite3.Connection, state: _DmGapScanState, now: int) -> _DmGapScanState:
        verifying = _DmGapScanState(
            "verifying",
            state.generation,
            state.scan_started_at,
            state.dialog_id_cursor,
            state.message_cursor,
            state.next_run_at,
            _DM_GAP_SCAN_POLICY_VERSION,
            None,
            now,
        )
        self._write_transition(conn, state, verifying)
        return verifying

    def _commit_page(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        state: _DmGapScanState,
        dialog_id: int,
        next_cursor: int,
        now: int,
        receipt: DmScanReceipt,
    ) -> str:
        advanced = _DmGapScanState(
            "running",
            state.generation,
            state.scan_started_at,
            dialog_id,
            next_cursor,
            0,
            _DM_GAP_SCAN_POLICY_VERSION,
            None,
            now,
        )
        with write_transaction(conn):
            if receipt.scope.scope.account_id != self._account_id or bound_profile_account(conn) != self._account_id:
                raise ReceivedMessageScopeChangedError
            if not receipt.claim_scope(receipt.scope):
                raise ReceivedMessageScopeChangedError
            if _load_dm_gap_scan_state(conn) != state:
                raise DmGapScanStaleError("DM deletion reconciliation state changed during a slice")
            _store_dm_gap_scan_state(conn, advanced)
            if not receipt.claim_scope(receipt.scope):
                raise ReceivedMessageScopeChangedError
        return _dm_gap_scan_revision(advanced)

    def _select_page(self, conn: sqlite3.Connection, now: int) -> tuple[_DmGapScanState, int, tuple[int, ...]] | None:
        state = self._start_scan(conn, now)
        if state is None:
            return None
        dialog_ids = _dm_gap_scan_dialog_ids(conn)
        dialog_id = self._next_dialog(state, dialog_ids)
        if dialog_id is None:
            self._complete_scan(conn, state, now)
            return None
        message_cursor = state.message_cursor if dialog_id == state.dialog_id_cursor else 0
        page = _dm_gap_scan_page_ids(conn, dialog_id, state.scan_started_at, message_cursor)
        if not page:
            self._advance_empty_dialog(conn, state, dialog_id, now)
            return None
        return state, dialog_id, page

    def _select_current_page(
        self, conn: sqlite3.Connection, selected: WorkRevision, now: int
    ) -> SliceOutcome | tuple[_DmGapScanState, int, tuple[int, ...]] | None:
        if selected.key != WorkKey(self.demand_kind, self._account_id, "dm-gap-scan"):
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        status = self.snapshot_status(conn, now, frozenset())
        if status is None or status.selected != selected:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if status.release_at > now:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        return self._select_page(conn, now)

    async def _handle_zero_dispatch_deferral(
        self, state: _DmGapScanState, budget: RpcAttemptBudget, token: DemandToken | None
    ) -> None:
        if not self._has_zero_dispatches(budget, token):
            return
        try:
            await self._writer.run(lambda conn: self._restore_after_proven_defer(conn, state, int(time.time())))
        except Exception:
            logger.exception("dm_deletion_reconciliation_zero_dispatch_restore_failed")

    async def _handle_throttle(self, state: _DmGapScanState) -> None:
        try:
            await self._writer.run(lambda conn: self._suspend_after_throttle(conn, state, int(time.time())))
        except Exception:
            logger.exception("dm_deletion_reconciliation_throttle_suspend_failed")

    async def _verify_claimed_page(
        self,
        state: _DmGapScanState,
        dialog_id: int,
        page: tuple[int, ...],
        budget: RpcAttemptBudget,
    ) -> str:
        token: DemandToken | None = None
        try:
            with durable_demand_context(self.demand_kind) as token:
                if (
                    token is None
                    or token.kind is not self.demand_kind
                    or token.source is not TelegramRpcSource.DELTA_SYNC
                ):
                    raise DmGapScanStateError("DM deletion reconciliation demand identity is invalid")
                with acquisition_context(AcquisitionKind.MESSAGE_LOOKUP):
                    with rpc_attempt_budget(budget):
                        receipt = await self._scanner.run_dm_gap_scan_page(dialog_id, page)
            return await self._writer.run(
                lambda conn: self._commit_page(conn, state, dialog_id, page[-1], int(time.time()), receipt)
            )
        except ReceivedMessageScopeChangedError:
            await self._writer.run(lambda conn: self._restore_after_proven_defer(conn, state, int(time.time())))
            raise
        except TelegramRpcAdmissionDeferred:
            await self._handle_zero_dispatch_deferral(state, budget, token)
            raise
        except (
            RpcAdmissionClosedError,
            RpcAdmissionExpiredError,
            RpcAdmissionSaturatedError,
            RpcAttemptBudgetExhaustedError,
        ):
            await self._handle_zero_dispatch_deferral(state, budget, token)
            raise
        except TelegramRpcThrottled:
            await self._handle_throttle(state)
            raise

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        """Claim and verify at most one page, failing closed on ambiguity."""
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected_revision = budget.selected
        if selected_revision is None:
            raise RuntimeError("DM deletion slice requires an owner-selected revision")
        try:
            selected = await self._writer.run(
                lambda conn: self._select_current_page(conn, selected_revision, int(time.time()))
            )
            if isinstance(selected, SliceOutcome):
                return selected
            if selected is None:
                return SliceOutcome(selected_revision, SliceOutcomeKind.NO_PROGRESS)
            state, dialog_id, page = selected
            claimed = await self._writer.run(lambda conn: self._claim_page(conn, state, int(time.time())))
            successor = await self._verify_claimed_page(claimed, dialog_id, page, budget)
        except (ReceivedMessageScopeChangedError, DmGapScanStaleError) as exc:
            kind = (
                SliceOutcomeKind.RETRYABLE_FAILURE
                if isinstance(exc, ReceivedMessageScopeChangedError)
                else SliceOutcomeKind.STALE
            )
            return SliceOutcome(selected_revision, kind)
        except InvalidDmDeletionCheckpointError:
            logger.warning("dm_deletion_reconciliation_checkpoint_invalid_during_slice")
            return SliceOutcome(selected_revision, SliceOutcomeKind.NO_PROGRESS)
        if successor != selected_revision.revision:
            return SliceOutcome(selected_revision, SliceOutcomeKind.PROGRESSED, successor)
        return SliceOutcome(selected_revision, SliceOutcomeKind.NO_PROGRESS)


def _restore_revalidated_access(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    total_messages: int | None,
    observation_order: int,
) -> int:
    """Persist one verified restoration and return its counter contribution."""
    require_write_transaction(conn)
    changed = restore_access_after_revalidation(
        conn, dialog_id, int(time.time()), total_messages=total_messages, expected_observation_order=observation_order
    )
    return int(changed)


@dataclass(frozen=True, slots=True)
class _DurableAccessRecovery:
    dialog_id: int
    total_messages: int | None
    retry_at: int | None
    probe_succeeded_at: int
    observation_order: int


def _recovery_is_current(conn: sqlite3.Connection, recovery: _DurableAccessRecovery) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM delta_access_recovery_state r JOIN dialog_fact_observations f ON f.dialog_id=r.dialog_id "
            "WHERE r.dialog_id=? AND r.probe_succeeded_at=? AND r.total_messages IS ? "
            "AND f.field='access_recovery_witness' AND f.observation_order=? "
            "AND EXISTS(SELECT 1 FROM dialog_fact_observations a WHERE a.dialog_id=r.dialog_id "
            "AND a.field='access_state' AND a.observation_order=f.observation_order)",
            (recovery.dialog_id, recovery.probe_succeeded_at, recovery.total_messages, recovery.observation_order),
        ).fetchone()
        is not None
    )


def _set_access_recovery_retry(
    conn: sqlite3.Connection, recovery: _DurableAccessRecovery, retry_at: int | None, account_id: int
) -> str | None:
    with write_transaction(conn):
        if bound_profile_account(conn) != account_id or not _recovery_is_current(conn, recovery):
            return None
        conn.execute(
            "UPDATE delta_access_recovery_state SET retry_at=?, updated_at=? WHERE dialog_id=?",
            (retry_at, int(time.time()), recovery.dialog_id),
        )
        if retry_at is not None:
            return None
        row = cast(
            tuple[int, int] | None,
            conn.execute(
                "SELECT COALESCE(delta_message_id,0),COALESCE(delta_refresh_generation,0) "
                "FROM synced_dialogs WHERE dialog_id=?",
                (recovery.dialog_id,),
            ).fetchone(),
        )
        if row is None:
            return None
        return repr((recovery.total_messages, recovery.probe_succeeded_at, f"{int(row[0])}:{int(row[1])}"))


def _finish_durable_access_recovery(
    conn: sqlite3.Connection,
    recovery: _DurableAccessRecovery,
    account_id: int,
) -> bool:
    now = int(time.time())
    with write_transaction(conn):
        if bound_profile_account(conn) != account_id or not _recovery_is_current(conn, recovery):
            return False
        changed = restore_access_after_revalidation(
            conn,
            recovery.dialog_id,
            now,
            total_messages=recovery.total_messages,
            expected_observation_order=recovery.observation_order,
        )
        if changed:
            conn.execute("DELETE FROM delta_access_recovery_state WHERE dialog_id=?", (recovery.dialog_id,))
            note_activity_fact_change(recovery.dialog_id)
        return changed


class DeltaAccessProbeDemandAdapter:
    """Resume one access probe or one post-probe gap-fill page per slice."""

    demand_kind = DemandKind.DELTA_ACCESS_PROBE

    def __init__(  # noqa: PLR0913
        self,
        worker: DeltaSyncWorker,
        policy: AccessProbePolicy,
        probe: AccessProbe,
        *,
        account_id: int,
        observer: DeltaGapFillObservationHook | None = None,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        access_loss_observer: Callable[[MembershipSignalCounts], None] | None = None,
    ) -> None:
        self._access_loss_observer = access_loss_observer
        self._membership_observer = membership_observer
        self._worker = worker
        self._policy = policy
        self._probe = probe
        self._observer = observer
        if type(account_id) is not int or account_id <= 0:
            raise ValueError("account_id must be a positive integer")
        self._account_id = account_id
        if observer is not None:
            self._worker._delta_gap_fill_observation_enabled = True

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        """Report the earliest access revalidation boundary without writes."""
        return self.snapshot_status(self._worker._conn, now, excluded)

    def snapshot_status(
        self, conn: sqlite3.Connection, now: float, excluded: frozenset[WorkRevision]
    ) -> DemandStatus | None:
        if not self._policy.enabled:
            return None
        rows = cast(
            list[tuple[int, int, int | None, int | None, int | None, int, int, int, int]],
            conn.execute(
                "SELECT recovery.dialog_id,1,recovery.total_messages,recovery.probe_succeeded_at,recovery.retry_at,"
                "COALESCE(synced.delta_message_id,0),COALESCE(synced.delta_refresh_generation,0),0,0 "
                "FROM delta_access_recovery_state recovery JOIN synced_dialogs synced ON synced.dialog_id=recovery.dialog_id "
                "WHERE synced.status='access_lost' "
                "UNION ALL SELECT synced.dialog_id,0,NULL,NULL,COALESCE(synced.access_next_revalidate_at, "
                "COALESCE(synced.access_lost_at,0)+?),COALESCE(synced.delta_message_id,0),"
                "COALESCE(synced.delta_refresh_generation,0),COALESCE(synced.access_lost_at,0),"
                "COALESCE((SELECT f.observation_order FROM dialog_fact_observations f "
                "WHERE f.dialog_id=synced.dialog_id AND f.field='access_state'),0) "
                "FROM synced_dialogs synced WHERE synced.status='access_lost' "
                "AND NOT EXISTS (SELECT 1 FROM delta_access_recovery_state recovery WHERE recovery.dialog_id=synced.dialog_id)",
                (self._policy.cooldown_seconds,),
            ).fetchall(),
        )
        candidates: list[tuple[float, int, WorkRevision]] = []
        for dialog_id, is_recovery, total, probe_succeeded, release, delta_cursor, generation, lost_at, order in rows:
            target = f"recovery:{int(dialog_id)}" if is_recovery else f"probe:{int(dialog_id)}"
            revision = WorkRevision(
                WorkKey(self.demand_kind, self._account_id, target),
                repr((total, probe_succeeded, f"{int(delta_cursor or 0)}:{int(generation or 0)}"))
                if is_recovery
                else repr((lost_at, order)),
            )
            if revision not in excluded:
                candidates.append((float(release or 0), int(dialog_id), revision))
        if not candidates:
            return None
        release_at, _, selected = min(candidates, key=lambda item: (item[0] > now, item[0], item[1]))
        return DemandStatus(release_at=release_at, selected=selected)

    @staticmethod
    def _probe_revision(conn: sqlite3.Connection, dialog_id: int) -> str:
        row = cast(
            tuple[int, int] | None,
            conn.execute(
                "SELECT COALESCE(s.access_lost_at,0), COALESCE((SELECT f.observation_order "
                "FROM dialog_fact_observations f WHERE f.dialog_id=s.dialog_id AND f.field='access_state'),0) "
                "FROM synced_dialogs s WHERE s.dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        return repr(None if row is None else (int(row[0]), int(row[1])))

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        """Commit probe success before a later slice performs gap fill."""
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected = budget.selected
        if selected is None:
            raise RuntimeError("access probe slice requires an owner-selected revision")
        now = int(time.time())
        validation = await self._worker._writer.run(lambda conn: self._validate_selected(conn, selected, now))
        if validation is not None:
            return validation
        successor: str | None = None
        with durable_demand_context(DemandKind.DELTA_ACCESS_PROBE):
            with rpc_attempt_budget(budget):
                if selected.key.target.startswith("recovery:"):
                    recovery = await self._worker._writer.run(lambda conn: self._selected_recovery(conn, selected, now))
                    if recovery is None:
                        return SliceOutcome(selected, SliceOutcomeKind.STALE)
                    successor = await self._run_observed_recovery_slice(budget, recovery)
                else:
                    dialog_id = int(selected.key.target.split(":", 1)[1])
                    probe_result = await self._probe_dialog_for_recovery(dialog_id, now, selected)
                    if isinstance(probe_result, SliceOutcome):
                        return probe_result
                    successor = probe_result
        if successor is None:
            return SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)
        return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, successor)

    def _selected_recovery(
        self, conn: sqlite3.Connection, selected: WorkRevision, now: int
    ) -> _DurableAccessRecovery | None:
        dialog_id = int(selected.key.target.split(":", 1)[1])
        persisted = self._selected_persisted_work(conn, selected, now)
        recovery = persisted[2] if persisted is not None and persisted[1] == selected.revision else None
        return recovery if recovery is not None and recovery.dialog_id == dialog_id else None

    def _validate_selected(self, conn: sqlite3.Connection, selected: WorkRevision, now: float) -> SliceOutcome | None:
        if selected.key.account_id != self._account_id or selected.key.demand_kind is not self.demand_kind:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        target_kind = selected.key.target.partition(":")[0]
        if target_kind not in {"probe", "recovery"}:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        dialog_id = _target_dialog_id(selected.key.target, target_kind)
        if dialog_id is None:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        persisted = self._selected_persisted_work(conn, selected, int(now))
        if persisted is None or persisted[1] != selected.revision:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if persisted[0] > now:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        return None

    def _selected_persisted_work(
        self, conn: sqlite3.Connection, selected: WorkRevision, now: int
    ) -> tuple[float, str, _DurableAccessRecovery | None] | None:
        """Read one selected peer's local status without reselecting another peer."""
        target_kind, _, raw_dialog_id = selected.key.target.partition(":")
        dialog_id = int(raw_dialog_id)
        if target_kind == "recovery":
            row = cast(
                tuple[int | None, int, int | None, int, int, int | None] | None,
                conn.execute(
                    "SELECT recovery.total_messages,recovery.probe_succeeded_at,recovery.retry_at,"
                    "COALESCE(synced.delta_message_id,0),COALESCE(synced.delta_refresh_generation,0),"
                    "(SELECT observation_order FROM dialog_fact_observations WHERE dialog_id=recovery.dialog_id AND field='access_recovery_witness') "
                    "FROM delta_access_recovery_state recovery "
                    "JOIN synced_dialogs synced ON synced.dialog_id=recovery.dialog_id "
                    "WHERE recovery.dialog_id=? AND synced.status='access_lost'",
                    (dialog_id,),
                ).fetchone(),
            )
            if row is None or row[5] is None:
                return None
            recovery = _DurableAccessRecovery(dialog_id, row[0], row[2], row[1], row[5])
            revision = repr((row[0], row[1], f"{row[3]}:{row[4]}"))
            return float(row[2] or 0), revision, recovery

        probe_row = cast(
            tuple[int, int | None, int, int, int] | None,
            conn.execute(
                "SELECT COALESCE(synced.access_lost_at,0),synced.access_next_revalidate_at,"
                "COALESCE(synced.delta_message_id,0),COALESCE(synced.delta_refresh_generation,0),"
                "EXISTS(SELECT 1 FROM delta_access_recovery_state recovery WHERE recovery.dialog_id=synced.dialog_id) "
                "FROM synced_dialogs synced WHERE synced.dialog_id=? AND synced.status='access_lost'",
                (dialog_id,),
            ).fetchone(),
        )
        if probe_row is None or probe_row[4]:
            return None
        release = float(probe_row[1] if probe_row[1] is not None else probe_row[0] + self._policy.cooldown_seconds)
        return release, self._probe_revision(conn, dialog_id), None

    async def _run_observed_recovery_slice(
        self, budget: RpcAttemptBudget, recovery: _DurableAccessRecovery
    ) -> str | None:
        attempts_before = budget.attempts
        self._worker._reset_delta_slice_state()
        outcome, reason = "completed", "completed"
        successor: str | None = None
        recovery_completed = False
        try:
            recovery_completed, successor = await self._run_gap_fill_slice(recovery)
            if self._worker._last_delta_slice_error is not None:
                outcome, reason = _delta_gap_fill_error_result(self._worker._last_delta_slice_error)
            elif self._worker._last_delta_slice_access_lost:
                outcome, reason = "failed", "access_lost"
            elif recovery_completed:
                reason = "skipped" if self._worker._last_delta_slice_skipped else "terminal"
            elif self._worker._last_delta_slice_succeeded:
                reason = "continuation"
        except BaseException as exc:
            outcome, reason = _delta_gap_fill_error_result(exc)
            raise
        finally:
            if self._observer is not None:
                metrics = _delta_gap_fill_slice_metrics(
                    self._worker,
                    budget,
                    _DeltaGapFillSliceOutcome(outcome, attempts_before, recovery_completed),
                )
                try:
                    self._observer.observe_delta_gap_fill(metrics, reason=reason)
                except Exception:  # noqa: BLE001 - telemetry cannot change sync behavior
                    logger.debug("delta_gap_fill_observation_failed")
        return successor

    async def _request_probe(self, dialog_id: int) -> HistoryAccessProbeResult:
        with acquisition_context(AcquisitionKind.MESSAGE_LOOKUP):
            with rpc_scope(TelegramRpcSource.DELTA_SYNC):
                return await self._probe.probe_total_messages(dialog_id)

    async def _probe_dialog_for_recovery(
        self, dialog_id: int, now: int, selected: WorkRevision
    ) -> str | SliceOutcome | None:
        scope = self._probe.capture_scope()
        if scope is None or scope.scope.account_id != self._account_id:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)

        def prepare(conn: sqlite3.Connection) -> tuple[int, ReactionObservationBoundary] | SliceOutcome:
            with write_transaction(conn):
                current_time = int(time.time())
                if bound_profile_account(conn) != self._account_id:
                    return SliceOutcome(selected, SliceOutcomeKind.STALE)
                persisted = self._selected_persisted_work(conn, selected, current_time)
                if persisted is None or persisted[1] != selected.revision:
                    return SliceOutcome(selected, SliceOutcomeKind.STALE)
                if persisted[0] > current_time:
                    return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
                return allocate_observation_order(conn), allocate_observation_boundary(
                    conn, ReactionAggregateSource.HISTORY
                )

        prepared = await self._worker._writer.run(prepare)
        if isinstance(prepared, SliceOutcome):
            return prepared
        order, reactions = prepared
        try:
            result = await self._request_probe(dialog_id)
        except (
            TelegramRpcAdmissionDeferred,
            TelegramRpcThrottled,
            MessageHistoryAccessLostError,
            MessageHistoryUnavailableError,
            TimeoutError,
        ) as exc:
            observed_at = int(time.time())
            error = exc
            try:
                await self._worker._writer.run(
                    lambda conn: self._handle_probe_error(
                        conn, dialog_id, _ProbeError(observed_at, order, error, scope)
                    )
                )
            except ReceivedMessageScopeChangedError:
                return SliceOutcome(selected, SliceOutcomeKind.STALE)
            return None

        try:
            return await self._worker._writer.run(
                lambda conn: self._persist_probe_success(
                    conn, dialog_id, now, HistoryAccessObservation(result, scope, order, reactions)
                )
            )
        except ReceivedMessageScopeChangedError:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)

    def _probe_error_retry(self, dialog_id: int, exc: BaseException) -> int:
        if isinstance(exc, TelegramRpcAdmissionDeferred):
            logger.info(
                "access_probe admission_deferred dialog_id=%d error_type=%s — preserving revalidation budget",
                dialog_id,
                type(exc).__name__,
            )
            return max(1, int(exc.retry_after_seconds or 1))
        if isinstance(exc, MessageHistoryAccessLostError):
            logger.debug("access_still_lost dialog_id=%d", dialog_id)
            return self._policy.cooldown_seconds
        if isinstance(exc, TelegramRpcThrottled):
            _raise_if_latched(exc)
            return max(self._policy.cooldown_seconds, exc.retry_after_seconds or self._policy.cooldown_seconds)
        logger.warning("probe_rpc_error dialog_id=%d error=%s", dialog_id, exc)
        return self._policy.cooldown_seconds

    def _handle_probe_error(self, conn: sqlite3.Connection, dialog_id: int, failure: _ProbeError) -> None:
        retry = self._probe_error_retry(dialog_id, failure.error)
        with write_transaction(conn):
            if bound_profile_account(conn) != self._account_id or not self._probe.claim_scope(failure.scope):
                raise ReceivedMessageScopeChangedError
            current = cast(
                tuple[int] | None,
                conn.execute(
                    "SELECT 1 FROM synced_dialogs s WHERE s.dialog_id=? AND s.status='access_lost' "
                    "AND NOT EXISTS (SELECT 1 FROM dialog_fact_observations f WHERE f.dialog_id=s.dialog_id "
                    "AND f.field='access_state' AND f.observation_order>=?)",
                    (dialog_id, failure.order),
                ).fetchone(),
            )
            if current is not None:
                if isinstance(failure.error, MessageHistoryAccessLostError):
                    set_access_lost(
                        conn,
                        dialog_id,
                        failure.observed_at,
                        reason=failure.error.reason_code,
                        access_scope="history",
                        profile_owner_account_id=self._account_id,
                        observation_order=failure.order,
                    )
                stamp_access_revalidation(conn, dialog_id, failure.observed_at, retry)
            if not self._probe.claim_scope(failure.scope) or bound_profile_account(conn) != self._account_id:
                raise ReceivedMessageScopeChangedError

    def _persist_probe_success(
        self,
        conn: sqlite3.Connection,
        dialog_id: int,
        now: int,
        observation: HistoryAccessObservation,
    ) -> str | None:
        with write_transaction(conn):
            if bound_profile_account(conn) != self._account_id:
                return None
            access_lost = (
                conn.execute(
                    "SELECT 1 FROM synced_dialogs WHERE dialog_id=? AND status='access_lost'", (dialog_id,)
                ).fetchone()
                is not None
            )
            witnessed = access_lost and record_access_recovery_observation(conn, dialog_id, observation.order)
            persist_received_messages(
                conn,
                observation.result.received,
                scope=observation.scope,
                claim_scope=self._probe.claim_scope,
                observation_order=observation.order,
                expected_dialog_id=dialog_id,
                reaction_boundary=observation.reactions,
                revalidated_access=witnessed,
            )
            if not witnessed:
                return None
            total_messages = observation.result.total_messages
            if not full_history_enabled(conn, dialog_id):
                _restore_revalidated_access(
                    conn,
                    dialog_id,
                    total_messages=total_messages,
                    observation_order=observation.order,
                )
                return None
            conn.execute(
                """
                INSERT INTO delta_access_recovery_state(
                    dialog_id, stage, total_messages, probe_succeeded_at, retry_at, updated_at
                ) VALUES (?, 'gap_fill', ?, ?, NULL, ?)
                ON CONFLICT(dialog_id) DO UPDATE SET
                    stage='gap_fill', total_messages=excluded.total_messages,
                    probe_succeeded_at=excluded.probe_succeeded_at,
                    retry_at=NULL, updated_at=excluded.updated_at
                """,
                (dialog_id, total_messages, now, now),
            )
            complete_access_revalidation(conn, dialog_id, now)
            cursor = cast(
                tuple[int, int] | None,
                conn.execute(
                    "SELECT COALESCE(delta_message_id,0),COALESCE(delta_refresh_generation,0) "
                    "FROM synced_dialogs WHERE dialog_id=?",
                    (dialog_id,),
                ).fetchone(),
            )
            return None if cursor is None else repr((total_messages, now, f"{int(cursor[0])}:{int(cursor[1])}"))

    async def _run_gap_fill_slice(self, recovery: _DurableAccessRecovery) -> tuple[bool, str | None]:
        if not await self._worker._writer.run(lambda conn: full_history_enabled(conn, recovery.dialog_id)):
            self._worker._reset_delta_slice_state()
            finished = await self._worker._writer.run(
                lambda conn: _finish_durable_access_recovery(conn, recovery, self._account_id)
            )
            self._worker._last_delta_slice_skipped = finished
            return finished, None
        await self._worker.fetch_delta_slice_for_dialog(
            recovery.dialog_id,
            profile_owner_account_id=self._account_id,
            membership_observer=self._membership_observer,
            access_loss_observer=self._access_loss_observer,
            recovery=recovery,
        )
        if self._worker._last_delta_slice_succeeded:
            order = self._worker._last_delta_slice_observation_order
            assert order is not None
            recovery = replace(recovery, observation_order=order)
        if self._worker._last_delta_slice_completed:
            finished = await self._worker._writer.run(
                lambda conn: _finish_durable_access_recovery(conn, recovery, self._account_id)
            )
            return finished, None
        if self._worker._last_delta_slice_succeeded:
            successor = await self._worker._writer.run(
                lambda conn: _set_access_recovery_retry(conn, recovery, None, self._account_id)
            )
            return False, successor
        await self._worker._writer.run(
            lambda conn: _set_access_recovery_retry(
                conn, recovery, int(time.time()) + self._policy.cooldown_seconds, self._account_id
            )
        )
        return False, None


_EXPORTED_SYMBOLS = (
    AccessProbePolicy,
    AccessProbe,
    DeltaAccessProbeDemandAdapter,
    DeltaGapFillDemandAdapter,
    DeltaSyncWorker,
)
