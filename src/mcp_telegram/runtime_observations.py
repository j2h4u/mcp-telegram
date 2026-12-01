"""Bounded structured runtime observations stored in sync.db."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import queue
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Protocol, cast

from .sqlite_writer import SQLiteWriter
from .sync_transactions import write_transaction
from .telegram_rpc_recovery import RecoveryObservation, RecoveryObservationEvent, RecoveryStage
from .telegram_update_store import (
    UpdateRecord,
    begin_update_run,
    bind_verified_account,
    end_update_run,
    reset_updates,
    write_update_batch,
)

RUNTIME_INSTANCE_ID = uuid.uuid4().hex
MAX_PAYLOAD_BYTES = 1024
DEFAULT_ROW_CAP = 100_000
_PRUNE_BATCH_SIZE = 1_000
_WRITER_POLL_SECONDS = 0.05
_FLUSH_BATCH_SIZE = 32
_UUID_HEX_LENGTH = 32
ALLOWED_KINDS = frozenset(
    {
        "mcp.call",
        "telegram.inbox_read_received",
        "sync.inbox_read_finished",
        "sync.read_reconciliation",
        "runtime.started",
        "runtime.stopped",
        "runtime.connection_observed",
        "runtime.catch_up_requested",
        "runtime.catch_up_request_failed",
        "runtime.task_failed",
        "telegram.rpc_admission",
        "telegram.rpc_request",
        "telegram.recovery",
        "telegram.demand",
        "telegram.update_flow",
        "daemon.request_timing",
        "entity_profile.pair",
        "entity_profile.membership",
        "sync.delta_gap_fill",
        "message_fact.read_at",
        "reaction.aggregate",
        "reaction.detail",
        "reaction.invalidation",
        "runtime.telemetry_loss",
        "hydration.queue_snapshot",
        "draft.observed",
        "draft.recovery",
    }
)

logger = logging.getLogger(__name__)


class UpdateRingPort(Protocol):
    runtime_id: str
    generation: int | None
    request_revision: int
    desired_account: int | None
    logout_serial: int
    completed_logout_serial: int

    def reset(self, reason: str) -> None: ...
    def complete_bind(self, account_id: int, revision: int, generation: int) -> None: ...
    def peek_batch(self, *, max_count: int, max_bytes: int) -> tuple[UpdateRecord, ...]: ...
    def ack_batch(self, records: tuple[UpdateRecord, ...]) -> None: ...
    def release_batch(self) -> None: ...
    def discard_batch(self, records: tuple[UpdateRecord, ...]) -> None: ...
    def counters(self) -> dict[str, int]: ...


class RuntimeObservationPolicy(Protocol):
    """Operator-owned limits required by the asynchronous observation sink."""

    @property
    def prune_every_writes(self) -> int: ...

    @property
    def writer_busy_timeout_ms(self) -> int: ...

    @property
    def queue_capacity(self) -> int: ...

    @property
    def writer_startup_wait_seconds(self) -> float: ...

    @property
    def shutdown_drain_grace_seconds(self) -> float: ...

    @property
    def row_cap(self) -> int: ...

    @property
    def rpc_summary_interval_seconds(self) -> float: ...


def tool_telemetry_identity(tool_name: str) -> tuple[str, int]:
    """Return the stable product capability and wire-contract generation."""
    if tool_name in {"get_sync_alerts", "list_important_events"}:
        return "conversation_changes", 0
    if tool_name == "list_conversation_changes":
        return "conversation_changes", 1
    return tool_name, 1


def encode_payload(payload: Mapping[str, object] | None) -> str:
    encoded = json.dumps(dict(payload or {}), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("runtime event payload exceeds 1024 bytes")
    return encoded


def _normalize_tool_identity(
    kind: str,
    tool_name: str | None,
    tool_capability: str | None,
    contract_version: int | None,
) -> tuple[str | None, int | None]:
    if kind == "mcp.call" and tool_name is not None:
        default_capability, default_contract = tool_telemetry_identity(tool_name)
        return (
            default_capability if tool_capability is None else tool_capability,
            default_contract if contract_version is None else contract_version,
        )
    return tool_capability, contract_version


def record_runtime_observation(  # noqa: PLR0913
    conn: sqlite3.Connection,
    *,
    kind: str,
    dialog_id: int | None = None,
    operation_id: str | None = None,
    outcome: str | None = None,
    reason_code: str | None = None,
    duration_ms: float | None = None,
    tool_name: str | None = None,
    tool_capability: str | None = None,
    contract_version: int | None = None,
    result_count: int | None = None,
    has_cursor: bool | None = None,
    page_depth: int | None = None,
    has_filter: bool | None = None,
    error_type: str | None = None,
    payload: Mapping[str, object] | None = None,
    observed_at_ms: int | None = None,
) -> int:
    """Append one allowlisted observation without committing the caller's transaction."""
    return _insert_observation(
        conn,
        _prepare_observation(
            kind=kind,
            dialog_id=dialog_id,
            operation_id=operation_id,
            outcome=outcome,
            reason_code=reason_code,
            duration_ms=duration_ms,
            tool_name=tool_name,
            tool_capability=tool_capability,
            contract_version=contract_version,
            result_count=result_count,
            has_cursor=has_cursor,
            page_depth=page_depth,
            has_filter=has_filter,
            error_type=error_type,
            payload=payload,
            observed_at_ms=observed_at_ms,
        ),
    )


def _insert_observation(conn: sqlite3.Connection, job: _ObservationJob) -> int:
    cursor = conn.execute(
        """INSERT INTO runtime_observations(
               observed_at_ms, kind, runtime_instance_id, operation_id, outcome,
               reason_code, dialog_id, duration_ms, tool_name, tool_capability, contract_version, result_count,
               has_cursor, page_depth, has_filter, error_type, payload_json
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            job.observed_at_ms,
            job.kind,
            RUNTIME_INSTANCE_ID,
            job.operation_id,
            job.outcome,
            job.reason_code,
            job.dialog_id,
            job.duration_ms,
            job.tool_name,
            job.tool_capability,
            job.contract_version,
            job.result_count,
            None if job.has_cursor is None else int(job.has_cursor),
            job.page_depth,
            None if job.has_filter is None else int(job.has_filter),
            job.error_type,
            job.payload_json,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("runtime event insert did not return an id")
    return cursor.lastrowid


@dataclass(frozen=True, slots=True)
class _ObservationJob:
    """Immutable, content-free work item passed from a callback to the writer."""

    observed_at_ms: int
    kind: str
    dialog_id: int | None
    operation_id: str | None
    outcome: str | None
    reason_code: str | None
    duration_ms: float | None
    tool_name: str | None
    tool_capability: str | None
    contract_version: int | None
    result_count: int | None
    has_cursor: bool | None
    page_depth: int | None
    has_filter: bool | None
    error_type: str | None
    payload_json: str


def _prepare_observation(  # noqa: PLR0913
    *,
    kind: str,
    dialog_id: int | None = None,
    operation_id: str | None = None,
    outcome: str | None = None,
    reason_code: str | None = None,
    duration_ms: float | None = None,
    tool_name: str | None = None,
    tool_capability: str | None = None,
    contract_version: int | None = None,
    result_count: int | None = None,
    has_cursor: bool | None = None,
    page_depth: int | None = None,
    has_filter: bool | None = None,
    error_type: str | None = None,
    payload: Mapping[str, object] | None = None,
    observed_at_ms: int | None = None,
) -> _ObservationJob:
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"unsupported runtime event kind: {kind}")
    tool_capability, contract_version = _normalize_tool_identity(
        kind,
        tool_name,
        tool_capability,
        contract_version,
    )
    return _ObservationJob(
        observed_at_ms=int(time.time() * 1000) if observed_at_ms is None else observed_at_ms,
        kind=kind,
        dialog_id=dialog_id,
        operation_id=operation_id,
        outcome=outcome,
        reason_code=reason_code,
        duration_ms=duration_ms,
        tool_name=tool_name,
        tool_capability=tool_capability,
        contract_version=contract_version,
        result_count=result_count,
        has_cursor=has_cursor,
        page_depth=page_depth,
        has_filter=has_filter,
        error_type=error_type,
        payload_json=encode_payload(payload),
    )


@dataclass(frozen=True, slots=True)
class RuntimeObservationCounters:
    """Aggregate loss and writer counters, safe to inspect from any thread."""

    queue_full_drops: int = 0
    shutdown_grace_drops: int = 0
    busy_retries: int = 0
    permanent_failures: int = 0
    successful_writes: int = 0
    startup_failures: int = 0
    rejected_submissions: int = 0
    startup_drops: int = 0


@dataclass(frozen=True, slots=True)
class _PruneBatchResult:
    deleted: int
    cap_deleted: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class _PrunePlan:
    ids: tuple[int, ...]
    cap: bool
    has_more: bool


class RuntimeObservationSink:
    """Accept bounded observations without doing SQLite work in callbacks."""

    def __init__(
        self,
        database: Path | str | sqlite3.Connection,
        *,
        writer: SQLiteWriter,
        retention_ttl_seconds: int,
        policy: RuntimeObservationPolicy,
    ) -> None:
        positive_values = (
            retention_ttl_seconds,
            policy.prune_every_writes,
            policy.writer_busy_timeout_ms,
            policy.queue_capacity,
            policy.writer_startup_wait_seconds,
            policy.shutdown_drain_grace_seconds,
            policy.row_cap,
        )
        if any(value <= 0 for value in positive_values):
            raise ValueError("runtime observation sink limits must be positive")
        self._database_path(database)
        self._writer = writer
        self._retention_ttl_seconds = retention_ttl_seconds
        self._prune_every_writes = policy.prune_every_writes
        self._shutdown_drain_grace_seconds = policy.shutdown_drain_grace_seconds
        self._row_cap = policy.row_cap
        self._jobs: queue.Queue[_ObservationJob] = queue.Queue(maxsize=policy.queue_capacity)
        self._close_requested = threading.Event()
        self._state_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._last_log_at = 0.0
        self._last_logged_summary = self._summary_snapshot(RuntimeObservationCounters())
        self._accepting = True
        self._closed = False
        self._counters = RuntimeObservationCounters()
        self._prune_pending = False
        self._prune_now_ms: int | None = None
        self._update_ring: UpdateRingPort | None = None
        self._ring_counters: dict[str, int] = {}
        self._ring_failed = False
        self._flush_task = asyncio.create_task(self._flush_loop(), name="runtime-observation-flush")

    def attach_update_ring(self, ring: UpdateRingPort) -> None:
        """Share the existing flush owner with bounded notification staging."""
        self._update_ring = ring

    async def _bind_update_account(self, ring: UpdateRingPort, account_id: int, revision: int) -> None:
        generation, changed = await self._writer.run(partial(bind_verified_account, account_id=account_id))
        if changed:
            ring.reset("account_changed")
        if revision != ring.request_revision:
            return
        started = await self._writer.run(
            partial(begin_update_run, runtime_id=ring.runtime_id, expected_generation=generation)
        )
        if not started:
            raise RuntimeError("notification retention generation changed during bind")
        ring.complete_bind(account_id, revision, generation)

    async def _update_ring_lifecycle(self) -> bool:
        ring = self._update_ring
        if ring is None:
            return False
        try:
            if ring.completed_logout_serial < ring.logout_serial:
                serial = ring.logout_serial
                await self._writer.run(reset_updates)
                ring.completed_logout_serial = serial
                return ring.desired_account is not None or ring.completed_logout_serial < ring.logout_serial
            if ring.generation is None and ring.desired_account is not None:
                revision = ring.request_revision
                await self._bind_update_account(ring, ring.desired_account, revision)
                return revision != ring.request_revision or ring.completed_logout_serial < ring.logout_serial
        except Exception as exc:  # noqa: BLE001 - diagnostics do not control ingestion
            self._ring_failed = True
            logger.warning("telegram_update_lifecycle_failed error_type=%s", type(exc).__name__)
        return False

    async def _flush_updates(self) -> bool:
        ring = self._update_ring
        if ring is None or ring.generation is None:
            return False
        records = ring.peek_batch(max_count=32, max_bytes=4 * 1024 * 1024)
        counters = ring.counters()
        if not records and counters == self._ring_counters:
            return False
        try:
            accepted = await self._writer.run(
                partial(
                    write_update_batch,
                    records=records,
                    now_ms=time.time_ns() // 1_000_000,
                    counters=counters,
                    expected_generation=ring.generation,
                    runtime_id=ring.runtime_id,
                )
            )
        except asyncio.CancelledError:
            ring.release_batch()
            raise
        except Exception as exc:  # noqa: BLE001 - diagnostics must not stop ingestion
            ring.release_batch()
            self._ring_failed = True
            logger.warning("telegram_update_batch_failed error_type=%s", type(exc).__name__)
            return False
        if not accepted:
            ring.discard_batch(records)
            self._ring_failed = True
            return False
        self._ring_failed = False
        ring.ack_batch(records)
        self._ring_counters = counters
        return bool(records)

    @staticmethod
    def _database_path(database: Path | str | sqlite3.Connection) -> Path:
        if isinstance(database, sqlite3.Connection):
            rows = cast(list[tuple[object, ...]], database.execute("PRAGMA database_list").fetchall())
            main_path = next((str(row[2]) for row in rows if row[1] == "main"), "")
            if not main_path or main_path == ":memory:":
                raise ValueError("runtime observation sink requires a file-backed SQLite database")
            return Path(main_path)
        return Path(database)

    def record(  # noqa: PLR0913
        self,
        *,
        kind: str,
        dialog_id: int | None = None,
        operation_id: str | None = None,
        outcome: str | None = None,
        reason_code: str | None = None,
        duration_ms: float | None = None,
        tool_name: str | None = None,
        tool_capability: str | None = None,
        contract_version: int | None = None,
        result_count: int | None = None,
        has_cursor: bool | None = None,
        page_depth: int | None = None,
        has_filter: bool | None = None,
        error_type: str | None = None,
        payload: Mapping[str, object] | None = None,
        observed_at_ms: int | None = None,
    ) -> bool:
        """Enqueue one observation without waiting; return whether the queue accepted it."""
        job = _prepare_observation(
            kind=kind,
            dialog_id=dialog_id,
            operation_id=operation_id,
            outcome=outcome,
            reason_code=reason_code,
            duration_ms=duration_ms,
            tool_name=tool_name,
            tool_capability=tool_capability,
            contract_version=contract_version,
            result_count=result_count,
            has_cursor=has_cursor,
            page_depth=page_depth,
            has_filter=has_filter,
            error_type=error_type,
            payload=payload,
            observed_at_ms=observed_at_ms,
        )
        with self._state_lock:
            if self._closed or not self._accepting:
                self._increment("rejected_submissions")
                return False
            try:
                self._jobs.put_nowait(job)
            except queue.Full:
                self._increment("queue_full_drops")
                return False
        return True

    def close(self) -> None:
        """Stop admission immediately; async callers must await aclose to drain."""
        with self._state_lock:
            self._accepting = False
            self._close_requested.set()

    async def aclose(self) -> None:
        """Drain briefly, discard unsubmitted jobs, then settle accepted owner work.

        The grace bounds buffered work, not an operation already accepted by
        the shared owner: SQLite and OS stalls cannot safely be interrupted here.
        """
        if self._closed:
            return
        self.close()
        cancellation: asyncio.CancelledError | None = None
        try:
            _, pending = await asyncio.wait({self._flush_task}, timeout=self._shutdown_drain_grace_seconds)
        except asyncio.CancelledError as exc:
            cancellation = exc
            pending = {self._flush_task}
        if pending:
            self._drop_queued_jobs("shutdown_grace_drops")
        while not self._flush_task.done():
            try:
                await asyncio.shield(self._flush_task)
            except asyncio.CancelledError as exc:
                cancellation = exc
                self._drop_queued_jobs("shutdown_grace_drops")
        self._flush_task.result()
        await self._end_update_run()
        self._closed = True
        self._maybe_log_summary()
        if cancellation is not None:
            raise cancellation

    async def _end_update_run(self) -> None:
        ring = self._update_ring
        if ring is not None and ring.generation is not None and not self._ring_failed:
            try:
                await self._writer.run(
                    partial(end_update_run, runtime_id=ring.runtime_id, expected_generation=ring.generation)
                )
            except Exception as exc:  # noqa: BLE001 - diagnostics do not control shutdown
                logger.warning("telegram_update_close_failed error_type=%s", type(exc).__name__)

    @property
    def stats(self) -> RuntimeObservationCounters:
        with self._counter_lock:
            return self._counters

    @property
    def counters(self) -> RuntimeObservationCounters:
        return self.stats

    @property
    def queue_full_drops(self) -> int:
        return self.stats.queue_full_drops

    @property
    def shutdown_grace_drops(self) -> int:
        return self.stats.shutdown_grace_drops

    @property
    def busy_retries(self) -> int:
        return self.stats.busy_retries

    @property
    def permanent_failures(self) -> int:
        return self.stats.permanent_failures

    @property
    def startup_failures(self) -> int:
        return self.stats.startup_failures

    @property
    def rejected_submissions(self) -> int:
        return self.stats.rejected_submissions

    @property
    def startup_drops(self) -> int:
        return self.stats.startup_drops

    def _increment(self, name: str, amount: int = 1) -> None:
        with self._counter_lock:
            current = self._counters
            self._counters = RuntimeObservationCounters(
                queue_full_drops=current.queue_full_drops + amount * (name == "queue_full_drops"),
                shutdown_grace_drops=current.shutdown_grace_drops + amount * (name == "shutdown_grace_drops"),
                busy_retries=current.busy_retries + amount * (name == "busy_retries"),
                permanent_failures=current.permanent_failures + amount * (name == "permanent_failures"),
                successful_writes=current.successful_writes + amount * (name == "successful_writes"),
                startup_failures=current.startup_failures + amount * (name == "startup_failures"),
                rejected_submissions=current.rejected_submissions + amount * (name == "rejected_submissions"),
                startup_drops=current.startup_drops + amount * (name == "startup_drops"),
            )

    def _maybe_log_summary(self) -> None:
        now = time.monotonic()
        with self._log_lock:
            if now - self._last_log_at < 1.0:
                return
            counters = self.stats
            if not any(
                (
                    counters.queue_full_drops,
                    counters.shutdown_grace_drops,
                    counters.busy_retries,
                    counters.permanent_failures,
                    counters.startup_failures,
                    counters.rejected_submissions,
                    counters.startup_drops,
                )
            ):
                return
            summary = self._summary_snapshot(counters)
            if summary == self._last_logged_summary:
                return
            self._last_log_at = now
            self._last_logged_summary = summary
        level = (
            logging.WARNING
            if any(
                (
                    counters.queue_full_drops,
                    counters.shutdown_grace_drops,
                    counters.permanent_failures,
                    counters.startup_failures,
                    counters.rejected_submissions,
                    counters.startup_drops,
                )
            )
            else logging.DEBUG
        )
        logger.log(
            level,
            "runtime_observation_sink_summary queue_full_drops=%d shutdown_grace_drops=%d "
            "busy_retries=%d permanent_failures=%d startup_failures=%d rejected_submissions=%d startup_drops=%d",
            counters.queue_full_drops,
            counters.shutdown_grace_drops,
            counters.busy_retries,
            counters.permanent_failures,
            counters.startup_failures,
            counters.rejected_submissions,
            counters.startup_drops,
        )

    @staticmethod
    def _summary_snapshot(counters: RuntimeObservationCounters) -> tuple[int, ...]:
        return (
            counters.queue_full_drops,
            counters.shutdown_grace_drops,
            counters.busy_retries,
            counters.permanent_failures,
            counters.startup_failures,
            counters.rejected_submissions,
            counters.startup_drops,
        )

    def _drop_queued_jobs(self, counter_name: str = "startup_drops") -> None:
        dropped = 0
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break
            else:
                dropped += 1
                self._jobs.task_done()
        if dropped:
            self._increment(counter_name, dropped)

    async def _flush_loop(self) -> None:
        writes_since_prune = 0
        while True:
            jobs = self._take_flush_batch()
            if jobs:
                writes_since_prune = await self._flush_batch(jobs, writes_since_prune)
            lifecycle_pending = await self._update_ring_lifecycle()
            ring_written = await self._flush_updates()
            ring_active = ring_written or lifecycle_pending
            if self._flush_finished(ring_active):
                return
            if self._prune_pending and not self._close_requested.is_set():
                await self._run_prune_batch()
            self._maybe_log_summary()
            # Yield between bounded batches so core submissions reach the owner.
            await asyncio.sleep(0 if jobs or ring_active else _WRITER_POLL_SECONDS)

    def _flush_finished(self, ring_active: bool) -> bool:
        return self._close_requested.is_set() and self._jobs.empty() and not ring_active

    def _take_flush_batch(self) -> list[_ObservationJob]:
        jobs: list[_ObservationJob] = []
        while len(jobs) < _FLUSH_BATCH_SIZE:
            try:
                jobs.append(self._jobs.get_nowait())
            except queue.Empty:
                break
        return jobs

    async def _flush_batch(self, jobs: list[_ObservationJob], writes_since_prune: int) -> int:
        try:
            await self._writer.run(partial(self._write_batch, jobs=jobs))
        except Exception as exc:  # noqa: BLE001 - diagnostics must never stop archive work
            self._increment("permanent_failures", len(jobs))
            logger.warning("runtime_observation_batch_failed error_type=%s", type(exc).__name__)
        else:
            self._increment("successful_writes", len(jobs))
            writes_since_prune += len(jobs)
            if writes_since_prune >= self._prune_every_writes:
                writes_since_prune = 0
                self._prune_pending = True
        finally:
            for _ in jobs:
                self._jobs.task_done()
        return writes_since_prune

    async def _run_prune_batch(self) -> None:
        effective_now = self._prune_now_ms or int(time.time() * 1000)
        self._prune_now_ms = effective_now
        try:
            # Planning holds no writer reservation; deletion is a separate small transaction.
            plan = await self._writer.run(
                lambda conn: _plan_runtime_observations_batch(
                    conn,
                    ttl_seconds=self._retention_ttl_seconds,
                    row_cap=self._row_cap,
                    now_ms=effective_now,
                )
            )
            if self._close_requested.is_set():
                return
            if plan.ids:
                await self._writer.run(lambda conn: self._delete_prune_plan(conn, plan, effective_now))
        except Exception as exc:  # noqa: BLE001 - committed observations remain committed
            self._prune_pending = False
            self._prune_now_ms = None
            logger.warning("runtime_observation_prune_failed error_type=%s", type(exc).__name__)
        else:
            self._prune_pending = plan.has_more
            if not plan.has_more:
                self._prune_now_ms = None

    @staticmethod
    def _delete_prune_plan(conn: sqlite3.Connection, plan: _PrunePlan, now_ms: int) -> None:
        with write_transaction(conn):
            _apply_runtime_observations_plan(conn, plan, now_ms=now_ms)

    @staticmethod
    def _write_batch(conn: sqlite3.Connection, jobs: list[_ObservationJob]) -> None:
        with write_transaction(conn):
            for job in jobs:
                _insert_observation(conn, job)


def _recovery_payload(event: RecoveryObservation) -> dict[str, object]:
    payload: dict[str, object] = {"stage": event.stage.value, "event": event.event.value}
    for name, value in (
        ("action", event.action),
        ("policy_event", event.policy_event),
        ("phase", event.phase),
        ("cause", event.cause),
        ("command", event.command),
        ("reason", event.reason),
    ):
        if value is not None:
            payload[name] = value.value
    if event.snapshot is not None:
        payload["snapshot"] = asdict(event.snapshot)
    if event.attempts_total is not None:
        payload["attempts_total"] = event.attempts_total
    payload.update(_recovery_timing_payload(event))
    return payload


def _recovery_timing_payload(event: RecoveryObservation) -> dict[str, object]:
    payload: dict[str, object] = {}
    if event.failure_stage is not None and type(event.failure_stage) is int and event.failure_stage >= 0:
        payload["failure_stage"] = event.failure_stage
    payload.update(
        {
            name: value
            for name, value in (
                ("scheduled_due_utc", event.scheduled_due_utc),
                ("restriction_floor_utc", event.restriction_floor_utc),
                ("effective_eligible_utc", event.effective_eligible_utc),
            )
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 and math.isfinite(value)
        }
    )
    if event.eligible_reason in {"backoff", "prior_due", "floor", "tie"}:
        payload["eligible_reason"] = event.eligible_reason
    return payload


def _recovery_stream(event: RecoveryObservation) -> tuple[object, ...] | None:
    if event.stage == RecoveryStage.GUARD:
        return (RecoveryStage.GUARD,)
    if event.stage == RecoveryStage.DECISION or event.event in {
        RecoveryObservationEvent.MONITOR_EVALUATE_START,
        RecoveryObservationEvent.MONITOR_EVALUATE_RETURN,
        RecoveryObservationEvent.MONITOR_SLEEP_START,
        RecoveryObservationEvent.MONITOR_SLEEP_RETURN,
    }:
        return (event.stage, event.event, event.action, event.policy_event)
    return None


class RecoveryObservationAdapter:
    """Submit content-free recovery observations through the existing bounded sink."""

    def __init__(self, sink: RuntimeObservationSink, *, summary_interval_seconds: float) -> None:
        if summary_interval_seconds <= 0:
            raise ValueError("summary_interval_seconds must be positive")
        self._sink = sink
        self._interval = summary_interval_seconds
        self._last: dict[tuple[object, ...], tuple[str, float]] = {}
        self._lock = threading.Lock()

    def observe(self, event: RecoveryObservation) -> None:
        try:
            payload = _recovery_payload(event)
            semantic = encode_payload(payload)
            for name, value in (("episode_id", event.episode_id), ("grant_id", event.grant_id)):
                if value is not None and len(value) == _UUID_HEX_LENGTH and all(c in "0123456789abcdef" for c in value):
                    payload[name] = value
            self._submit(event, payload, semantic)
        except Exception:  # noqa: BLE001 - telemetry must never affect recovery
            logger.warning("recovery_observation_failed")

    def _submit(self, event: RecoveryObservation, payload: dict[str, object], semantic: str) -> None:
        key = _recovery_stream(event)
        now = time.monotonic()
        with self._lock:
            previous = self._last.get(key) if key is not None else None
            if previous is not None and previous[0] == semantic and now - previous[1] < self._interval:
                return
            accepted = self._sink.record(
                kind="telegram.recovery",
                observed_at_ms=event.observed_at_ms,
                duration_ms=event.elapsed_ms,
                payload=payload,
            )
            if key is not None and accepted:
                self._last[key] = (semantic, now)


def _plan_runtime_observations_batch(
    conn: sqlite3.Connection,
    *,
    ttl_seconds: int,
    row_cap: int,
    now_ms: int,
) -> _PrunePlan:
    """Select immutable ids without reserving SQLite's writer."""
    if ttl_seconds < 1 or row_cap < 1:
        raise ValueError("runtime event retention limits must be positive")
    cutoff_ms = now_ms - ttl_seconds * 1000
    ttl_rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT id FROM runtime_observations "
            "INDEXED BY idx_runtime_observations_time "
            "WHERE observed_at_ms < ? ORDER BY observed_at_ms, id LIMIT ?",
            (cutoff_ms, _PRUNE_BATCH_SIZE + 1),
        ).fetchall(),
    )
    if ttl_rows:
        return _PrunePlan(tuple(row[0] for row in ttl_rows[:_PRUNE_BATCH_SIZE]), False, True)

    cap_rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT id FROM runtime_observations ORDER BY id LIMIT ("
            "SELECT MAX(COUNT(*) - ?, 0) FROM ("
            "SELECT 1 FROM runtime_observations INDEXED BY idx_runtime_observations_time LIMIT ?"
            "))",
            (row_cap, row_cap + _PRUNE_BATCH_SIZE + 1),
        ).fetchall(),
    )
    return _PrunePlan(
        tuple(row[0] for row in cap_rows[:_PRUNE_BATCH_SIZE]),
        True,
        len(cap_rows) > _PRUNE_BATCH_SIZE,
    )


def initialize_runtime_observation_coverage(conn: sqlite3.Connection, *, now_ms: int) -> None:
    """Record the unknown historical retention boundary once in the caller's transaction."""
    if conn.execute("SELECT 1 FROM daemon_state WHERE key='runtime_observations_coverage_initialized'").fetchone():
        return
    conn.execute(
        "INSERT INTO daemon_state(key, value) SELECT 'runtime_observations_historical_unknown_through_ms', ? "
        "WHERE EXISTS (SELECT 1 FROM daemon_state WHERE key='runtime_observations_history_started_at_ms')",
        (str(now_ms),),
    )
    conn.execute("INSERT INTO daemon_state(key, value) VALUES ('runtime_observations_coverage_initialized', '1')")


def _apply_runtime_observations_plan(
    conn: sqlite3.Connection,
    plan: _PrunePlan,
    *,
    now_ms: int,
) -> _PruneBatchResult:
    """Apply exact planned ids in the caller-owned transaction."""
    if not plan.ids:
        return _PruneBatchResult(0, 0, plan.has_more)
    placeholders = ",".join("?" for _ in plan.ids)
    rows = cast(
        list[tuple[int]],
        conn.execute(
            f"DELETE FROM runtime_observations WHERE id IN ({placeholders}) RETURNING observed_at_ms",
            plan.ids,
        ).fetchall(),
    )
    deleted = len(rows)
    cap_deleted = deleted if plan.cap else 0
    if deleted:
        deleted_through = max(row[0] for row in rows)
        key = (
            "runtime_observations_cap_deleted_through_ms" if plan.cap else "runtime_observations_ttl_deleted_through_ms"
        )
        conn.execute(
            "INSERT INTO daemon_state(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=MAX(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))",
            (key, str(deleted_through)),
        )
    if cap_deleted:
        conn.execute(
            "INSERT OR REPLACE INTO daemon_state(key, value) VALUES ('runtime_observations_last_cap_truncation_ms', ?)",
            (str(now_ms),),
        )
    return _PruneBatchResult(deleted, cap_deleted, plan.has_more)


def _prune_runtime_observations_batch(
    conn: sqlite3.Connection,
    *,
    ttl_seconds: int,
    row_cap: int,
    now_ms: int,
) -> _PruneBatchResult:
    """Plan outside the lock, then apply one bounded deletion transaction."""
    plan = _plan_runtime_observations_batch(
        conn,
        ttl_seconds=ttl_seconds,
        row_cap=row_cap,
        now_ms=now_ms,
    )
    if not plan.ids:
        return _PruneBatchResult(0, 0, plan.has_more)
    with write_transaction(conn):
        return _apply_runtime_observations_plan(conn, plan, now_ms=now_ms)


def prune_runtime_observations(
    conn: sqlite3.Connection, *, ttl_seconds: int, row_cap: int = DEFAULT_ROW_CAP, now_ms: int | None = None
) -> int:
    """Prune by age and emergency cap; record the resulting coverage boundary."""
    if ttl_seconds < 1 or row_cap < 1:
        raise ValueError("runtime event retention limits must be positive")
    effective_now = int(time.time() * 1000) if now_ms is None else now_ms
    deleted = 0
    while True:
        plan = _plan_runtime_observations_batch(
            conn,
            ttl_seconds=ttl_seconds,
            row_cap=row_cap,
            now_ms=effective_now,
        )
        result = _apply_runtime_observations_plan(conn, plan, now_ms=effective_now)
        deleted += result.deleted
        if not result.has_more:
            return deleted


__all__ = [
    "ALLOWED_KINDS",
    "DEFAULT_ROW_CAP",
    "MAX_PAYLOAD_BYTES",
    "RUNTIME_INSTANCE_ID",
    "RecoveryObservationAdapter",
    "RuntimeObservationCounters",
    "RuntimeObservationPolicy",
    "RuntimeObservationSink",
    "encode_payload",
    "initialize_runtime_observation_coverage",
    "prune_runtime_observations",
    "record_runtime_observation",
    "tool_telemetry_identity",
]
