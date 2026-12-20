"""Finite streaming media acquisition under the existing durable demand coordinator."""

import asyncio
import logging
import math
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from telethon.errors import FileReferenceExpiredError, FilerefUpgradeNeededError, RPCError

from ..entity_profile.membership import MembershipSignalCounts, observe_membership_counts
from ..entity_profile.repository import bound_profile_account
from ..flood import TelegramRpcThrottled
from ..image_authorization import ScopeToken
from ..message_contracts import ExtractedMessage
from ..messages.sqlite_bundle import persist_edited_message
from ..messages.telegram_adapter import extract_message_row
from ..observation_order import allocate_observation_order
from ..reactions.contracts import ReactionAggregateSource
from ..sqlite_writer import SQLiteWriter
from ..sync_transactions import write_transaction
from ..telegram_demand import (
    DemandStatus,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    RpcReadTimeoutError,
    durable_demand_context,
)
from ..telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from ..telegram_image_download import (
    PhotoDownloadSession,
    PhotoLocator,
    PhotoTarget,
    PhotoUnsupportedError,
    PhotoWork,
    TelegramImageGateway,
)
from ..telegram_rpc_consumers import DemandKind
from ..telegram_rpc_scheduler import RpcAdmissionError, TelegramRpcMethodRecoveryPending, rpc_attempt_budget
from .contracts import ImageScope
from .fence import DurableBudget, SourceFence
from .limits import MediaLimits
from .repository import ImageSource, current_source
from .store import (
    PartialChunk,
    StoredImage,
    append_partial_chunk,
    cleanup_unpublished,
    finalize_partial,
    generate_partial_filename,
    hash_partial_prefix,
    restore_partial,
    retire_image,
    truncate_partial,
)

logger = logging.getLogger(__name__)
_GET_FILE_METHOD = "telethon.tl.functions.upload.GetFileRequest:be5335be"
_PARTIAL_SLOT_CAP = 2
_BUDGET_HEADROOM_ATTEMPTS = 48
_TERMINAL_COOLDOWN_SECONDS = 60
_MAX_RETRY_COOLDOWN_SECONDS = 60


@dataclass(slots=True)
class _Transfer:
    scope: ScopeToken
    target: PhotoTarget
    attempt: int
    source: ImageSource
    locator: PhotoLocator
    session: PhotoDownloadSession
    owner: asyncio.Task[object] | None
    partial_filename: str
    offset: int
    prefix_digest: str


@dataclass(frozen=True, slots=True)
class _JobAttempt:
    account_id: int
    target: PhotoTarget
    attempt: int
    generation: int = 0


@dataclass(frozen=True, slots=True)
class _PartialResumeState:
    offset: int
    filename: str
    expected_digest: str | None
    resets: int


@dataclass(frozen=True, slots=True)
class _ResolvedSource:
    scope: ScopeToken
    job: _JobAttempt
    source: ImageSource
    locator: PhotoLocator | None
    extracted: ExtractedMessage
    unsupported_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _RebindTarget:
    selected: WorkRevision
    scope: ScopeToken
    target: PhotoTarget
    source: ImageSource | None
    saved_offset: int | None = None
    saved_digest: str | None = None


@dataclass(frozen=True, slots=True)
class _QueuedJob:
    dialog_id: int
    message_id: int
    attempt: int
    source_generation: int
    offset: int
    expected_byte_size: int | None
    partial_filename: str | None
    retry_count: int
    preemption_count: int
    cooldown_until: int | None
    updated_at: int

    def revision(self, account_id: int) -> WorkRevision:
        key = WorkKey(DemandKind.MESSAGE_MEDIA_ACQUISITION, account_id, f"{self.dialog_id}:{self.message_id}")
        rev = f"{self.attempt}:{self.source_generation}:{self.offset}:{self.retry_count}:{self.cooldown_until or 0}"
        return WorkRevision(key, rev)

    def is_large(self, inline_limit: int) -> bool:
        return self.expected_byte_size is not None and self.expected_byte_size >= inline_limit


def _parse_revision(revision: str) -> tuple[int, int, int]:
    parts = revision.split(":")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _matches_resolved_media(source: ImageSource, updated: ImageSource | None, locator: PhotoLocator) -> bool:
    if updated is None or not updated.supported:
        return False
    if updated.object_kind != locator.object_kind or updated.object_id != locator.photo_id:
        return False
    if source.object_kind is None or source.object_id is None:
        return True
    return source.object_kind == locator.object_kind and source.object_id == locator.photo_id


def _same_media(left: PhotoLocator, right: PhotoLocator) -> bool:
    return (left.object_kind, left.photo_id, left.rendition, left.size, left.width, left.height) == (
        right.object_kind,
        right.photo_id,
        right.rendition,
        right.size,
        right.width,
        right.height,
    )


def _collect_orphan_bins(directory: Path, account_id: int, referenced: set[str], retired: list[str]) -> list[str]:
    candidates = list(retired)
    account_dir = directory / str(account_id)
    if not account_dir.is_dir() or account_dir.is_symlink():
        return candidates
    candidates.extend(
        entry.name
        for entry in account_dir.iterdir()
        if entry.suffix == ".bin" and entry.name not in referenced and entry.name not in candidates
    )
    return candidates


def _retire_unreferenced_artifacts(
    conn: sqlite3.Connection, directory: Path, account_id: int, retired: list[str]
) -> None:
    referenced = {
        row[0]
        for row in cast(
            list[tuple[str]],
            conn.execute("SELECT filename FROM message_media_artifacts WHERE account_id=?", (account_id,)).fetchall(),
        )
    }
    for old_name in _collect_orphan_bins(directory, account_id, referenced, retired):
        if old_name not in referenced:
            try:
                retire_image(directory, account_id, old_name)
            except OSError:
                pass  # Startup reconciliation retries failed retirement.


def _job_sort_key(job: _QueuedJob) -> tuple[int, int, int]:
    return job.updated_at, job.dialog_id, job.message_id


def _small_sort_key(job: _QueuedJob) -> tuple[int, int, int, int]:
    return job.expected_byte_size or 0, job.updated_at, job.dialog_id, job.message_id


def _find_active_job(ready: list[_QueuedJob], active_key: tuple[int, int, int] | None) -> _QueuedJob | None:
    if active_key is None:
        return None
    return next((job for job in ready if active_key == (job.dialog_id, job.message_id, job.attempt)), None)


def _can_preempt(active: _QueuedJob, small: list[_QueuedJob], limits: MediaLimits) -> bool:
    return (
        active.is_large(limits.inline_image_max_bytes)
        and active.preemption_count < limits.max_preemptions
        and bool(small)
    )


def _select_candidate(
    ready: list[_QueuedJob],
    active_key: tuple[int, int, int] | None,
    limits: MediaLimits,
) -> tuple[_QueuedJob, bool] | None:
    """Apply 4-tier priority order with preemption cap and active-job affinity."""
    if not ready:
        return None
    small = sorted((job for job in ready if not job.is_large(limits.inline_image_max_bytes)), key=_small_sort_key)
    active = _find_active_job(ready, active_key)
    if active is not None:
        return (small[0], True) if _can_preempt(active, small, limits) else (active, False)
    if small:
        return small[0], False
    pool = [job for job in ready if job.partial_filename is not None] or ready
    return min(pool, key=_job_sort_key), False


def _prune_expired_and_quota(
    conn: sqlite3.Connection,
    account_id: int,
    now: int,
    protected: tuple[int, int],
    max_total_bytes: int,
) -> list[str]:
    expired = [
        row[0]
        for row in cast(
            list[tuple[str]],
            conn.execute(
                "DELETE FROM message_media_artifacts WHERE account_id=? AND expires_at<=? RETURNING filename",
                (account_id, now),
            ).fetchall(),
        )
    ]
    total_row = cast(
        tuple[int],
        conn.execute(
            "SELECT COALESCE(SUM(byte_size), 0) FROM message_media_artifacts WHERE account_id=?",
            (account_id,),
        ).fetchone(),
    )
    total = total_row[0]
    if total <= max_total_bytes:
        return expired
    rows = cast(
        list[tuple[int, int, int, str]],
        conn.execute(
            "SELECT dialog_id,message_id,byte_size,filename FROM message_media_artifacts "
            "WHERE account_id=? AND NOT (dialog_id=? AND message_id=?) "
            "ORDER BY expires_at ASC, dialog_id ASC, message_id ASC",
            (account_id, protected[0], protected[1]),
        ).fetchall(),
    )
    for d_id, m_id, size, filename in rows:
        if total <= max_total_bytes:
            break
        conn.execute(
            "DELETE FROM message_media_artifacts WHERE account_id=? AND dialog_id=? AND message_id=?",
            (account_id, d_id, m_id),
        )
        expired.append(filename)
        total -= size
    return expired


def _load_queued_jobs(conn: sqlite3.Connection, account_id: int) -> list[_QueuedJob]:
    rows = cast(
        list[tuple[int, int, int, int, int, int | None, str | None, int, int, int | None, int]],
        conn.execute(
            "SELECT dialog_id,message_id,attempt_generation,source_generation,offset,"
            "expected_byte_size,partial_filename,retry_count,preemption_count,cooldown_until,updated_at "
            "FROM message_media_jobs WHERE account_id=? AND state IN ('queued','running')",
            (account_id,),
        ).fetchall(),
    )
    return [_QueuedJob(*row) for row in rows]


class MessageImageWorker:
    """Single coordinator-owned active streaming transfer with durable budgets and storage lock."""

    demand_kind = DemandKind.MESSAGE_MEDIA_ACQUISITION

    def __init__(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        writer: SQLiteWriter,
        directory: Path,
        scope: ImageScope,
        gateway: TelegramImageGateway,
        *,
        membership_observer: Callable[[MembershipSignalCounts], None] | None = None,
        limits: MediaLimits = MediaLimits(),
    ) -> None:
        self._conn = conn
        self._writer = writer
        self._directory = directory
        self._scope = scope
        self._gateway = gateway
        self._membership_observer = membership_observer
        self._limits = limits
        self._active: _Transfer | None = None
        self._opening: tuple[int, int, int, int] | None = None
        self._storage_lock = asyncio.Lock()

    def _active_key(self) -> tuple[int, int, int] | None:
        active = self._active
        return None if active is None else (active.target.dialog_id, active.target.message_id, active.attempt)

    def _next_ready_status(self, jobs: list[_QueuedJob], account_id: int, now: float) -> DemandStatus | None:
        ready = [job for job in jobs if (job.cooldown_until or 0) <= now]
        choice = _select_candidate(ready, self._active_key(), self._limits)
        if choice is not None:
            job = choice[0]
            return DemandStatus(
                now, selected=job.revision(account_id), request_method=_GET_FILE_METHOD if job.offset > 0 else None
            )
        waiting = [job.cooldown_until for job in jobs if job.cooldown_until is not None and job.cooldown_until > now]
        return DemandStatus(float(min(waiting))) if waiting else None

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        scope = self._scope.capture()
        if scope is None or bound_profile_account(self._conn) != scope.scope.account_id:
            return None
        account_id = scope.scope.account_id
        jobs = _load_queued_jobs(self._conn, account_id)
        if not jobs:
            return None
        eligible = [job for job in jobs if job.revision(account_id) not in excluded]
        return self._next_ready_status(eligible, account_id, now)

    async def _execute_transfer_slice(
        self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget
    ) -> SliceOutcome:
        try:
            with durable_demand_context(DemandKind.MESSAGE_MEDIA_ACQUISITION):
                return await self._run_transfer(selected, scope, target)
        except TelegramRpcThrottled, TelegramRpcMethodRecoveryPending, RpcAdmissionError:
            self._revoke_opening()
            raise
        except asyncio.CancelledError:
            await self.close()
            raise
        except PhotoUnsupportedError as exc:
            await self.close()
            return await self._fail(selected, scope, reason=str(exc) or "unsupported_media", cooldown=False)
        except OSError, TimeoutError, RpcReadTimeoutError, RpcAttemptBudgetExhaustedError, RPCError:
            return await self._handle_retryable(selected, scope, target)
        except ValueError, RuntimeError:
            return await self._recover_or_fail(selected, scope, target)

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        selected = budget.selected
        if selected is None:
            raise RuntimeError("media slice has no selected work")
        scope = self._scope.capture()
        if scope is None or scope.scope.account_id != selected.key.account_id:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        dialog_id, message_id = (int(part) for part in selected.key.target.split(":"))
        with rpc_attempt_budget(budget):
            return await self._execute_transfer_slice(selected, scope, PhotoTarget(dialog_id, message_id))

    def _needs_rebind(self, selected: WorkRevision, target: PhotoTarget, source: ImageSource | None) -> bool:
        if self._active is not None:
            return source != self._active.source
        if source is None:
            return False
        attempt, selected_generation, _ = _parse_revision(selected.revision)
        row = cast(
            tuple[int] | None,
            self._conn.execute(
                "SELECT source_generation FROM message_media_jobs "
                "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                (selected.key.account_id, target.dialog_id, target.message_id, attempt),
            ).fetchone(),
        )
        job_generation = row[0] if row is not None else selected_generation
        return source.generation != job_generation

    async def _handle_retryable(self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget) -> SliceOutcome:
        source = current_source(self._conn, target.dialog_id, target.message_id)
        if self._needs_rebind(selected, target, source):
            return await self._rebind_same_media(_RebindTarget(selected, scope, target, source))
        await self.close()
        return await self._schedule_retry_or_fail(selected, scope, target)

    async def _schedule_retry_or_fail(
        self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget
    ) -> SliceOutcome:
        attempt = _parse_revision(selected.revision)[0]
        now = int(time.time())
        result_box: list[tuple[str, int, int, int]] = []

        def bump(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                row = cast(
                    tuple[int, int, int, int] | None,
                    conn.execute(
                        "SELECT retry_count,remaining,setup_remaining,offset FROM message_media_jobs "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? "
                        "AND state IN ('queued','running')",
                        (scope.scope.account_id, target.dialog_id, target.message_id, attempt),
                    ).fetchone(),
                )
                if row is None:
                    return False
                next_retry = row[0] + 1
                if next_retry >= self._limits.max_job_retries or row[1] <= 0 or row[2] <= 0:
                    return False
                delay = min(_MAX_RETRY_COOLDOWN_SECONDS, 1 << next_retry)
                cooldown = now + delay
                conn.execute(
                    "UPDATE message_media_jobs SET state='queued',retry_count=?,cooldown_until=?,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                    (next_retry, cooldown, now, scope.scope.account_id, target.dialog_id, target.message_id, attempt),
                )
                result_box.append((f"{next_retry}:{cooldown}", row[3], next_retry, cooldown))
                return True

        if not await self._writer.run(bump):
            return await self._fail(selected, scope, reason="acquisition_failed", cooldown=True)
        _, offset, retry_count, cooldown = result_box[0]
        source = current_source(self._conn, target.dialog_id, target.message_id)
        gen = source.generation if source is not None else _parse_revision(selected.revision)[1]
        return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, f"{attempt}:{gen}:{offset}:{retry_count}:{cooldown}")

    async def _recover_or_fail(self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget) -> SliceOutcome:
        source = current_source(self._conn, target.dialog_id, target.message_id)
        if self._needs_rebind(selected, target, source):
            return await self._rebind_same_media(_RebindTarget(selected, scope, target, source))
        await self.close()
        return await self._fail(selected, scope, reason="acquisition_failed", cooldown=True)

    def _source_is_current(
        self, conn: sqlite3.Connection, scope: ScopeToken, target: PhotoTarget, source: ImageSource
    ) -> bool:
        return (
            bound_profile_account(conn) == scope.scope.account_id
            and current_source(conn, target.dialog_id, target.message_id) == source
            and self._scope.is_current(scope)
        )

    @contextmanager
    def _guard_observation_scope(self, conn: sqlite3.Connection, scope: ScopeToken) -> Iterator[None]:
        yield
        if bound_profile_account(conn) != scope.scope.account_id or not self._scope.is_current(scope):
            raise RuntimeError("media observation scope changed")

    async def _mark_preemption_if_switching(self, target: PhotoTarget, attempt: int) -> None:
        active = self._active
        if active is None or (active.target == target and active.attempt == attempt):
            return
        if active.locator.size < self._limits.inline_image_max_bytes:
            return

        def bump(conn: sqlite3.Connection) -> None:
            with write_transaction(conn):
                conn.execute(
                    "UPDATE message_media_jobs SET preemption_count=preemption_count+1,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                    (
                        int(time.time()),
                        active.scope.scope.account_id,
                        active.target.dialog_id,
                        active.target.message_id,
                        active.attempt,
                    ),
                )

        await self._writer.run(bump)

    async def _run_transfer(self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget) -> SliceOutcome:
        attempt, source_generation, offset = _parse_revision(selected.revision)
        source = current_source(self._conn, target.dialog_id, target.message_id)
        if source is None or source.generation != source_generation:
            return await self._rebind_same_media(_RebindTarget(selected, scope, target, source))
        transfer = self._active
        if (
            transfer is None
            or transfer.target != target
            or transfer.attempt != attempt
            or transfer.owner != asyncio.current_task()
        ):
            await self._mark_preemption_if_switching(target, attempt)
            await self.close()
            transfer = await self._open(scope, target, attempt, source_generation)
        if transfer is None:
            return await self._handle_unopened(selected, scope, target, source_generation)
        try:
            return await self._receive(selected, transfer, offset)
        except FileReferenceExpiredError, FilerefUpgradeNeededError:
            return await self._refresh_reference(selected, transfer)

    async def _handle_unopened(
        self, selected: WorkRevision, scope: ScopeToken, target: PhotoTarget, generation: int
    ) -> SliceOutcome:
        current = current_source(self._conn, target.dialog_id, target.message_id)
        if current is not None and current.generation != generation:
            return await self._rebind_same_media(_RebindTarget(selected, scope, target, current))
        return SliceOutcome(selected, SliceOutcomeKind.STALE)

    async def _rebind_same_media(self, request: _RebindTarget) -> SliceOutcome:
        selected, scope, target, source = request.selected, request.scope, request.target, request.source
        saved_offset, saved_digest = request.saved_offset, request.saved_digest
        active = self._active
        await self.close()
        if source is None or source.object_kind is None or source.object_id is None or not source.supported:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        attempt, selected_generation, _ = _parse_revision(selected.revision)
        generation = (
            active.source.generation if active is not None and active.attempt == attempt else selected_generation
        )
        saved_box: list[tuple[int, int, int]] = []

        def rebind(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                row = cast(
                    tuple[int, int, int | None] | None,
                    conn.execute(
                        "SELECT offset,retry_count,cooldown_until FROM message_media_jobs "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? "
                        "AND source_generation=? AND media_object_kind=? AND media_object_id=? "
                        "AND state IN ('queued','running')",
                        (
                            scope.scope.account_id,
                            target.dialog_id,
                            target.message_id,
                            attempt,
                            generation,
                            source.object_kind,
                            source.object_id,
                        ),
                    ).fetchone(),
                )
                if row is None or not self._source_is_current(conn, scope, target, source):
                    return False
                self._scope.sources.revoke(scope.scope.account_id, target.dialog_id, target.message_id, attempt)
                next_offset = saved_offset if saved_offset is not None else row[0]
                if saved_offset is not None and saved_digest is not None:
                    conn.execute(
                        "UPDATE message_media_jobs SET source_generation=?,offset=?,partial_prefix_sha256=?,"
                        "state='queued',updated_at=? "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? "
                        "AND source_generation=?",
                        (
                            source.generation,
                            saved_offset,
                            saved_digest,
                            int(time.time()),
                            scope.scope.account_id,
                            target.dialog_id,
                            target.message_id,
                            attempt,
                            generation,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE message_media_jobs SET source_generation=?,state='queued',updated_at=? "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? "
                        "AND source_generation=?",
                        (
                            source.generation,
                            int(time.time()),
                            scope.scope.account_id,
                            target.dialog_id,
                            target.message_id,
                            attempt,
                            generation,
                        ),
                    )
                saved_box.append((next_offset, row[1], row[2] or 0))
                return True

        if not await self._writer.run(rebind):
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        offset, retry_count, cooldown = saved_box[0]
        return SliceOutcome(
            selected, SliceOutcomeKind.PROGRESSED, f"{attempt}:{source.generation}:{offset}:{retry_count}:{cooldown}"
        )

    async def _receive(self, selected: WorkRevision, transfer: _Transfer, offset: int) -> SliceOutcome:
        if transfer.offset != offset:
            return await self._record_offset(selected, transfer, transfer.offset, transfer.prefix_digest)
        if transfer.offset == transfer.locator.size:
            return await self._publish(selected, transfer)
        start_offset = transfer.offset
        chunk_count = 0
        async for chunk in transfer.session.chunks(offset=start_offset):
            if transfer.offset + len(chunk) > min(self._limits.max_bytes, transfer.locator.size):
                raise ValueError("media size exceeded")
            async with self._storage_lock:
                await asyncio.to_thread(
                    append_partial_chunk,
                    self._directory,
                    transfer.scope.scope.account_id,
                    transfer.partial_filename,
                    PartialChunk(transfer.offset, chunk),
                    max_bytes=self._limits.max_bytes,
                )
            transfer.offset += len(chunk)
            chunk_count += 1
        if transfer.offset == transfer.locator.size:
            return await self._publish(selected, transfer)
        if chunk_count == 0 or transfer.offset == start_offset:
            raise ValueError("media download made no progress")
        prefix_hex = await self._compute_prefix_digest(transfer)
        return await self._record_offset(selected, transfer, transfer.offset, prefix_hex)

    async def _compute_prefix_digest(self, transfer: _Transfer) -> str:
        async with self._storage_lock:
            hashed = await asyncio.to_thread(
                hash_partial_prefix,
                self._directory,
                transfer.scope.scope.account_id,
                transfer.partial_filename,
                transfer.offset,
            )
        if hashed is None or hashed[0] < transfer.offset:
            raise OSError("media partial missing after write")
        transfer.prefix_digest = hashed[1]
        return hashed[1]

    async def _refresh_reference(self, selected: WorkRevision, transfer: _Transfer) -> SliceOutcome:
        def reserve(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                if not self._current(conn, transfer):
                    return False
                return (
                    conn.execute(
                        "UPDATE message_media_jobs SET reference_refreshes=1 WHERE account_id=? AND dialog_id=? "
                        "AND message_id=? AND attempt_generation=? AND reference_refreshes=0 AND state='running'",
                        (
                            transfer.scope.scope.account_id,
                            transfer.target.dialog_id,
                            transfer.target.message_id,
                            transfer.attempt,
                        ),
                    ).rowcount
                    == 1
                )

        if not await self._writer.run(reserve):
            raise ValueError("media reference refresh unavailable")
        previous = transfer.locator
        await self.close()
        refreshed = await self._open(transfer.scope, transfer.target, transfer.attempt, transfer.source.generation)
        if refreshed is None or not _same_media(refreshed.locator, previous):
            await self.close()
            raise ValueError("media changed during reference refresh")
        return await self._record_offset(selected, refreshed, refreshed.offset, refreshed.prefix_digest)

    async def _reclaim_partial_slot_if_needed(self, account_id: int, target: PhotoTarget, attempt: int) -> None:
        async with self._storage_lock:
            rows = cast(
                list[tuple[int, int, int, str]],
                self._conn.execute(
                    "SELECT dialog_id,message_id,attempt_generation,partial_filename FROM message_media_jobs "
                    "WHERE account_id=? AND partial_filename IS NOT NULL "
                    "AND NOT (dialog_id=? AND message_id=? AND attempt_generation=?) "
                    "ORDER BY updated_at ASC, dialog_id ASC, message_id ASC",
                    (account_id, target.dialog_id, target.message_id, attempt),
                ).fetchall(),
            )
            excess = len(rows) - (_PARTIAL_SLOT_CAP - 1)
            if excess <= 0:
                return
            to_reclaim = rows[:excess]

            def clear_rows(conn: sqlite3.Connection) -> None:
                with write_transaction(conn):
                    for d_id, m_id, att, _ in to_reclaim:
                        conn.execute(
                            "UPDATE message_media_jobs SET offset=0,partial_filename=NULL,partial_prefix_sha256=NULL "
                            "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                            (account_id, d_id, m_id, att),
                        )

            await self._writer.run(clear_rows)
            for _, _, _, filename in to_reclaim:
                await asyncio.to_thread(retire_image, self._directory, account_id, filename)

    async def _prepare_partial_state(
        self, scope: ScopeToken, target: PhotoTarget, attempt: int, locator: PhotoLocator
    ) -> tuple[str, int, str]:
        account_id = scope.scope.account_id
        job = cast(
            tuple[int, str | None, str | None, int, str | None, int | None] | None,
            self._conn.execute(
                "SELECT offset,partial_filename,partial_prefix_sha256,partial_resets,rendition,expected_byte_size "
                "FROM message_media_jobs WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                (account_id, target.dialog_id, target.message_id, attempt),
            ).fetchone(),
        )
        if job is not None and job[0] > 0 and job[1] and job[4] == locator.rendition and job[5] == locator.size:
            resumed = await self._verify_resumable_partial(
                _JobAttempt(account_id, target, attempt),
                _PartialResumeState(job[0], job[1], job[2], job[3]),
            )
            if resumed is not None:
                return resumed
        await self._reclaim_partial_slot_if_needed(account_id, target, attempt)
        new_name = generate_partial_filename()

        def persist_name(conn: sqlite3.Connection) -> None:
            with write_transaction(conn):
                conn.execute(
                    "UPDATE message_media_jobs SET offset=0,partial_filename=?,partial_prefix_sha256=NULL,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                    (new_name, int(time.time()), account_id, target.dialog_id, target.message_id, attempt),
                )

        await self._writer.run(persist_name)
        return new_name, 0, ""

    async def _verify_resumable_partial(
        self,
        job: _JobAttempt,
        state: _PartialResumeState,
    ) -> tuple[str, int, str] | None:
        async with self._storage_lock:
            checked = await asyncio.to_thread(
                hash_partial_prefix, self._directory, job.account_id, state.filename, state.offset
            )
            if (
                checked is not None
                and checked[0] >= state.offset
                and state.expected_digest
                and checked[1] == state.expected_digest
            ):
                if checked[0] > state.offset:
                    await asyncio.to_thread(
                        truncate_partial, self._directory, job.account_id, state.filename, state.offset
                    )
                return state.filename, state.offset, state.expected_digest
            await asyncio.to_thread(retire_image, self._directory, job.account_id, state.filename)
        if state.resets == 0:
            replenish = math.ceil(state.offset / self._limits.chunk_bytes)

            def grant_reset(conn: sqlite3.Connection) -> None:
                with write_transaction(conn):
                    conn.execute(
                        "UPDATE message_media_jobs SET remaining=remaining+?,partial_resets=1,"
                        "offset=0,partial_filename=NULL,partial_prefix_sha256=NULL "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                        (replenish, job.account_id, job.target.dialog_id, job.target.message_id, job.attempt),
                    )

            await self._writer.run(grant_reset)
        return None

    async def _open(self, scope: ScopeToken, target: PhotoTarget, attempt: int, generation: int) -> _Transfer | None:
        source = current_source(self._conn, target.dialog_id, target.message_id)
        if source is None or source.generation != generation or not source.supported:
            return None
        self._opening = (scope.scope.account_id, target.dialog_id, target.message_id, attempt)

        def reserve(conn: sqlite3.Connection) -> int:
            with write_transaction(conn):
                if not self._source_is_current(conn, scope, target, source):
                    raise RuntimeError("media source changed")
                return allocate_observation_order(conn)

        order = await self._writer.run(reserve)
        allowance = DurableBudget(self._writer, scope.scope.account_id, target.dialog_id, target.message_id, attempt)
        source_fence = SourceFence(
            self._writer, self._scope, scope, target.dialog_id, target.message_id, source, attempt
        )
        observation = await self._gateway.resolve_photo(
            target, scope=scope.scope, observation_order=order, budget=allowance, source_fence=source_fence
        )
        locator = observation.locator
        extracted = replace(extract_message_row(target.dialog_id, observation.message), observation_order=order)
        if extracted.message.message_id != target.message_id:
            raise ValueError("media identity mismatch")
        updated = await self._apply_resolved_source(
            _ResolvedSource(
                scope,
                _JobAttempt(scope.scope.account_id, target, attempt, generation),
                source,
                locator,
                extracted,
                unsupported_reason=observation.unsupported_reason,
            )
        )
        if updated is None:
            self._revoke_opening()
            return None
        assert locator is not None
        partial_filename, offset, prefix_digest = await self._prepare_partial_state(scope, target, attempt, locator)
        fence = SourceFence(self._writer, self._scope, scope, target.dialog_id, target.message_id, updated, attempt)
        session = await self._gateway.open_photo_download(
            locator,
            scope=scope.scope,
            work=PhotoWork(
                f"{scope.scope.account_id}:{target.dialog_id}:{target.message_id}",
                str(attempt),
                str(updated.generation),
            ),
            budget=allowance,
            source_fence=fence,
        )
        transfer = _Transfer(
            scope,
            target,
            attempt,
            updated,
            locator,
            session,
            asyncio.current_task(),
            partial_filename,
            offset,
            prefix_digest,
        )
        self._active = transfer
        self._opening = None
        return transfer

    def _fail_unresolved_source(self, conn: sqlite3.Connection, job: _JobAttempt, reason: str) -> None:
        conn.execute(
            "UPDATE message_media_jobs SET state='failed',reason=?,updated_at=? "
            "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? AND source_generation=?",
            (
                reason,
                int(time.time()),
                job.account_id,
                job.target.dialog_id,
                job.target.message_id,
                job.attempt,
                job.generation,
            ),
        )

    def _unsupported_reason(self, source: ImageSource, locator: PhotoLocator | None, override: str | None) -> str:
        if locator is not None and locator.size > self._limits.max_bytes:
            return "too_large"
        if override is not None:
            return override
        return "unsupported_photo" if source.kind in ("photo", "other") else "unsupported_media"

    def _mark_job_running(
        self,
        conn: sqlite3.Connection,
        job: _JobAttempt,
        updated: ImageSource,
        locator: PhotoLocator,
    ) -> int:
        job_row = cast(
            tuple[int, int] | None,
            conn.execute(
                "SELECT budget_sized,setup_remaining FROM message_media_jobs "
                "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                (job.account_id, job.target.dialog_id, job.target.message_id, job.attempt),
            ).fetchone(),
        )
        if job_row is None:
            return 0
        budget_sized, setup_remaining = job_row
        now = int(time.time())
        if budget_sized == 0:
            sized_remaining = (
                math.ceil(locator.size / self._limits.chunk_bytes) + _BUDGET_HEADROOM_ATTEMPTS + setup_remaining
            )
            return conn.execute(
                "UPDATE message_media_jobs SET state='running',source_generation=?,media_object_kind=?,"
                "media_object_id=?,expected_byte_size=?,rendition=?,remaining=?,budget_sized=1,updated_at=? "
                "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? AND source_generation=?",
                (
                    updated.generation,
                    locator.object_kind,
                    locator.photo_id,
                    locator.size,
                    locator.rendition,
                    sized_remaining,
                    now,
                    job.account_id,
                    job.target.dialog_id,
                    job.target.message_id,
                    job.attempt,
                    job.generation,
                ),
            ).rowcount
        return conn.execute(
            "UPDATE message_media_jobs SET state='running',source_generation=?,media_object_kind=?,"
            "media_object_id=?,updated_at=? "
            "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? AND source_generation=?",
            (
                updated.generation,
                locator.object_kind,
                locator.photo_id,
                now,
                job.account_id,
                job.target.dialog_id,
                job.target.message_id,
                job.attempt,
                job.generation,
            ),
        ).rowcount

    async def _apply_resolved_source(self, resolved: _ResolvedSource) -> ImageSource | None:
        membership_counts: list[MembershipSignalCounts] = []

        def apply(conn: sqlite3.Connection) -> ImageSource | None:
            with write_transaction(conn), self._guard_observation_scope(conn, resolved.scope):
                if not self._source_is_current(conn, resolved.scope, resolved.job.target, resolved.source):
                    return None
                result = persist_edited_message(
                    conn,
                    resolved.extracted,
                    old_text=None,
                    edit_date=getattr(resolved.extracted.message, "edit_date", None),
                    reaction_source=ReactionAggregateSource.HISTORY,
                    profile_owner_account_id=resolved.scope.scope.account_id,
                )
                membership_counts.append(result.membership_counts)
                updated = current_source(conn, resolved.job.target.dialog_id, resolved.job.target.message_id)
                if (
                    resolved.locator is None
                    or not 0 < resolved.locator.size <= self._limits.max_bytes
                    or not _matches_resolved_media(resolved.source, updated, resolved.locator)
                ):
                    reason = self._unsupported_reason(resolved.source, resolved.locator, resolved.unsupported_reason)
                    self._fail_unresolved_source(conn, resolved.job, reason)
                    return None
                assert updated is not None
                count = self._mark_job_running(conn, resolved.job, updated, resolved.locator)
                return updated if count == 1 else None

        updated = await self._writer.run(apply)
        observe_membership_counts(
            self._membership_observer, membership_counts, logger=logger, failure_event="membership_observer_failed"
        )
        return updated

    async def _record_offset(
        self, selected: WorkRevision, transfer: _Transfer, offset: int, prefix_digest: str
    ) -> SliceOutcome:
        row_info: list[tuple[int, int]] = []

        def save(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                if not self._current(conn, transfer):
                    return False
                changed = conn.execute(
                    "UPDATE message_media_jobs SET offset=?,partial_prefix_sha256=?,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? "
                    "AND attempt_generation=? AND source_generation=? AND state='running'",
                    (
                        offset,
                        prefix_digest,
                        int(time.time()),
                        transfer.scope.scope.account_id,
                        transfer.target.dialog_id,
                        transfer.target.message_id,
                        transfer.attempt,
                        transfer.source.generation,
                    ),
                ).rowcount
                if changed != 1:
                    return False
                meta = cast(
                    tuple[int, int | None],
                    conn.execute(
                        "SELECT retry_count,cooldown_until FROM message_media_jobs "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                        (
                            transfer.scope.scope.account_id,
                            transfer.target.dialog_id,
                            transfer.target.message_id,
                            transfer.attempt,
                        ),
                    ).fetchone(),
                )
                row_info.append((meta[0], meta[1] or 0))
                return True

        if not await self._writer.run(save):
            source = current_source(self._conn, transfer.target.dialog_id, transfer.target.message_id)
            return await self._rebind_same_media(_RebindTarget(selected, transfer.scope, transfer.target, source))
        retry_count, cooldown = row_info[0]
        return SliceOutcome(
            selected,
            SliceOutcomeKind.PROGRESSED,
            f"{transfer.attempt}:{transfer.source.generation}:{offset}:{retry_count}:{cooldown}",
        )

    def _current(self, conn: sqlite3.Connection, transfer: _Transfer) -> bool:
        return (
            bound_profile_account(conn) == transfer.scope.scope.account_id
            and current_source(conn, transfer.target.dialog_id, transfer.target.message_id) == transfer.source
            and self._scope.is_current(transfer.scope)
        )

    async def _publish(self, selected: WorkRevision, transfer: _Transfer) -> SliceOutcome:
        async with self._storage_lock:
            return await self._publish_locked(selected, transfer)

    async def _publish_locked(self, selected: WorkRevision, transfer: _Transfer) -> SliceOutcome:
        artifact = await asyncio.to_thread(
            finalize_partial,
            self._directory,
            transfer.scope.scope.account_id,
            transfer.partial_filename,
            transfer.locator.size,
            max_bytes=self._limits.max_bytes,
        )
        now = int(time.time())
        expires_at = now + self._limits.ttl_seconds
        committed = await self._commit_publication(transfer, artifact, now, expires_at)
        if not committed:
            source = current_source(self._conn, transfer.target.dialog_id, transfer.target.message_id)
            same_object = (
                source is not None
                and source.supported
                and source.object_kind == transfer.locator.object_kind
                and source.object_id == transfer.locator.photo_id
            )
            if same_object:
                await asyncio.to_thread(
                    restore_partial,
                    self._directory,
                    transfer.scope.scope.account_id,
                    artifact.filename,
                    transfer.partial_filename,
                )
                return await self._rebind_same_media(
                    _RebindTarget(
                        selected,
                        transfer.scope,
                        transfer.target,
                        source,
                        saved_offset=artifact.byte_size,
                        saved_digest=artifact.sha256,
                    )
                )
            await asyncio.to_thread(retire_image, self._directory, transfer.scope.scope.account_id, artifact.filename)
            return await self._rebind_same_media(_RebindTarget(selected, transfer.scope, transfer.target, source))
        await self.close()
        return SliceOutcome(
            selected, SliceOutcomeKind.TERMINAL, f"complete:{transfer.attempt}:{transfer.source.generation}"
        )

    async def _commit_publication(self, transfer: _Transfer, artifact: StoredImage, now: int, expires_at: int) -> bool:
        retired: list[str] = []
        receipt = [False]
        account_id = transfer.scope.scope.account_id

        def commit(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                if not self._current(conn, transfer):
                    return False
                self._scope.sources.revoke(
                    account_id, transfer.target.dialog_id, transfer.target.message_id, transfer.attempt
                )
                changed = conn.execute(
                    "UPDATE message_media_jobs SET state='complete',offset=?,partial_filename=NULL,"
                    "partial_prefix_sha256=NULL,cooldown_until=NULL,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? "
                    "AND attempt_generation=? AND source_generation=? AND state='running'",
                    (
                        artifact.byte_size,
                        now,
                        account_id,
                        transfer.target.dialog_id,
                        transfer.target.message_id,
                        transfer.attempt,
                        transfer.source.generation,
                    ),
                ).rowcount
                if changed != 1:
                    return False
                prev = cast(
                    tuple[str] | None,
                    conn.execute(
                        "SELECT filename FROM message_media_artifacts WHERE account_id=? AND dialog_id=? AND message_id=?",
                        (account_id, transfer.target.dialog_id, transfer.target.message_id),
                    ).fetchone(),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO message_media_artifacts("
                    "account_id,dialog_id,message_id,media_object_kind,media_object_id,source_generation,"
                    "filename,sha256,byte_size,mime_type,original_filename,width,height,expires_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        account_id,
                        transfer.target.dialog_id,
                        transfer.target.message_id,
                        transfer.locator.object_kind,
                        transfer.locator.photo_id,
                        transfer.source.generation,
                        artifact.filename,
                        artifact.sha256,
                        artifact.byte_size,
                        transfer.locator.mime_type,
                        transfer.locator.original_filename,
                        transfer.locator.width,
                        transfer.locator.height,
                        expires_at,
                    ),
                )
                if prev is not None:
                    retired.append(prev[0])
                retired.extend(
                    _prune_expired_and_quota(
                        conn,
                        account_id,
                        now,
                        (transfer.target.dialog_id, transfer.target.message_id),
                        self._limits.max_total_bytes,
                    )
                )
            receipt[0] = True
            _retire_unreferenced_artifacts(conn, self._directory, account_id, retired)
            return True

        try:
            return await self._writer.run(commit)
        except BaseException:
            if not receipt[0]:
                await asyncio.to_thread(retire_image, self._directory, account_id, artifact.filename)
            raise

    async def _fail(self, selected: WorkRevision, scope: ScopeToken, *, reason: str, cooldown: bool) -> SliceOutcome:
        dialog_id, message_id = (int(part) for part in selected.key.target.split(":"))
        attempt = _parse_revision(selected.revision)[0]
        cooldown_until = int(time.time()) + _TERMINAL_COOLDOWN_SECONDS if cooldown else None
        removed_partial: list[str] = []

        def fail(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                if bound_profile_account(conn) != scope.scope.account_id or not self._scope.is_current(scope):
                    return False
                self._scope.sources.revoke(scope.scope.account_id, dialog_id, message_id, attempt)
                partial_row = cast(
                    tuple[str | None] | None,
                    conn.execute(
                        "SELECT partial_filename FROM message_media_jobs "
                        "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=?",
                        (selected.key.account_id, dialog_id, message_id, attempt),
                    ).fetchone(),
                )
                changed = conn.execute(
                    "UPDATE message_media_jobs SET state='failed',reason=?,cooldown_until=?,"
                    "partial_filename=NULL,partial_prefix_sha256=NULL,updated_at=? "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? AND attempt_generation=? "
                    "AND state IN ('queued','running')",
                    (reason, cooldown_until, int(time.time()), selected.key.account_id, dialog_id, message_id, attempt),
                ).rowcount
                if changed == 1 and partial_row is not None and partial_row[0]:
                    removed_partial.append(partial_row[0])
                return changed == 1

        if not await self._writer.run(fail):
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if removed_partial:
            async with self._storage_lock:
                await asyncio.to_thread(retire_image, self._directory, scope.scope.account_id, removed_partial[0])
        return SliceOutcome(selected, SliceOutcomeKind.TERMINAL, f"failed:{attempt}")

    async def close(self, *, preserve_resume: bool = False) -> None:
        del preserve_resume
        self._revoke_opening()
        transfer, self._active = self._active, None
        if transfer is not None:
            self._scope.sources.revoke(
                transfer.scope.scope.account_id, transfer.target.dialog_id, transfer.target.message_id, transfer.attempt
            )
            await transfer.session.close()

    def _revoke_opening(self) -> None:
        opening, self._opening = self._opening, None
        if opening is not None:
            self._scope.sources.revoke(*opening)

    async def reconcile_files(self) -> None:
        """Reconcile only this verified account's artifacts and partials under the storage lock."""
        async with self._storage_lock:
            scope = self._scope.capture()
            if scope is None or bound_profile_account(self._conn) != scope.scope.account_id:
                raise RuntimeError("verified account unavailable")
            account_id = scope.scope.account_id
            now = int(time.time())

            def prune_expired(conn: sqlite3.Connection) -> None:
                with write_transaction(conn):
                    conn.execute(
                        "DELETE FROM message_media_artifacts WHERE account_id=? AND expires_at<=?",
                        (account_id, now),
                    )

            await self._writer.run(prune_expired)
            rows = cast(
                list[tuple[str]],
                self._conn.execute(
                    "SELECT filename FROM message_media_artifacts WHERE account_id=?", (account_id,)
                ).fetchall(),
            )
            partial_rows = cast(
                list[tuple[str]],
                self._conn.execute(
                    "SELECT partial_filename FROM message_media_jobs "
                    "WHERE account_id=? AND state IN ('queued','running','blocked') "
                    "AND partial_filename IS NOT NULL",
                    (account_id,),
                ).fetchall(),
            )
            try:
                await asyncio.to_thread(
                    cleanup_unpublished,
                    self._directory,
                    account_id,
                    frozenset(row[0] for row in rows),
                    referenced_partials=frozenset(row[0] for row in partial_rows),
                )
            except OSError:
                raise RuntimeError("media storage unavailable") from None
