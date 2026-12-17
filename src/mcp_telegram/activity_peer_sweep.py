"""Shared substrate for per-peer self-search sweeps and working-set enrollment.

This module provides:
  - SkipReason: structured per-call outcome with distinct ACCESS_SKIP vs
    HISTORY_FLOOR vs FLOOD_WAIT reasons (concern 3 fix).
  - SweepResult: dataclass carrying persisted, min/max_id,
    skip_reason, flood_wait_seconds, and a hit_floor property.
  - sweep_peer_once: FloodWait-neutral per-peer self-search primitive.
  - enroll_activity_dialog: shared enrollment helper (reused by schedulers
    and plan 05 daemon-api wiring).
  - run_working_set_enrollment_slice: restart-safe bounded replacement for
    coordinator-owned execution.
  - _load_dialog_state / _save_dialog_state: per-tier cursor helpers.

Broadcast-channel discussion links are read from the canonical fact owner.
Unknown facts advance the scan cursor while durable refresh demand runs; known
links missing from the activity projection are enrolled before the next scan.

No scheduling loops live here — those are plans 03 and 04.
"""

import logging
import math
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol, cast

from telethon.tl import types
from telethon.tl.types import TypeInputPeer
from telethon.utils import get_peer_id

from .activity_peer_resolve import resolve_input_peer, resolve_linked_chat_id
from .activity_substrate import ActivityClient, call_with_timeout
from .dialog_identity import ensure_dialog_identity_baseline, publish_dialog_identity, publish_supplied_identities
from .dialog_identity_contracts import DialogIdentityObservation
from .entity_profile.membership import MembershipSignalCounts
from .entity_profile.repository import bound_profile_account, observe_identity_deletions
from .flood import TelegramRpcThrottled, _raise_if_latched
from .hydration_queue import HydrationPriority
from .image_authorization import ScopeToken
from .linked_chat_fact import LinkedChatFact, LinkedChatState
from .message_contracts import ExtractedMessage
from .messages.sqlite_bundle import (
    ReceivedMessageScopeChangedError,
    insert_messages_with_fts,
    message_exists,
    message_range_complete,
)
from .messages.telegram_adapter import extract_dialog_id, extract_message_row
from .observation_order import allocate_observation_order
from .own_only import enroll_own_only_sync_dialog
from .retained_peer_identity import retain_observed_identity
from .sqlite_writer import SQLiteWriter
from .sync_transactions import require_write_transaction, write_transaction
from .telegram_access import ACCESS_LOST_ERRORS
from .telegram_demand import RpcAttemptBudgetExhaustedError, RpcReadTimeoutError
from .telegram_rpc_scheduler import RpcAdmissionClosedError, TelegramRpcMethodRecoveryPending, TelegramRpcSource
from .telethon_dialog import observe_referenced_dialog_identities, observe_response_dialog_identity

logger = logging.getLogger(__name__)

HOT_PAGE_HELD = "inconclusive_page"


def retained_activity_window_complete(conn: sqlite3.Connection, dialog_id: int, after: int, through: int) -> bool:
    """Check whether the canonical message store contains a complete activity interval."""
    return message_range_complete(conn, dialog_id, after, through)


def rearm_hot_head_from_new_message(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> bool:
    """Record new own evidence for an active head window, including a held one."""
    return (
        conn.execute(
            "UPDATE activity_dialog_state SET hot_last_error=NULL, hot_window_max_id=?, hot_window_had_new=1 "
            "WHERE dialog_id=? AND (hot_last_error IS NULL OR hot_last_error=?) "
            "AND hot_page_offset_id=0 AND ?>COALESCE(hot_window_max_id,0)",
            (message_id, dialog_id, HOT_PAGE_HELD, message_id),
        ).rowcount
        > 0
    )


@dataclass(frozen=True, slots=True)
class PeerSweepSearchPacing:
    success_s: float = 0.25


@dataclass(frozen=True, slots=True)
class PeerSweepPacing:
    search: PeerSweepSearchPacing = PeerSweepSearchPacing()


_PACING = PeerSweepPacing()


@dataclass(frozen=True, slots=True)
class WorkingSetEnrollmentSliceResult:
    """Durable outcome from one bounded working-set enrollment unit."""

    completed: bool = False
    flood_wait_seconds: int | None = None
    consumed: bool = False


# Thin dialogs row written alongside the own_only synced_dialogs insert so the
# peer becomes visible to list_dialogs / get_my_recent_activity. INSERT OR IGNORE
# is mandatory: it preserves any already-resolved/bootstrap/synced dialogs row and
# never downgrades name/type/needs_refresh. name/type/members/created stay NULL
# until DialogReconciler.run_light_pass (WHERE needs_refresh=1) fills
# them on its hourly cycle (Bug #1 lazy fix).
_INSERT_THIN_DIALOG_SQL = (
    "INSERT OR IGNORE INTO dialogs"
    " (dialog_id, needs_refresh, snapshot_at, archived, pinned,"
    " unread_mentions_count, unread_reactions_count)"
    " VALUES (?, 1, ?, 0, 0, 0, 0)"
)


# ---------------------------------------------------------------------------
# SkipReason: only HISTORY_FLOOR confirms the remote history floor.
# ---------------------------------------------------------------------------


class SkipReason(StrEnum):
    NONE = "none"
    ACCESS_SKIP = "access_skip"
    # resolve_input_peer returned None (transient cache/session miss or
    # access-loss), or a TimeoutError was caught. The caller MUST set a
    # per-tier *_next_retry_at and leave the peer re-selectable. A transient
    # resolve failure can NEVER permanently end ColdBackfill.
    HISTORY_FLOOR = "history_floor"
    # A genuinely empty batch was returned by a REACHABLE peer. Tier B may
    # set cold_status='complete' for this reason; local coverage is separate.
    FLOOD_WAIT = "flood_wait"
    # TelegramRpcThrottled surfaced. The caller owns the durable backoff write.
    INCONCLUSIVE = "inconclusive"


# ---------------------------------------------------------------------------
# SweepResult
# ---------------------------------------------------------------------------


@dataclass
class SweepResult:
    """Result of a single sweep_peer_once call."""

    persisted: int
    min_id: int | None  # min of batch — Tier-B downward cursor
    max_id: int | None  # max of batch — Tier-A high-water
    skip_reason: SkipReason = SkipReason.NONE
    flood_wait_seconds: int | None = None
    pages_fetched: int = field(default=0, compare=False)
    rpc_calls: int = field(default=0, compare=False)
    extracted: int = field(default=0, compare=False)
    genuinely_new: int = field(default=0, compare=False)
    genuinely_new_keys: frozenset[tuple[int, int]] = field(default=frozenset(), compare=False)
    completed: bool = field(default=False, compare=False)
    accepted: bool = field(default=True, compare=False)
    exhausted: bool = field(default=False, compare=False)
    continuation_safe: bool = field(default=True, compare=False)

    @property
    def hit_floor(self) -> bool:
        """True ONLY for HISTORY_FLOOR — never for access-skip or flood-wait.

        Tier B must use this property (not skip_reason equality) to guard
        the cold_status='complete' transition so a transient access-loss can
        never masquerade as history-floor completion (concern 3).
        """
        return self.skip_reason is SkipReason.HISTORY_FLOOR


@dataclass
class PeerSweepRequest:
    """Request context for a single per-peer self-search sweep."""

    client: ActivityClient
    conn: sqlite3.Connection
    dialog_id: int
    offset_id: int
    min_id: int
    limit: int
    timeout_s: float
    writer: SQLiteWriter = field(kw_only=True)
    hydration_priority: HydrationPriority = HydrationPriority.BACKFILL
    accept_page: Callable[[sqlite3.Connection], bool] | None = None
    profile_owner_account_id: int | None = None
    membership_observer: Callable[[MembershipSignalCounts], None] | None = None


_LEGACY_PEER_SWEEP_POSITIONAL_ARGS = 3


class _SweepMessageLike(Protocol):
    id: int
    peer_id: object | None


class _SweepResultLike(Protocol):
    messages: Sequence[_SweepMessageLike] | None


@dataclass(frozen=True, slots=True)
class _SearchOutcome:
    result: _SweepResultLike | None
    rpc_duration_s: float
    early_result: SweepResult | None = None


async def _resolve_peer_for_sweep(request: PeerSweepRequest) -> TypeInputPeer | SweepResult | None:
    """Resolve one peer while preserving the governed-RPC error boundary."""
    try:
        return await resolve_input_peer(request.client, request.dialog_id)
    except RpcAttemptBudgetExhaustedError, RpcReadTimeoutError:
        # A slice boundary is a continuation point, not an access failure.
        # Leave the owning tier's cursor/lease untouched so the next slice can
        # retry the same peer with a fresh budget.
        raise
    except RpcAdmissionClosedError:
        raise
    except TelegramRpcMethodRecoveryPending:
        raise
    except TelegramRpcThrottled as exc:
        _raise_if_latched(exc)
        logger.warning("sweep_peer_once_resolution_throttled dialog_id=%r", request.dialog_id)
        return _access_skip_result(rpc_calls=1)
    except Exception:
        logger.warning("sweep_peer_once_resolution_error dialog_id=%r", request.dialog_id, exc_info=True)
        return _access_skip_result(rpc_calls=1)


def _extract_sweep_messages(
    conn: sqlite3.Connection, request: PeerSweepRequest, batch: Sequence[_SweepMessageLike]
) -> tuple[list[ExtractedMessage], frozenset[tuple[int, int]]]:
    extracted: list[ExtractedMessage] = []
    seen_keys: set[tuple[int, int]] = set()
    for message in batch:
        dialog_id = extract_dialog_id(message)
        if dialog_id is None:
            continue
        extracted_message = extract_message_row(dialog_id, message)
        stored_message = getattr(extracted_message, "message", None)
        key = (
            int(getattr(stored_message, "dialog_id", dialog_id)),
            int(getattr(stored_message, "message_id", message.id)),
        )
        if key in seen_keys:
            continue
        seen_keys.add(key)
        extracted.append(extracted_message)

    genuinely_new_keys = {key for key in seen_keys if not message_exists(conn, *key)}
    return extracted, frozenset(genuinely_new_keys)


def _require_sweep_scope(conn: sqlite3.Connection, request: PeerSweepRequest, scope: ScopeToken) -> None:
    if bound_profile_account(conn) != scope.scope.account_id or not request.client.claim_image_scope(scope):
        raise ReceivedMessageScopeChangedError


def _publish_sweep_primary_identity(
    conn: sqlite3.Connection,
    identity: DialogIdentityObservation | None,
    revision: int,
    scope: ScopeToken,
    *,
    order: int,
) -> None:
    if identity is not None and publish_dialog_identity(conn, identity.dialog_id, identity, revision):
        retain_observed_identity(conn, scope.scope.account_id, identity, order)


def _extract_and_persist_sweep_messages(  # noqa: PLR0913, PLR0917 - atomic page and observation context
    conn: sqlite3.Connection,
    request: PeerSweepRequest,
    batch: Sequence[_SweepMessageLike],
    observation_order: int,
    identity: DialogIdentityObservation | None,
    identity_revision: int,
    membership_counts: list[MembershipSignalCounts],
    scope: ScopeToken,
    referenced: tuple[DialogIdentityObservation, ...],
) -> tuple[list[ExtractedMessage], frozenset[tuple[int, int]]] | SweepResult:
    """Return page rows or an explicit non-completion processing error."""
    try:
        with write_transaction(conn):
            _require_sweep_scope(conn, request, scope)
            publish_supplied_identities(
                conn, referenced, observation_order=observation_order, owner_account_id=scope.scope.account_id
            )
            if request.accept_page is not None and not request.accept_page(conn):
                _require_sweep_scope(conn, request, scope)
                return SweepResult(0, None, None, completed=False, accepted=False)
            identities = referenced + ((identity,) if identity is not None else ())
            observe_identity_deletions(conn, scope.scope.account_id, identities, observation_order)
            try:
                extracted, genuinely_new_keys = _extract_sweep_messages(conn, request, batch)
            except Exception:
                logger.warning("sweep_peer_once_extraction_error dialog_id=%r", request.dialog_id, exc_info=True)
                _require_sweep_scope(conn, request, scope)
                return _access_skip_result(rpc_calls=2, pages_fetched=1)
            if extracted:
                result = insert_messages_with_fts(
                    conn,
                    [replace(row, observation_order=observation_order) for row in extracted],
                    priority=request.hydration_priority,
                    profile_owner_account_id=request.profile_owner_account_id,
                )
                membership_counts.append(result.membership_counts)
            _publish_sweep_primary_identity(conn, identity, identity_revision, scope, order=observation_order)
            _require_sweep_scope(conn, request, scope)
    except ReceivedMessageScopeChangedError:
        return SweepResult(0, None, None, completed=False, accepted=False)
    except Exception:
        logger.warning("sweep_peer_once_persistence_error dialog_id=%r", request.dialog_id, exc_info=True)
        return _access_skip_result(rpc_calls=2, pages_fetched=1)
    return extracted, genuinely_new_keys


def _elapsed_s(started_at: float) -> float:
    return time.monotonic() - started_at


def _coerce_peer_sweep_request(*args: object, **kwargs: object) -> PeerSweepRequest:
    """Normalize legacy call shapes into a single request record."""
    if len(args) == 1 and isinstance(args[0], PeerSweepRequest) and not kwargs:
        return args[0]

    if len(args) == _LEGACY_PEER_SWEEP_POSITIONAL_ARGS:
        client, conn, dialog_id = cast(tuple[ActivityClient, sqlite3.Connection, int], args)
    else:
        client = cast(ActivityClient, kwargs.pop("client"))
        conn = cast(sqlite3.Connection, kwargs.pop("conn"))
        dialog_id = cast(int, kwargs.pop("dialog_id"))

    offset_id = cast(int, kwargs.pop("offset_id"))
    min_id = cast(int, kwargs.pop("min_id"))
    limit = cast(int, kwargs.pop("limit"))
    timeout_s = cast(float, kwargs.pop("timeout_s"))
    writer = cast(SQLiteWriter, kwargs.pop("writer"))
    hydration_priority = cast(
        HydrationPriority,
        kwargs.pop("hydration_priority", HydrationPriority.BACKFILL),
    )
    accept_page = cast(Callable[[sqlite3.Connection], bool] | None, kwargs.pop("accept_page", None))
    profile_owner_account_id = cast(int | None, kwargs.pop("profile_owner_account_id", None))
    membership_observer = cast(Callable[[MembershipSignalCounts], None] | None, kwargs.pop("membership_observer", None))
    if kwargs:
        raise TypeError(f"sweep_peer_once: unexpected keyword arguments {sorted(kwargs)!r}")

    return PeerSweepRequest(
        client=client,
        conn=conn,
        dialog_id=dialog_id,
        offset_id=offset_id,
        min_id=min_id,
        limit=limit,
        timeout_s=timeout_s,
        writer=writer,
        hydration_priority=hydration_priority,
        accept_page=accept_page,
        profile_owner_account_id=profile_owner_account_id,
        membership_observer=membership_observer,
    )


def _access_skip_result(*, rpc_calls: int = 0, pages_fetched: int = 0) -> SweepResult:
    return SweepResult(
        persisted=0,
        min_id=None,
        max_id=None,
        skip_reason=SkipReason.ACCESS_SKIP,
        rpc_calls=rpc_calls,
        pages_fetched=pages_fetched,
    )


def _flood_wait_result(seconds: int, *, rpc_calls: int = 0) -> SweepResult:
    return SweepResult(
        persisted=0,
        min_id=None,
        max_id=None,
        skip_reason=SkipReason.FLOOD_WAIT,
        flood_wait_seconds=seconds,
        rpc_calls=rpc_calls,
    )


async def _search_self_messages(request: PeerSweepRequest, peer: TypeInputPeer, *, rpc_calls: int) -> _SearchOutcome:
    from telethon.tl.functions.messages import SearchRequest
    from telethon.tl.types import InputMessagesFilterEmpty, InputPeerSelf

    search_started_at = time.monotonic()
    try:
        result = await call_with_timeout(
            request.client,
            SearchRequest(
                peer=peer,
                q="",
                filter=InputMessagesFilterEmpty(),
                from_id=InputPeerSelf(),
                offset_id=request.offset_id,
                add_offset=0,
                limit=request.limit,
                max_id=0,
                min_id=request.min_id,
                hash=0,
                min_date=None,
                max_date=None,
            ),
            timeout_s=request.timeout_s,
        )
    except RpcAdmissionClosedError:
        raise
    except TelegramRpcMethodRecoveryPending:
        raise
    except RpcAttemptBudgetExhaustedError, RpcReadTimeoutError:
        # Do not turn a local slice bound into ACCESS_SKIP.  The caller owns
        # durable continuation and will retry this page in the next slice.
        raise
    except TelegramRpcThrottled as exc:
        _raise_if_latched(exc)
        assert exc.retry_after_seconds is not None
        logger.warning(
            "sweep_peer_once_flood dialog_id=%r flood_wait_seconds=%s rpc_duration_s=%.3f",
            request.dialog_id,
            exc.retry_after_seconds,
            _elapsed_s(search_started_at),
        )
        return _SearchOutcome(
            result=None,
            rpc_duration_s=_elapsed_s(search_started_at),
            early_result=_flood_wait_result(exc.retry_after_seconds, rpc_calls=rpc_calls),
        )
    except TimeoutError:
        logger.warning(
            "sweep_peer_once_timeout dialog_id=%r offset_id=%r rpc_duration_s=%.3f",
            request.dialog_id,
            request.offset_id,
            _elapsed_s(search_started_at),
        )
        return _SearchOutcome(
            result=None,
            rpc_duration_s=_elapsed_s(search_started_at),
            early_result=_access_skip_result(rpc_calls=rpc_calls),
        )
    except ACCESS_LOST_ERRORS:
        return _SearchOutcome(
            result=None,
            rpc_duration_s=_elapsed_s(search_started_at),
            early_result=_access_skip_result(rpc_calls=rpc_calls),
        )
    except Exception:
        logger.warning(
            "sweep_peer_once_search_error dialog_id=%r offset_id=%r rpc_duration_s=%.3f",
            request.dialog_id,
            request.offset_id,
            _elapsed_s(search_started_at),
            exc_info=True,
        )
        return _SearchOutcome(
            result=None,
            rpc_duration_s=_elapsed_s(search_started_at),
            early_result=_access_skip_result(rpc_calls=rpc_calls),
        )

    return _SearchOutcome(result=cast(_SweepResultLike, result), rpc_duration_s=_elapsed_s(search_started_at))


# ---------------------------------------------------------------------------
# sweep_peer_once: FloodWait-neutral per-peer self-search primitive
# ---------------------------------------------------------------------------


async def sweep_peer_once(*args: object, **kwargs: object) -> SweepResult:
    """Search for self-authored messages in a single peer and persist them.

    Direction-agnostic: takes explicit offset_id + min_id, reports both
    min_id and max_id of the batch.
      - HotSweep (plan 03) reads max_id (forward/newest-side cursor).
      - ColdBackfill (plan 04) reads min_id (backward cursor).

    Finite throttling returns immediately with skip_reason=FLOOD_WAIT and
    flood_wait_seconds set — it does NOT sleep; the owning scheduler sets the
    per-tier *_next_retry_at. A latched throttle propagates to stop account-wide
    work and never creates per-tier retry state.

    TimeoutError (wedged RPC): treated as ACCESS_SKIP — a transient fault,
    not history-floor completion.
    """
    request = _coerce_peer_sweep_request(*args, **kwargs)
    scope = request.client.capture_image_scope()
    if scope is None:
        return SweepResult(0, None, None, completed=False, accepted=False)
    observed_at = int(time.time())

    # Step 1: entity-type-aware peer resolution from session
    rpc_calls = 1  # get_input_entity is a governed Telegram call attempt.
    resolved = await _resolve_peer_for_sweep(request)
    if isinstance(resolved, SweepResult):
        return resolved
    peer = resolved
    if peer is None:
        logger.debug("sweep_peer_once_access_skip dialog_id=%r reason=resolve_none", request.dialog_id)
        return _access_skip_result(rpc_calls=rpc_calls)

    # Step 2: issue per-peer self-search with concrete peer (not InputPeerEmpty)
    observation = await request.writer.run(
        lambda db: (
            _prepare_sweep_observation(db, request.dialog_id)
            if request.accept_page is None or request.accept_page(db)
            else None
        )
    )
    if observation is None:
        return SweepResult(0, None, None, completed=False, accepted=False)
    identity_revision, observation_order = observation
    rpc_calls += 1  # SearchRequest is a governed Telegram call attempt.
    search = await _search_self_messages(request, peer, rpc_calls=rpc_calls)
    if search.early_result is not None:
        return search.early_result

    return await _persist_searched_page(
        request, search, observation_order, identity_revision, rpc_calls, scope, observed_at
    )


def _referenced_sweep_identities(
    response: object, batch: Sequence[_SweepMessageLike], dialog_id: int, observed_at: int
) -> tuple[DialogIdentityObservation, ...]:
    peers = (getattr(getattr(message, "fwd_from", None), "from_id", None) for message in batch)
    referenced_ids = {
        int(get_peer_id(peer))
        for peer in peers
        if isinstance(peer, (types.PeerUser, types.PeerChat, types.PeerChannel))
    }
    referenced_ids.discard(dialog_id)
    entities = (
        *cast(Sequence[object], getattr(response, "users", ()) or ()),
        *cast(Sequence[object], getattr(response, "chats", ()) or ()),
    )
    return observe_referenced_dialog_identities(entities, referenced_ids, source="profile", observed_at=observed_at)


def _notify_sweep_membership(request: PeerSweepRequest, counts_list: list[MembershipSignalCounts]) -> None:
    if request.membership_observer is None:
        return
    for counts in counts_list:
        try:
            request.membership_observer(counts)
        except Exception:  # noqa: BLE001
            logger.debug("membership_observer_failed")


def _empty_search_page_is_complete(response: object) -> bool:
    return getattr(response, "count", None) == 0 and not getattr(response, "inexact", False)


def _classify_search_page(response: _SweepResultLike | None) -> tuple[list[_SweepMessageLike], bool] | None:
    if isinstance(response, types.messages.MessagesNotModified):
        return None
    raw_batch = list(cast(_SweepResultLike, response).messages or [])
    batch = [message for message in raw_batch if not isinstance(message, types.MessageEmpty)]
    complete = isinstance(response, types.messages.Messages) and len(batch) == len(raw_batch)
    if not raw_batch and _empty_search_page_is_complete(response):
        complete = True
    return (batch, complete) if batch or complete else None


async def _persist_searched_page(  # noqa: PLR0913, PLR0917 - page observation context
    request: PeerSweepRequest,
    search: _SearchOutcome,
    observation_order: int,
    identity_revision: int,
    rpc_calls: int,
    scope: ScopeToken,
    observed_at: int,
) -> SweepResult:
    """Commit the searched page and report committed membership signals."""
    rpc_duration_s = search.rpc_duration_s
    classified = _classify_search_page(search.result)
    if classified is None:
        logger.info(
            "activity_search_page_inconclusive response_type=%s raw_count=%d",
            type(search.result).__name__,
            len(getattr(search.result, "messages", None) or ()),
        )
        return SweepResult(0, None, None, skip_reason=SkipReason.INCONCLUSIVE, rpc_calls=rpc_calls)
    batch, complete = classified
    identity = observe_response_dialog_identity(
        search.result, request.dialog_id, source="profile", observed_at=observed_at
    )
    referenced = _referenced_sweep_identities(search.result, batch, request.dialog_id, observed_at)
    membership_counts: list[MembershipSignalCounts] = []
    page_rows = await request.writer.run(
        lambda db: _extract_and_persist_sweep_messages(
            db, request, batch, observation_order, identity, identity_revision, membership_counts, scope, referenced
        )
    )
    if not isinstance(page_rows, SweepResult):
        _notify_sweep_membership(request, membership_counts)
    if isinstance(page_rows, SweepResult):
        return page_rows
    extracted, genuinely_new_keys = page_rows
    result = _sweep_page_result(request, batch, extracted, genuinely_new_keys, rpc_duration_s, rpc_calls, complete)
    result.continuation_safe = len(batch) == len(cast(_SweepResultLike, search.result).messages or [])
    return result


def _sweep_page_result(  # noqa: PLR0913, PLR0917 - page outcome context
    request: PeerSweepRequest,
    batch: Sequence[_SweepMessageLike],
    extracted: list[ExtractedMessage],
    genuinely_new_keys: frozenset[tuple[int, int]],
    rpc_duration_s: float,
    rpc_calls: int,
    complete: bool,
) -> SweepResult:
    """Describe the persisted page, distinguishing a reachable history floor."""
    # Step 5: genuinely empty batch from a reachable peer → history floor
    if not batch:
        logger.debug(
            "sweep_peer_once_done dialog_id=%r outcome=%s fetched=%d persisted=%d rpc_duration_s=%.3f pacing_s=%.3f",
            request.dialog_id,
            SkipReason.HISTORY_FLOOR,
            0,
            0,
            rpc_duration_s,
            _PACING.search.success_s,
        )
        return SweepResult(
            persisted=0,
            min_id=None,
            max_id=None,
            skip_reason=SkipReason.HISTORY_FLOOR,
            pages_fetched=1,
            rpc_calls=rpc_calls,
            completed=True,
        )

    genuinely_new = len(genuinely_new_keys)

    persisted = len(extracted)

    msg_ids = [m.id for m in batch]
    logger.debug(
        "sweep_peer_once_done dialog_id=%r outcome=%s fetched=%d persisted=%d rpc_duration_s=%.3f pacing_s=%.3f",
        request.dialog_id,
        SkipReason.NONE,
        len(msg_ids),
        persisted,
        rpc_duration_s,
        _PACING.search.success_s,
    )
    return SweepResult(
        persisted=persisted,
        min_id=min(msg_ids) if msg_ids else None,
        max_id=max(msg_ids) if msg_ids else None,
        skip_reason=SkipReason.NONE,
        pages_fetched=1,
        rpc_calls=rpc_calls,
        extracted=len(extracted),
        genuinely_new=genuinely_new,
        genuinely_new_keys=genuinely_new_keys,
        completed=True,
        exhausted=complete and len(batch) < request.limit,
    )


# ---------------------------------------------------------------------------
# Shared enrollment helper used by the bounded enrollment slice and API wiring.
# ---------------------------------------------------------------------------


def _prepare_sweep_observation(conn: sqlite3.Connection, dialog_id: int) -> tuple[int, int]:
    with write_transaction(conn):
        identity_revision = ensure_dialog_identity_baseline(conn, dialog_id)
        return identity_revision, allocate_observation_order(conn)


def enroll_activity_dialog(
    conn: sqlite3.Connection,
    dialog_id: int,
    source: str,
    *,
    last_activity_at: int | None = None,
) -> None:
    """Upsert a single peer into activity_dialog_state and synced_dialogs.

    ON CONFLICT clause refreshes source/updated_at/last_activity_at.
    It does NOT touch hot_cursor, hot_next_retry_at, cold_offset_id,
    cold_status, or cold_next_retry_at — per-tier cursor/retry state is
    owned solely by the schedulers (concern 5 isolation).

    synced_dialogs enrollment uses INSERT OR IGNORE so an existing
    higher-status row (e.g. 'active'/'synced') is NEVER downgraded.
    """
    with write_transaction(conn):
        _enroll_activity_dialog_in_transaction(conn, dialog_id, source, last_activity_at=last_activity_at)


def _enroll_activity_dialog_in_transaction(
    conn: sqlite3.Connection,
    dialog_id: int,
    source: str,
    *,
    last_activity_at: int | None = None,
) -> None:
    require_write_transaction(conn)
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO activity_dialog_state
            (dialog_id, source, last_activity_at, cold_status, created_at, updated_at)
        VALUES (?, ?, ?, 'pending', ?, ?)
        ON CONFLICT(dialog_id) DO UPDATE SET
            -- Provenance precedence: a peer enrolled as a direct 'supergroup'
            -- membership must NOT be downgraded to 'linked_chat' by a later
            -- trace-driven enrollment (the same peer can be both a direct
            -- supergroup AND a channel's linked discussion group). 'supergroup'
            -- is sticky; any other existing source is refreshed normally.
            source           = CASE
                                   WHEN activity_dialog_state.source = 'supergroup'
                                   THEN activity_dialog_state.source
                                   ELSE excluded.source
                               END,
            updated_at       = excluded.updated_at,
            last_activity_at = COALESCE(excluded.last_activity_at,
                                        activity_dialog_state.last_activity_at)
        """,
        (dialog_id, source, last_activity_at, now, now),
    )
    enroll_own_only_sync_dialog(conn, dialog_id)
    conn.execute(_INSERT_THIN_DIALOG_SQL, (dialog_id, now))


# ---------------------------------------------------------------------------
# Cursor helpers over activity_dialog_state
# ---------------------------------------------------------------------------

_DIALOG_STATE_COLUMNS = frozenset(
    {
        "hot_cursor",
        "hot_last_sync_at",
        "hot_next_retry_at",
        "hot_next_due_at",
        "hot_empty_streak",
        "hot_last_error",
        "cold_offset_id",
        "cold_status",
        "cold_next_retry_at",
        "cold_last_error",
    }
)


_DialogStateRow = tuple[
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    str | None,
    int | None,
    str | None,
    int | None,
    int | None,
]


def _load_dialog_state(conn: sqlite3.Connection, dialog_id: int) -> dict[str, int | str | None]:
    """Return the per-tier cursor/retry fields for a peer, or {} if absent."""
    row = cast(
        _DialogStateRow | None,
        conn.execute(
            """
            SELECT hot_cursor, hot_last_sync_at, hot_next_retry_at, hot_last_error,
               hot_next_due_at, hot_empty_streak,
               cold_offset_id, cold_status, cold_next_retry_at, cold_last_error
        FROM activity_dialog_state
        WHERE dialog_id = ?
        """,
            (dialog_id,),
        ).fetchone(),
    )
    if row is None:
        return {}
    keys = [
        "hot_cursor",
        "hot_last_sync_at",
        "hot_next_retry_at",
        "hot_last_error",
        "hot_next_due_at",
        "hot_empty_streak",
        "cold_offset_id",
        "cold_status",
        "cold_next_retry_at",
        "cold_last_error",
    ]
    return dict(zip(keys, row, strict=True))


def _save_dialog_state(
    conn: sqlite3.Connection,
    dialog_id: int,
    **fields: object,
) -> None:
    """Update whitelisted per-tier cursor/retry fields for a peer.

    Only fields listed in _DIALOG_STATE_COLUMNS are accepted; unknown
    field names raise ValueError to prevent silent schema drift.
    """
    unknown = set(fields) - _DIALOG_STATE_COLUMNS
    if unknown:
        raise ValueError(f"_save_dialog_state: unknown fields {unknown!r}")
    if not fields:
        return
    set_clause = ", ".join(f"{col} = ?" for col in fields)
    values = list(fields.values())
    values.append(int(time.time()))
    values.append(dialog_id)
    with write_transaction(conn):
        conn.execute(
            f"UPDATE activity_dialog_state SET {set_clause}, updated_at = ? WHERE dialog_id = ?",
            values,
        )


# ---------------------------------------------------------------------------
# Working-set builder
# ---------------------------------------------------------------------------


_ENROLLMENT_PHASE_KEY = "activity_working_set_phase"
_ENROLLMENT_CURSOR_KEY = "activity_working_set_cursor"
_ENROLLMENT_COMPLETED_AT_KEY = "activity_working_set_completed_at"
# Stable storage key for the next continuation attempt.  The persisted spelling
# is retained for databases created before the demand coordinator cutover.
_ENROLLMENT_NEXT_ATTEMPT_AT_KEY = "activity_working_set_retry_at"
_ENROLLMENT_SUPERGROUPS = "supergroups"
_ENROLLMENT_CHANNELS = "channels"


def _load_working_set_enrollment_state(conn: sqlite3.Connection) -> dict[str, str | None]:
    keys = (
        _ENROLLMENT_PHASE_KEY,
        _ENROLLMENT_CURSOR_KEY,
        _ENROLLMENT_COMPLETED_AT_KEY,
        _ENROLLMENT_NEXT_ATTEMPT_AT_KEY,
    )
    placeholders = ", ".join("?" for _ in keys)
    rows = cast(
        list[tuple[str, str | None]],
        conn.execute(
            f"SELECT key, value FROM activity_sync_state WHERE key IN ({placeholders})",
            keys,
        ).fetchall(),
    )
    return dict(rows)


def _validate_working_set_enrollment_timing(now: float, cadence_s: float) -> None:
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now) or now < 0:
        raise ValueError("now must be a finite non-negative timestamp")
    if (
        isinstance(cadence_s, bool)
        or not isinstance(cadence_s, (int, float))
        or not math.isfinite(cadence_s)
        or cadence_s <= 0
    ):
        raise ValueError("cadence_s must be finite and positive")


def _has_working_set_enrollment_candidate(conn: sqlite3.Connection) -> bool:
    candidate = cast(
        tuple[int] | None,
        conn.execute("SELECT 1 FROM dialogs WHERE type IN ('supergroup', 'channel') LIMIT 1").fetchone(),
    )
    return candidate is not None


def _next_linked_chat_projection_lag(conn: sqlite3.Connection) -> tuple[int, int, int | None] | None:
    return cast(
        tuple[int, int, int | None] | None,
        conn.execute(
            "SELECT channel.dialog_id, channel.linked_chat_id, channel.last_message_at "
            "FROM dialogs AS channel "
            "WHERE channel.type='channel' AND channel.linked_chat_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM activity_dialog_state AS activity "
            "WHERE activity.dialog_id=channel.linked_chat_id) "
            "ORDER BY channel.dialog_id LIMIT 1"
        ).fetchone(),
    )


def working_set_enrollment_release_at(
    conn: sqlite3.Connection,
    *,
    now: float,
    cadence_s: float,
) -> float | None:
    """Return the restart-safe release for the next enrollment unit."""
    _validate_working_set_enrollment_timing(now, cadence_s)
    if _next_linked_chat_projection_lag(conn) is not None:
        return 0.0
    state = _load_working_set_enrollment_state(conn)
    if state.get(_ENROLLMENT_PHASE_KEY) is not None:
        return float(int(state.get(_ENROLLMENT_NEXT_ATTEMPT_AT_KEY) or 0))
    completed_at = int(state.get(_ENROLLMENT_COMPLETED_AT_KEY) or 0)
    if completed_at == 0 and not _has_working_set_enrollment_candidate(conn):
        return None
    return 0.0 if completed_at == 0 else float(completed_at) + float(cadence_s)


def _start_working_set_enrollment(conn: sqlite3.Connection) -> str:
    require_write_transaction(conn)
    conn.execute(
        "INSERT OR REPLACE INTO activity_sync_state (key, value) VALUES (?, ?)",
        (_ENROLLMENT_PHASE_KEY, _ENROLLMENT_SUPERGROUPS),
    )
    conn.execute(
        "DELETE FROM activity_sync_state WHERE key IN (?, ?)",
        (_ENROLLMENT_CURSOR_KEY, _ENROLLMENT_NEXT_ATTEMPT_AT_KEY),
    )
    return _ENROLLMENT_SUPERGROUPS


def _write_working_set_enrollment_position(
    conn: sqlite3.Connection,
    *,
    phase: str,
    cursor: int | None,
    retry_at: int | None = None,
) -> None:
    """Write enrollment state without acquiring or committing a transaction."""
    require_write_transaction(conn)
    conn.execute(
        "INSERT OR REPLACE INTO activity_sync_state (key, value) VALUES (?, ?)",
        (_ENROLLMENT_PHASE_KEY, phase),
    )
    if cursor is None:
        conn.execute("DELETE FROM activity_sync_state WHERE key = ?", (_ENROLLMENT_CURSOR_KEY,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state (key, value) VALUES (?, ?)",
            (_ENROLLMENT_CURSOR_KEY, str(cursor)),
        )
    if retry_at is None:
        conn.execute("DELETE FROM activity_sync_state WHERE key = ?", (_ENROLLMENT_NEXT_ATTEMPT_AT_KEY,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state (key, value) VALUES (?, ?)",
            (_ENROLLMENT_NEXT_ATTEMPT_AT_KEY, str(retry_at)),
        )


def _finish_working_set_enrollment(conn: sqlite3.Connection, *, completed_at: int) -> None:
    with write_transaction(conn):
        conn.execute(
            "DELETE FROM activity_sync_state WHERE key IN (?, ?, ?)",
            (_ENROLLMENT_PHASE_KEY, _ENROLLMENT_CURSOR_KEY, _ENROLLMENT_NEXT_ATTEMPT_AT_KEY),
        )
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state (key, value) VALUES (?, ?)",
            (_ENROLLMENT_COMPLETED_AT_KEY, str(completed_at)),
        )


def _next_enrollment_dialog(
    conn: sqlite3.Connection,
    *,
    dialog_type: str,
    cursor: int | None,
) -> tuple[int, int | None] | None:
    return cast(
        tuple[int, int | None] | None,
        conn.execute(
            "SELECT dialog_id, last_message_at FROM dialogs "
            "WHERE type = ? AND (? IS NULL OR dialog_id > ?) "
            "ORDER BY dialog_id LIMIT 1",
            (dialog_type, cursor, cursor),
        ).fetchone(),
    )


@dataclass(frozen=True, slots=True)
class _WorkingSetEnrollmentPosition:
    phase: str
    cursor: int | None


@dataclass(frozen=True, slots=True)
class _ChannelEnrollmentRequest:
    client: ActivityClient
    conn: sqlite3.Connection
    source: TelegramRpcSource
    timeout_s: float
    now: int
    cursor: int | None
    writer: SQLiteWriter = field(kw_only=True)


def _load_or_start_working_set_enrollment(conn: sqlite3.Connection) -> _WorkingSetEnrollmentPosition:
    with write_transaction(conn):
        state = _load_working_set_enrollment_state(conn)
        phase = state.get(_ENROLLMENT_PHASE_KEY)
        if phase is None:
            return _WorkingSetEnrollmentPosition(_start_working_set_enrollment(conn), None)
        cursor_value = state.get(_ENROLLMENT_CURSOR_KEY)
        cursor = int(cursor_value) if cursor_value is not None else None
        return _WorkingSetEnrollmentPosition(phase, cursor)


def _enroll_supergroup_slice(
    conn: sqlite3.Connection,
    position: _WorkingSetEnrollmentPosition,
) -> WorkingSetEnrollmentSliceResult | None:
    with write_transaction(conn):
        row = _next_enrollment_dialog(conn, dialog_type="supergroup", cursor=position.cursor)
        if row is None:
            _write_working_set_enrollment_position(conn, phase=_ENROLLMENT_CHANNELS, cursor=None)
            return None
        dialog_id, last_activity_at = row
        _enroll_activity_dialog_in_transaction(conn, dialog_id, "supergroup", last_activity_at=last_activity_at)
        _write_working_set_enrollment_position(
            conn,
            phase=_ENROLLMENT_SUPERGROUPS,
            cursor=dialog_id,
        )
        return WorkingSetEnrollmentSliceResult(consumed=True)


async def _enroll_channel_slice(
    request: _ChannelEnrollmentRequest,
) -> WorkingSetEnrollmentSliceResult:
    row = await request.writer.run(lambda db: _next_enrollment_dialog(db, dialog_type="channel", cursor=request.cursor))
    if row is None:
        await request.writer.run(lambda db: _finish_working_set_enrollment(db, completed_at=request.now))
        return WorkingSetEnrollmentSliceResult(completed=True, consumed=True)

    channel_id, last_activity_at = row
    resolution = await resolve_linked_chat_id(
        request.client,
        request.conn,
        channel_id,
        timeout_s=request.timeout_s,
        writer=request.writer,
    )
    return await request.writer.run(lambda db: _commit_channel_enrollment(db, channel_id, last_activity_at, resolution))


def _commit_channel_enrollment(
    conn: sqlite3.Connection, channel_id: int, last_activity_at: int | None, resolution: LinkedChatFact
) -> WorkingSetEnrollmentSliceResult:
    with write_transaction(conn):
        if resolution.state is LinkedChatState.UNKNOWN:
            _write_working_set_enrollment_position(
                conn,
                phase=_ENROLLMENT_CHANNELS,
                cursor=channel_id,
            )
            return WorkingSetEnrollmentSliceResult(consumed=True)
        if resolution.state is LinkedChatState.KNOWN_LINK:
            assert resolution.linked_chat_id is not None
            _write_working_set_enrollment_position(
                conn,
                phase=_ENROLLMENT_CHANNELS,
                cursor=channel_id,
            )
            _enroll_activity_dialog_in_transaction(
                conn,
                resolution.linked_chat_id,
                "linked_chat",
                last_activity_at=last_activity_at,
            )
        else:
            _write_working_set_enrollment_position(
                conn,
                phase=_ENROLLMENT_CHANNELS,
                cursor=channel_id,
            )
        return WorkingSetEnrollmentSliceResult(consumed=True)


async def run_working_set_enrollment_slice(  # noqa: PLR0913 - explicit bounded slice dependencies
    client: ActivityClient,
    conn: sqlite3.Connection,
    *,
    source: TelegramRpcSource,
    cadence_s: float,
    timeout_s: float,
    writer: SQLiteWriter,
    now: int | None = None,
) -> WorkingSetEnrollmentSliceResult:
    """Enroll one dialog candidate while durably retaining scan continuation."""
    at = int(time.time() if now is None else now)
    preparation = await writer.run(lambda db: _prepare_working_set_enrollment(db, at=at, cadence_s=cadence_s))
    if isinstance(preparation, WorkingSetEnrollmentSliceResult):
        return preparation
    position = preparation
    return await _enroll_channel_slice(
        _ChannelEnrollmentRequest(
            client=client,
            conn=conn,
            source=source,
            timeout_s=timeout_s,
            now=at,
            cursor=position.cursor,
            writer=writer,
        )
    )


def _prepare_working_set_enrollment(
    conn: sqlite3.Connection, *, at: int, cadence_s: float
) -> WorkingSetEnrollmentSliceResult | _WorkingSetEnrollmentPosition:
    release_at = working_set_enrollment_release_at(conn, now=float(at), cadence_s=cadence_s)
    if release_at is None or release_at > at:
        return WorkingSetEnrollmentSliceResult()

    linked_chat_lag = _next_linked_chat_projection_lag(conn)
    if linked_chat_lag is not None:
        _channel_id, linked_chat_id, last_activity_at = linked_chat_lag
        enroll_activity_dialog(conn, linked_chat_id, "linked_chat", last_activity_at=last_activity_at)
        return WorkingSetEnrollmentSliceResult(consumed=True)

    position = _load_or_start_working_set_enrollment(conn)
    if position.phase == _ENROLLMENT_SUPERGROUPS:
        result = _enroll_supergroup_slice(conn, position)
        if result is not None:
            return result
        position = _WorkingSetEnrollmentPosition(_ENROLLMENT_CHANNELS, None)
    if position.phase != _ENROLLMENT_CHANNELS:
        raise RuntimeError(f"unknown working-set enrollment phase {position.phase!r}")
    return position
