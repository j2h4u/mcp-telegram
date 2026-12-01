"""Task-local identity and narrow adapter contracts for Telegram demand."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol

from mcp_telegram.telegram_demand_progress import SliceOutcome, WorkRevision
from mcp_telegram.telegram_rpc_consumers import (
    DemandContract,
    DemandKind,
    ExecutionMode,
    RpcServiceClass,
    TelegramRpcSource,
    demand_contract,
)


class AcquisitionKind(StrEnum):
    """Telegram operation performed inside a root demand context."""

    ACCOUNT_SELF_PROFILE = "account_self_profile"
    ADMIN_LOG_PAGE = "admin_log_page"
    CONNECTION_BOOTSTRAP = "connection_bootstrap"
    DIALOG_TRAVERSAL = "dialog_traversal"
    ENTITY_LOOKUP = "entity_lookup"
    FORWARD_NAME_LOOKUP = "forward_name_lookup"
    FOLDER_SNAPSHOT = "folder_snapshot"
    CONTACT_CATALOGUE = "contact_catalogue"
    MESSAGE_HISTORY_PAGE = "message_history_page"
    PARTICIPANT_LOOKUP = "participant_lookup"
    MESSAGE_LOOKUP = "message_lookup"
    MESSAGE_SEARCH_PAGE = "message_search_page"
    REACTION_SNAPSHOT = "reaction_snapshot"
    READ_RECEIPT_SNAPSHOT = "read_receipt_snapshot"
    SCHEDULED_MESSAGES_SNAPSHOT = "scheduled_messages_snapshot"
    DRAFT_SNAPSHOT = "draft_snapshot"
    TOPIC_LOOKUP = "topic_lookup"
    TOPIC_SNAPSHOT = "topic_snapshot"
    UPDATE_DIFFERENCE = "update_difference"
    LINKED_CHAT_RESOLUTION = "linked_chat_resolution"


class DemandObservationHook(Protocol):
    """Narrow observer seam the durable coordinator may call after a slice."""

    def observe_demand(  # noqa: PLR0913 - this is the stable telemetry boundary
        self,
        *,
        outcome: str,
        demand_kind: DemandKind,
        acquisition_kind: AcquisitionKind | None = None,
        demand_units: int = 1,
        actual_attempts: int = 0,
        queue_age_seconds: float | None = None,
        freshness_debt_seconds: float | None = None,
        reason: str | None = None,
    ) -> None: ...


class DeltaGapFillObservationHook(Protocol):
    """Content-free per-slice evidence consumed by the bounded aggregator."""

    def observe_delta_gap_fill(self, metrics: Mapping[str, int], *, reason: str) -> None: ...


@dataclass(slots=True, eq=False, weakref_slot=True)
class RpcAttemptEvidence:
    """Dispatch accounting retained by one root across its explicit budgets."""

    actual_attempts: int = 0
    observation_id: str = field(default_factory=lambda: uuid.uuid4().hex, repr=False)
    draft_preflight_dispatched: bool = False
    draft_mutation_dispatched: bool = False
    draft_postflight_dispatched: bool = False
    scheduled_mutation_dispatched: bool = False
    folder_preflight_dispatched: bool = False
    folder_mutation_dispatched: bool = False
    folder_postflight_dispatched: bool = False
    note_target: int | None = None
    note_config_dispatched: bool = False
    note_preflight_dispatched: bool = False
    note_mutation_dispatched: bool = False
    note_postflight_dispatched: bool = False
    contact_target: int | None = None
    contact_preflight_dispatched: bool = False
    contact_mutation_dispatched: bool = False
    contact_postflight_dispatched: bool = False

    def record_dispatch(self) -> None:
        """Record one sender dispatch without changing transport behavior."""
        self.actual_attempts += 1


@dataclass(frozen=True, slots=True)
class DemandToken:
    """Opaque, process-local causal identity inherited by nested helpers."""

    kind: DemandKind
    source: TelegramRpcSource
    service_class: RpcServiceClass
    admission_deadline: float
    acquisition_kind: AcquisitionKind | None
    owner_task: asyncio.Task[object] | None
    attempt_evidence: RpcAttemptEvidence


@dataclass(frozen=True, slots=True)
class DemandStatus:
    """Authoritative durable-work readiness reported by a domain adapter."""

    release_at: float
    freshness_deadline: float | None = None
    selected: WorkRevision | None = None
    request_method: str | None = None

    def __post_init__(self) -> None:
        _validate_timestamp(self.release_at, "release_at")
        if self.freshness_deadline is not None:
            _validate_timestamp(self.freshness_deadline, "freshness_deadline")
        if self.selected is not None and not isinstance(self.selected, WorkRevision):
            raise TypeError("selected must be a WorkRevision")

    def is_ready(self, now: float) -> bool:
        """Return whether domain work may run at *now*."""
        _validate_timestamp(now, "now")
        return self.release_at <= now

    def overdue_seconds(self, now: float) -> float:
        """Return current freshness debt, or zero when no deadline is overdue."""
        _validate_timestamp(now, "now")
        if self.freshness_deadline is None:
            return 0.0
        return max(0.0, now - self.freshness_deadline)


class RpcAttemptBudgetExhaustedError(RuntimeError):
    """Raised before a send that would exceed a durable slice contract."""


class RpcReadTimeoutError(RuntimeError):
    """A verified durable read timed out and its exact wire owner was retired."""


@dataclass(slots=True)
class RpcAttemptAccounting:
    """One cumulative counter shared by all bindings of an exact revision."""

    limit: int
    attempts: int


@dataclass(frozen=True, slots=True)
class RpcRetryAuthorization:
    """One Gate-owned authorization horizon, shared by exact-revision bindings."""

    deadline: float


@dataclass(slots=True, init=False)
class RpcAttemptBudget:
    """Mutable, process-local accounting for actual RPC attempts in one slice."""

    _accounting: RpcAttemptAccounting
    selected: WorkRevision | None
    last_method: str | None
    excluded: frozenset[WorkRevision]
    _retry_candidate: object | None
    _read_budget_failure_method: str | None

    def __init__(
        self,
        limit: int,
        attempts: int = 0,
        selected: WorkRevision | None = None,
        last_method: str | None = None,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 0 <= attempts <= limit:
            raise ValueError("attempts must be an integer between zero and limit")
        self._accounting = RpcAttemptAccounting(limit, attempts)
        self.selected = selected
        self.last_method = last_method
        self.excluded = frozenset()
        self._retry_candidate = None
        self._read_budget_failure_method = None

    @property
    def limit(self) -> int:
        return self._accounting.limit

    @limit.setter
    def limit(self, value: int) -> None:
        self._accounting.limit = value

    @property
    def attempts(self) -> int:
        return self._accounting.attempts

    @attempts.setter
    def attempts(self, value: int) -> None:
        self._accounting.attempts = value

    @property
    def remaining(self) -> int:
        """Return how many actual attempts remain in this slice."""
        return self.limit - self.attempts

    @property
    def can_prepare_retry(self) -> bool:
        """A gate binding may permit preparation; it never permits a write."""
        return self._retry_candidate is not None

    @property
    def exhausted(self) -> bool:
        """Return whether another actual RPC attempt would exceed the slice."""
        return self.attempts >= self.limit

    @contextmanager
    def single_attempt_phase(self) -> Iterator[None]:
        """Limit this phase without replacing or replenishing the shared budget."""
        original = self.limit
        self.limit = min(original, self.attempts + 1)
        try:
            yield
        finally:
            self.limit = original

    def debit(self) -> None:
        """Charge one actual RPC attempt, failing before the bound is exceeded."""
        if self.exhausted:
            raise RpcAttemptBudgetExhaustedError("Telegram RPC attempt budget is exhausted")
        self.attempts += 1


class DurableDemandAdapter(Protocol):
    """Narrow view over durable state owned by one demand kind."""

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None: ...

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome: ...


class UnclassifiedTelegramDemandError(RuntimeError):
    """Raised when code reaches Telegram acquisition without root identity."""


class MissingTelegramDemandContextError(UnclassifiedTelegramDemandError):
    """Raised only when Telegram work has no task-local demand identity."""


_DEMAND_CONTEXT: ContextVar[DemandToken | None] = ContextVar("telegram_demand_context", default=None)


def _current_task() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _validate_timestamp(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative timestamp")


def resolve_admission_deadline(
    contract: DemandContract,
    caller_deadline: float | None,
    *,
    now: float,
) -> float:
    """Apply a caller deadline only when it tightens code-owned policy."""
    _validate_timestamp(now, "now")
    policy_deadline = now + contract.admission_timeout_seconds
    if caller_deadline is None:
        return policy_deadline
    _validate_timestamp(caller_deadline, "caller_deadline")
    if caller_deadline == 0:
        raise ValueError("caller_deadline must be a positive monotonic timestamp")
    return min(policy_deadline, float(caller_deadline))


def _validate_token(token: DemandToken) -> None:
    if not isinstance(token, DemandToken):
        raise TypeError("token must be a DemandToken")
    contract = demand_contract(token.kind)
    if token.source is not contract.source or token.service_class is not contract.service_class:
        raise ValueError("demand token conflicts with its registered root contract")
    if not isinstance(token.attempt_evidence, RpcAttemptEvidence):
        raise TypeError("demand token must carry RPC attempt evidence")


def create_demand_token(
    kind: DemandKind,
    *,
    deadline: float | None = None,
) -> DemandToken:
    """Create an uninstalled root token for explicit cycle transfer."""
    if not isinstance(kind, DemandKind):
        raise TypeError("kind must be a DemandKind")
    contract = demand_contract(kind)
    now = time.monotonic()
    if kind in {DemandKind.FOLDER_COMMAND, DemandKind.NOTE_COMMAND, DemandKind.CONTACT_COMMAND}:
        _validate_timestamp(now, "now")
        if deadline is not None:
            _validate_timestamp(deadline, "caller_deadline")
            if deadline == 0:
                raise ValueError("caller_deadline must be a positive monotonic timestamp")
        command_deadline = now + 25.0 if deadline is None else min(now + 25.0, deadline)
    else:
        command_deadline = resolve_admission_deadline(contract, deadline, now=now)
    return DemandToken(
        kind=kind,
        source=contract.source,
        service_class=contract.service_class,
        admission_deadline=command_deadline,
        acquisition_kind=None,
        owner_task=_current_task(),
        attempt_evidence=RpcAttemptEvidence(),
    )


@contextmanager
def demand_context(kind: DemandKind, *, deadline: float | None = None) -> Iterator[DemandToken]:
    """Install one registered root identity for caller- or protocol-owned work."""
    if _DEMAND_CONTEXT.get() is not None:
        raise RuntimeError("nested root demand is invalid; use acquisition_context for nested helpers")
    token = create_demand_token(kind, deadline=deadline)
    reset_token = _DEMAND_CONTEXT.set(token)
    try:
        yield token
    finally:
        _DEMAND_CONTEXT.reset(reset_token)


@contextmanager
def acquisition_context(kind: AcquisitionKind) -> Iterator[DemandToken]:
    """Refine only nested acquisition identity while preserving the root contract."""
    if not isinstance(kind, AcquisitionKind):
        raise TypeError("kind must be an AcquisitionKind")
    root = current_demand_token()
    nested = replace(root, acquisition_kind=kind)
    reset_token = _DEMAND_CONTEXT.set(nested)
    try:
        yield nested
    finally:
        _DEMAND_CONTEXT.reset(reset_token)


@contextmanager
def transferred_demand_context(token: DemandToken) -> Iterator[DemandToken]:
    """Explicitly transfer registered root identity into the current task."""
    _validate_token(token)
    active = _DEMAND_CONTEXT.get()
    if active is not None and active.owner_task is _current_task():
        raise RuntimeError("cannot transfer demand identity over an active root context")
    transferred = replace(token, owner_task=_current_task())
    reset_token = _DEMAND_CONTEXT.set(transferred)
    try:
        yield transferred
    finally:
        _DEMAND_CONTEXT.reset(reset_token)


def current_demand_token() -> DemandToken:
    """Return the current registered root token or fail closed."""
    token = _DEMAND_CONTEXT.get()
    if token is None:
        raise MissingTelegramDemandContextError("Telegram acquisition has no demand context")
    if token.owner_task is not None and token.owner_task is not _current_task():
        raise UnclassifiedTelegramDemandError(
            "detached Telegram work inherited another task's demand context; transfer it explicitly"
        )
    _validate_token(token)
    return token


@contextmanager
def durable_demand_context(kind: DemandKind) -> Iterator[DemandToken]:
    """Reuse the coordinator's exact invocation while supporting direct owner calls."""
    try:
        token = current_demand_token()
    except MissingTelegramDemandContextError:
        with demand_context(kind) as created:
            yield created
        return
    if token.kind is not kind:
        raise UnclassifiedTelegramDemandError("durable owner inherited an incompatible demand root")
    yield token


def require_execution_mode(expected: ExecutionMode) -> DemandToken:
    """Return current identity after verifying its code-owned execution mode."""
    if not isinstance(expected, ExecutionMode):
        raise TypeError("expected must be an ExecutionMode")
    token = current_demand_token()
    if demand_contract(token.kind).execution_mode is not expected:
        raise RuntimeError(f"{token.kind.value} is not registered for {expected.value} execution")
    return token
