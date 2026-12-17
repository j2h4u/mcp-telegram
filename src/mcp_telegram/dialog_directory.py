"""The single owner of account-wide dialog-directory acquisition and publication."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Protocol, cast

from telethon.tl import types  # type: ignore[import-untyped]
from telethon.tl.types import (  # type: ignore[import-untyped]
    InputPeerChannel,
    InputPeerChat,
    InputPeerSelf,
    InputPeerUser,
)

from .access_lifecycle import not_access_lost_sql
from .demand_wiring import DemandOfferSink, offer_durable_demand
from .dialog_directory_tl import (
    DialogCursor,
    RawDialogFact,
    RawDialogPage,
    get_dialogs_request,
    get_pinned_dialogs_request,
    normalize_dialogs_response,
    normalize_pinned_dialogs_response,
)
from .dialog_fact_observations import claim_dialog_fact
from .dialog_identity import capture_identity_baseline, publish_dialog_identity
from .dialog_identity_contracts import IDENTITY_OMITTED, DialogIdentityObservation
from .dialog_pin_observations import claim_pin_snapshot, ordered_pin_overlay
from .entity_profile.repository import bound_profile_account, observe_identity_deletions, request_profile_directory_pass
from .flood import TelegramRpcThrottled
from .folders.sqlite_repository import SQLiteFolderSnapshotRepository
from .image_authorization import ScopeToken
from .messages.sqlite_bundle import ReceivedMessageScopeChangedError, persist_received_messages
from .messages.telegram_adapter import extract_received_messages
from .models import DialogType
from .observation_order import allocate_observation_order
from .reactions.contracts import ReactionAggregateSource, ReactionObservationBoundary
from .reactions.persistence import allocate_observation_boundary
from .read_state import apply_read_cursor
from .retained_peer_identity import retain_observed_identity
from .scheduled_state import apply_scheduled_permission
from .sqlite_writer import SQLiteWriter
from .sync_db import open_sync_db_reader
from .sync_transactions import require_write_transaction, write_transaction
from .telegram_demand import (
    AcquisitionKind,
    DemandStatus,
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    RpcReadTimeoutError,
    acquisition_context,
    durable_demand_context,
)
from .telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from .telegram_rpc_consumers import DemandKind, demand_freshness_seconds
from .telegram_rpc_scheduler import (
    RpcAdmissionClosedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcSource,
    rpc_attempt_budget,
    rpc_scope,
)
from .telethon_dialog import DialogDates, extract_dialog_dates, observe_dialog_identity
from .unread_state import apply_unread_facts

logger = logging.getLogger(__name__)


class _SavedRetry(Enum):
    RETRY = "retry"


class DialogDirectoryClient(Protocol):
    async def __call__(self, request: object) -> object: ...

    async def get_me(self) -> object: ...

    def capture_image_scope(self) -> ScopeToken | None: ...

    def claim_image_scope(self, token: ScopeToken) -> bool: ...


@dataclass(frozen=True, slots=True)
class _DirectoryState:
    generation: int
    status: str
    ordinary_status: str
    pinned_main_status: str
    pinned_archive_status: str
    cursor: DialogCursor | None
    observation_started_at: int | None
    observation_completed_at: int | None
    account_id: int | None
    retry_at: int | None
    reason: str | None
    cursor_error: bool = False


@dataclass(frozen=True, slots=True)
class _StagedFact:
    dialog_id: int
    source: str
    peer_kind: str
    top_message: int
    name: str | None
    dialog_type: str
    archived: int
    pinned: int
    members: int | None
    created: int | None
    dates: DialogDates
    last_message_at: int | None
    read_inbox_max_id: int | None
    read_outbox_max_id: int | None
    unread_mentions_count: int
    unread_reactions_count: int
    unread_count: int | None
    unread_mark: int | None
    snapshot_at: int
    username: str | None
    identity_complete: int
    identity_source: str
    identity_fields_observed: int
    eligibility_category: str | None
    eligibility_archived: int | None
    eligibility_unread: int | None
    eligibility_mute_until: int | None


type _StagedIdentityRow = tuple[
    int, str | None, str | None, str | None, int, int, int | None, int, int | None, int | None
]


type _StagedScalarRow = tuple[
    int, int, int, int | None, int | None, int | None, int | None, int | None, int | None, int | None
]


@dataclass(frozen=True, slots=True)
class _StagedEntityProjection:
    name: str | None
    dialog_type: str
    members: int | None
    created: int | None
    username: str | None
    identity_complete: int
    identity_fields_observed: int
    eligibility_category: str | None


@dataclass(frozen=True, slots=True)
class _StagedIdentityProjection:
    name: str | None
    dialog_type: str
    username: str | None
    complete: int
    fields_observed: int


@dataclass(frozen=True, slots=True)
class _StagedDialogProjection:
    peer_kind: str
    top_message: int
    archived: int
    pinned: int
    last_message_at: int | None
    read_inbox_max_id: int | None
    read_outbox_max_id: int | None
    unread_mentions_count: int
    unread_reactions_count: int
    unread_count: int | None
    unread_mark: int | None
    snapshot_at: int
    unread: int | None
    mute_until: int | None


def _scheduled_permission_signature(entity: object) -> str | None:
    if not isinstance(entity, types.Channel) or getattr(entity, "min", False):
        return None
    rights = getattr(entity, "admin_rights", None)
    creator = bool(getattr(entity, "creator", False))
    broadcast = bool(getattr(entity, "broadcast", False))
    post = bool(getattr(rights, "post_messages", False))
    # Group role changes may affect scheduled access even when publishing is allowed.
    restrictions = [getattr(entity, field, None) for field in ("banned_rights", "default_banned_rights")]
    details = "".join(
        str(int(bool(getattr(role, field, False))))
        for role in restrictions
        for field in ("send_messages", "send_plain", "send_media", "embed_links", "send_polls")
    )
    return f"{int(broadcast)}:{int(creator)}:{int(rights is not None)}:{int(post)}:{details}"


def _stage_scheduled_permission(conn: sqlite3.Connection, generation: int, dialog_id: int, entity: object) -> None:
    signature = _scheduled_permission_signature(entity)
    if signature is None:
        return
    conn.execute(
        "UPDATE dialog_directory_staging SET scheduled_permission_signature=?, "
        "scheduled_permission_generation=COALESCE(scheduled_permission_generation, "
        "COALESCE((SELECT dirty_generation FROM dialog_directory_scheduled_baseline WHERE generation=? AND dialog_id=?),-1)) "
        "WHERE generation=? AND dialog_id=?",
        (signature, generation, dialog_id, generation, dialog_id),
    )


def _publication_ready(state: _DirectoryState, generation: int, account_id: int) -> bool:
    return (
        state.generation == generation
        and state.account_id == account_id
        and state.status == "in_progress"
        and state.ordinary_status == "complete"
        and state.pinned_main_status == "complete"
        and state.pinned_archive_status == "complete"
    )


def _staged_entity_projection(entity: object | None, *, dialog_id: int, observed_at: int) -> _StagedEntityProjection:
    identity = _staged_identity_projection(entity, dialog_id=dialog_id, observed_at=observed_at)
    return _StagedEntityProjection(
        name=identity.name,
        dialog_type=identity.dialog_type,
        members=_nullable_int(getattr(entity, "participants_count", None)),
        created=(
            int(entity.date.timestamp())
            if isinstance(entity, (types.Chat, types.Channel)) and entity.date is not None
            else None
        ),
        username=identity.username,
        identity_complete=identity.complete,
        identity_fields_observed=identity.fields_observed,
        eligibility_category=_eligibility_category(entity),
    )


def _staged_identity_projection(
    entity: object | None, *, dialog_id: int, observed_at: int
) -> _StagedIdentityProjection:
    observation = observe_dialog_identity(
        entity,
        dialog_id=dialog_id,
        source="directory",
        observed_at=observed_at,
    )
    if observation is None:
        return _StagedIdentityProjection(None, "unknown", None, 0, 0)
    name_observed = observation.name is not IDENTITY_OMITTED
    username_observed = observation.username is not IDENTITY_OMITTED
    type_observed = observation.dialog_type is not IDENTITY_OMITTED
    observed_mask = (1 if name_observed else 0) | (2 if username_observed else 0) | (4 if type_observed else 0)
    return _StagedIdentityProjection(
        name=cast(str | None, observation.name) if name_observed else None,
        dialog_type=DialogType.parse(cast(str | DialogType | None, observation.dialog_type)).value
        if type_observed
        else "unknown",
        username=cast(str | None, observation.username) if username_observed else None,
        complete=int(observation.complete),
        fields_observed=observed_mask,
    )


def _staged_dialog_projection(fact: RawDialogFact, observed_at: int, folder_id: int | None) -> _StagedDialogProjection:
    raw = cast(types.Dialog, fact.dialog)
    archived = int(folder_id == 1 or getattr(raw, "folder_id", None) == 1)
    return _StagedDialogProjection(
        peer_kind=type(raw.peer).__name__,
        top_message=int(raw.top_message),
        archived=archived,
        pinned=int(folder_id is not None or bool(getattr(raw, "pinned", False))),
        last_message_at=int(fact.top_message_date.timestamp()) if fact.top_message_date is not None else None,
        read_inbox_max_id=_nullable_int(getattr(raw, "read_inbox_max_id", None)),
        read_outbox_max_id=_nullable_int(getattr(raw, "read_outbox_max_id", None)),
        unread_mentions_count=_nullable_int(getattr(raw, "unread_mentions_count", None)) or 0,
        unread_reactions_count=_nullable_int(getattr(raw, "unread_reactions_count", None)) or 0,
        unread_count=_nullable_int(getattr(raw, "unread_count", None)),
        unread_mark=(
            int(bool(getattr(raw, "unread_mark", False))) if getattr(raw, "unread_mark", None) is not None else None
        ),
        snapshot_at=observed_at,
        unread=_three_valued_unread(raw),
        mute_until=_mute_until(getattr(raw, "notify_settings", None)),
    )


class CanonicalDialogDirectory:
    """Acquire raw dialog sources into one generation and atomically publish it.

    A call performs one raw RPC. That keeps scheduler admission bounded while
    retaining the page-and-cursor transaction required for crash-safe resume.
    """

    def __init__(
        self,
        client: object,
        db_path: Path,
        shutdown_event: asyncio.Event,
        *,
        writer: SQLiteWriter,
        startup_detail_setter: Callable[[str], None] | None = None,
    ) -> None:
        self._client = cast(DialogDirectoryClient, client)
        self._db_path = db_path
        self._shutdown_event = shutdown_event
        self._startup_detail_setter = startup_detail_setter
        self._writer = writer

    def status(  # noqa: PLR0911
        self, now: float, conn: sqlite3.Connection, *, excluded: frozenset[WorkRevision] = frozenset()
    ) -> DemandStatus | None:
        """Expose the strictest current eventual freshness target (900 seconds)."""
        state = self._load_state(conn)
        if state.account_id is None:
            return None
        revision = _directory_work_revision(state)
        selected = WorkRevision(WorkKey(DemandKind.DIALOG_BOOTSTRAP, state.account_id, "directory"), revision)
        if selected in excluded:
            return None
        if state.cursor_error:
            return DemandStatus(release_at=0.0, selected=selected)
        if state.retry_at is not None and now < state.retry_at:
            return DemandStatus(release_at=float(state.retry_at), selected=selected)
        if state.status == "invalid":
            return None
        if state.status != "complete" or state.observation_started_at is None:
            return DemandStatus(release_at=0.0, selected=selected)
        interval = demand_freshness_seconds(DemandKind.DIALOG_BOOTSTRAP)
        # A long-running acquisition may already be stale at publication. The
        # completion time is a receipt timestamp, never a freshness rewrite.
        release_at = state.observation_started_at + interval
        return DemandStatus(release_at=release_at, freshness_deadline=release_at, selected=selected)

    async def run_slice(self) -> str | _SavedRetry | None:  # noqa: PLR0911
        """Run exactly one pinned or ordinary raw request, then commit its result."""
        if self._shutdown_event.is_set():
            return None
        conn = open_sync_db_reader(self._db_path)
        try:
            initial_state = self._load_state(conn)
            if initial_state.cursor_error:
                await self._writer.run(lambda db: self._invalidate_cursor(db, initial_state.generation))
                return None
            if initial_state.status == "invalid":
                return None
            account_id = await self._bound_account_id(conn)
            state = await self._writer.run(self._prepare_or_resume)
            if state is None or self._shutdown_event.is_set():
                return None
            if state.pinned_main_status != "complete":
                self._set_detail("canonical dialog directory: pinned main")
                return await self._acquire_page(state, account_id, folder_id=0)
            if state.pinned_archive_status != "complete":
                self._set_detail("canonical dialog directory: pinned archive")
                return await self._acquire_page(state, account_id, folder_id=1)
            if state.ordinary_status != "complete":
                self._set_detail("canonical dialog directory: ordinary page")
                return await self._acquire_page(state, account_id, folder_id=None)
            return None
        finally:
            conn.close()

    def _set_detail(self, detail: str) -> None:
        if self._startup_detail_setter is not None:
            self._startup_detail_setter(detail)

    @staticmethod
    def _invalidate_cursor(conn: sqlite3.Connection, generation: int) -> None:
        with write_transaction(conn):
            conn.execute(
                "UPDATE dialog_directory_state SET status='invalid',ordinary_status='invalid',"
                "reason='ordinary:invalid:corrupt_cursor',retry_at=NULL WHERE singleton=1 AND generation=?",
                (generation,),
            )

    async def bind_account_id(self, account_id: int) -> None:
        """Fence the directory to the authenticated account before readers start."""
        await self._writer.run(lambda db: self._bind_account(db, account_id))

    async def _authenticated_account_id(self) -> int:
        profile = await self._client.get_me()
        return _account_id_from_profile(profile)

    async def _bound_account_id(self, conn: sqlite3.Connection) -> int:
        """Use the durable account fence without an identity RPC on every page."""
        state = self._load_state(conn)
        if state.account_id is None:
            account_id = await self._authenticated_account_id()
            await self._writer.run(lambda db: self._bind_account(db, account_id))
            state = self._load_state(conn)
        if state.account_id is None:
            raise RuntimeError("dialog directory account identity is missing")
        return state.account_id

    def _bind_account(self, conn: sqlite3.Connection, account_id: int) -> None:
        with write_transaction(conn):
            state = self._load_state(conn)
            if state.account_id is not None and state.account_id != account_id:
                raise RuntimeError("dialog directory account identity changed")
            if state.account_id is None:
                conn.execute(
                    "UPDATE dialog_directory_state SET account_id=? WHERE singleton=1 AND account_id IS NULL",
                    (account_id,),
                )

    @staticmethod
    def _propagate_policy_exception(exc: Exception) -> None:
        if isinstance(
            exc,
            (
                TelegramRpcThrottled,
                TelegramRpcAdmissionDeferred,
                RpcAttemptBudgetExhaustedError,
                RpcReadTimeoutError,
                RpcAdmissionClosedError,
                asyncio.CancelledError,
            ),
        ):
            raise exc

    def _prepare_or_resume(self, conn: sqlite3.Connection) -> _DirectoryState | None:
        with write_transaction(conn):
            state = self._load_state(conn)
            if state.retry_at is not None and time.time() < state.retry_at:
                return None
            if state.status == "invalid":
                return None
            if state.status == "complete":
                # The timestamp is original observation time. Starting a new
                # generation never refreshes it until a complete publication.
                self._start_generation(conn, state.generation + 1)
                return self._load_state(conn)
            if state.status == "pending":
                self._start_generation(conn, state.generation)
                return self._load_state(conn)
            if state.status == "incomplete":
                conn.execute("UPDATE dialog_directory_state SET status='in_progress', reason=NULL WHERE singleton=1")
                return self._load_state(conn)
            return state

    @staticmethod
    def _start_generation(conn: sqlite3.Connection, generation: int) -> None:
        require_write_transaction(conn)
        started_at = int(time.time())
        conn.execute("DELETE FROM dialog_directory_staging")
        conn.execute("DELETE FROM dialog_directory_baseline")
        conn.execute("DELETE FROM dialog_directory_scheduled_baseline")
        conn.execute(
            "INSERT INTO dialog_directory_scheduled_baseline(generation,dialog_id,dirty_generation) "
            "SELECT ?,dialog_id,dirty_generation FROM scheduled_reconciliation_state",
            (generation,),
        )
        conn.execute("DELETE FROM dialog_directory_pins")
        conn.execute("DELETE FROM dialog_directory_pin_snapshots")
        conn.execute("DELETE FROM daemon_state WHERE key LIKE 'dialog_directory_pin_fence:%'")
        # Realtime pin deltas received before a source RPC completes must
        # build on the active generation's coherent prior publication.  The
        # acquisition transaction may replace this snapshot when no realtime
        # writer crossed its fence.
        conn.execute(
            "INSERT INTO dialog_directory_pins(generation,folder_id,dialog_id,position) "
            "SELECT ?,folder_id,dialog_id,position FROM dialog_directory_published_pins",
            (generation,),
        )
        conn.execute(
            "INSERT INTO dialog_directory_baseline(generation, dialog_id, baseline_revision, baseline_identity_revision, seen) "
            "SELECT ?, dialog_id, revision, identity_revision, 0 FROM dialogs",
            (generation,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO dialog_directory_baseline(generation,dialog_id,baseline_revision,baseline_identity_revision,seen,baseline_exists) "
            "SELECT ?,dialog_id,0,0,0,0 FROM folder_peer_references WHERE account_id=(SELECT account_id FROM dialog_directory_state WHERE singleton=1)",
            (generation,),
        )
        # These keys describe the last *published* directory observation.
        # Starting (or later failing) a generation records only its attempt;
        # callers keep seeing the coherent prior publication until replacement.
        conn.execute(
            "INSERT OR REPLACE INTO daemon_state(key,value) VALUES ('dialog_unread_sweep_attempted_at',?)",
            (str(started_at),),
        )
        conn.execute(
            "UPDATE dialog_directory_state SET generation=?, status='in_progress', ordinary_status='pending', "
            "pinned_main_status='pending', pinned_archive_status='pending', offset_date=NULL, offset_id=0, "
            "offset_peer=NULL, observation_started_at=?, observation_completed_at=NULL, observed_count=0, reason=NULL, retry_at=NULL "
            "WHERE singleton=1",
            (generation, started_at),
        )

    async def _acquire_page(
        self, state: _DirectoryState, account_id: int, *, folder_id: int | None
    ) -> str | _SavedRetry | None:
        scope = self._client.capture_image_scope()
        if scope is None or scope.scope.account_id != account_id:
            return None
        observation_order, reaction_boundary = await self._writer.run(self._reserve_received_order)
        try:
            request = get_dialogs_request(state.cursor) if folder_id is None else get_pinned_dialogs_request(folder_id)
            response = await self._client(request)
        except Exception as exc:  # noqa: BLE001 - transport classes vary under Telethon
            self._propagate_policy_exception(exc)
            source = "ordinary" if folder_id is None else f"pinned_{folder_id}"
            reason = f"{source}:{type(exc).__name__}"
            return await self._record_acquisition_failure(state, reason, account_id, scope)
        page = (
            normalize_dialogs_response(response, state.cursor)
            if folder_id is None
            else normalize_pinned_dialogs_response(response)
        )
        observed_at = int(time.time())
        try:
            await self._publish_received_response(response, scope, account_id, observation_order, reaction_boundary)
            detail, successor = await self._writer.run(
                lambda db: (
                    self._commit_ordinary_response(db, state, account_id, page, scope, observation_order, observed_at)
                    if folder_id is None
                    else self._commit_pinned_response(
                        db, state, folder_id, account_id, page, scope, observation_order, observed_at
                    )
                )
            )
        except ReceivedMessageScopeChangedError:
            return None
        if detail is not None:
            self._set_detail(detail)
        return successor

    def _commit_pinned_response(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        folder_id: int,
        account_id: int,
        page: RawDialogPage,
        scope: ScopeToken,
        observation_order: int | None = None,
        field_observed_at: int | None = None,
    ) -> tuple[str | None, str | _SavedRetry | None]:
        if page.kind == "invalid":
            self._latch_semantic_invalid(
                conn, state.generation, f"pinned_{folder_id}", page.reason or "invalid", account_id, scope
            )
            return f"canonical dialog directory: invalid pinned_{folder_id} ({page.reason or 'invalid'})", None
        if page.kind == "not_modified":
            saved = self._mark_not_modified_without_cache(
                conn,
                state,
                f"pinned_{folder_id}:not_modified_without_cache",
                account_id,
                scope,
                source_column="pinned_main_status" if folder_id == 0 else "pinned_archive_status",
            )
            return (
                f"canonical dialog directory: retry (pinned_{folder_id}:not_modified_without_cache)",
                _SavedRetry.RETRY if saved else None,
            )
        if page.kind not in {"terminal", "page"}:
            raise RuntimeError(f"unexpected normalized pinned response: {page.kind}")
        with write_transaction(conn), self._source_scope(scope, account_id):
            staged = self._stage_facts(
                conn,
                state.generation,
                page.facts,
                folder_id=folder_id,
                account_id=account_id,
                observation_order=observation_order,
                field_observed_at=field_observed_at,
                expected_revision=_directory_work_revision(state),
            )
            if not staged:
                return None, None
            _commit_pinned_generation(
                conn,
                state.generation,
                folder_id,
                [fact.dialog_id for fact in page.facts],
                observation_order=observation_order,
            )
            column = "pinned_main_status" if folder_id == 0 else "pinned_archive_status"
            conn.execute(
                f"UPDATE dialog_directory_state SET {column}='complete', retry_at=NULL WHERE singleton=1 AND account_id=? AND generation=?",
                (account_id, state.generation),
            )
            successor = _directory_work_revision(self._load_state(conn))
        return None, successor

    async def _record_acquisition_failure(
        self, state: _DirectoryState, reason: str, account_id: int, scope: ScopeToken
    ) -> _SavedRetry | None:
        try:
            saved = await self._writer.run(
                lambda db: self._mark_source_incomplete(db, state, reason, account_id, scope)
            )
        except ReceivedMessageScopeChangedError:
            return None
        if saved:
            self._set_detail(f"canonical dialog directory: retry ({reason})")
            return _SavedRetry.RETRY
        return None

    @staticmethod
    def _reserve_received_order(conn: sqlite3.Connection) -> tuple[int, ReactionObservationBoundary]:
        with write_transaction(conn):
            return allocate_observation_order(conn), allocate_observation_boundary(
                conn, ReactionAggregateSource.HISTORY
            )

    @contextmanager
    def _source_scope(self, scope: ScopeToken, account_id: int) -> Iterator[None]:
        if scope.scope.account_id != account_id or not self._client.claim_image_scope(scope):
            raise ReceivedMessageScopeChangedError
        yield
        if not self._client.claim_image_scope(scope):
            raise ReceivedMessageScopeChangedError

    async def _publish_received_response(
        self,
        response: object,
        scope: ScopeToken | None,
        account_id: int,
        order: int,
        reaction_boundary: ReactionObservationBoundary,
    ) -> None:
        if scope is None or scope.scope.account_id != account_id:
            return
        received = extract_received_messages(cast(list[object], getattr(response, "messages", [])))
        if not received:
            return

        def publish(conn: sqlite3.Connection) -> None:
            with write_transaction(conn):
                if bound_profile_account(conn) != scope.scope.account_id:
                    return
                persist_received_messages(
                    conn,
                    received,
                    scope=scope,
                    claim_scope=self._client.claim_image_scope,
                    observation_order=order,
                    reaction_boundary=reaction_boundary,
                )

        await self._writer.run(publish)

    def _commit_ordinary_response(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        account_id: int,
        page: RawDialogPage,
        scope: ScopeToken,
        observation_order: int | None = None,
        field_observed_at: int | None = None,
    ) -> tuple[str | None, str | _SavedRetry | None]:
        handled = self._handle_ordinary_non_authoritative(conn, state, account_id, page, scope, observation_order)
        if handled is not False:
            detail, _ = self._ordinary_non_authoritative_result(page)
            return detail, handled if isinstance(handled, _SavedRetry) else None
        return self._commit_ordinary_authoritative(
            conn, state, account_id, page, scope, observation_order, field_observed_at
        )

    @staticmethod
    def _ordinary_non_authoritative_result(page: RawDialogPage) -> tuple[str | None, str | _SavedRetry | None]:
        if page.kind == "invalid":
            return f"canonical dialog directory: invalid ordinary ({page.reason or 'invalid'})", None
        if page.kind == "not_modified":
            return "canonical dialog directory: retry (ordinary:not_modified_without_cache)", None
        return None, None

    def _commit_ordinary_authoritative(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        account_id: int,
        page: RawDialogPage,
        scope: ScopeToken,
        observation_order: int | None,
        field_observed_at: int | None,
    ) -> tuple[str | None, str | _SavedRetry | None]:
        published = False
        with write_transaction(conn), self._source_scope(scope, account_id):
            if _directory_work_revision(self._load_state(conn)) != _directory_work_revision(state):
                return None, None
            new_ids = self._new_dialog_ids(conn, state.generation, page.facts)
            staged = self._stage_facts(
                conn,
                state.generation,
                page.facts,
                folder_id=None,
                account_id=account_id,
                observation_order=observation_order,
                field_observed_at=field_observed_at,
                expected_revision=_directory_work_revision(state),
            )
            if not staged:
                return None, None
            if page.kind == "page":
                return self._commit_ordinary_page(conn, state, account_id, page, new_ids)
            conn.execute(
                "UPDATE dialog_directory_state SET ordinary_status='complete', observed_count=observed_count+?, reason=NULL "
                "WHERE singleton=1 AND account_id=? AND generation=?",
                (len(page.facts), account_id, state.generation),
            )
            published = self._publish_if_complete(conn, state.generation, account_id)
            successor = _directory_work_revision(self._load_state(conn))
        if published:
            return "canonical dialog directory: complete", successor
        return None, successor

    def _commit_ordinary_page(
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        account_id: int,
        page: RawDialogPage,
        new_ids: set[int],
    ) -> tuple[str | None, str | _SavedRetry | None]:
        if page.cursor is None:
            raise RuntimeError("ordinary page cannot commit without a cursor")
        self._save_cursor(conn, page.cursor, state.generation, account_id)
        if not new_ids:
            conn.execute(
                "UPDATE dialog_directory_state SET status='incomplete', ordinary_status='incomplete', "
                "reason='pagination_no_new_dialogs', retry_at=? "
                "WHERE singleton=1 AND account_id=? AND generation=?",
                (
                    int(time.time()) + demand_freshness_seconds(DemandKind.DIALOG_BOOTSTRAP),
                    account_id,
                    state.generation,
                ),
            )
            return None, _directory_work_revision(self._load_state(conn))
        conn.execute(
            "UPDATE dialog_directory_state SET observed_count=observed_count+?, reason=NULL, retry_at=NULL "
            "WHERE singleton=1 AND account_id=? AND generation=?",
            (len(page.facts), account_id, state.generation),
        )
        return None, _directory_work_revision(self._load_state(conn))

    def _handle_ordinary_non_authoritative(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        account_id: int,
        page: RawDialogPage,
        scope: ScopeToken,
        observation_order: int | None = None,
    ) -> bool | _SavedRetry:
        if page.kind == "invalid":
            self._latch_semantic_invalid(
                conn, state.generation, "ordinary", page.reason or "invalid", account_id, scope
            )
            return True
        if page.kind == "not_modified":
            saved = self._mark_not_modified_without_cache(
                conn,
                state,
                "ordinary:not_modified_without_cache",
                account_id,
                scope,
                source_column="ordinary_status",
            )
            return _SavedRetry.RETRY if saved else True
        if page.kind != "incomplete":
            return False
        reason = page.reason or "incomplete_page"
        with write_transaction(conn), self._source_scope(scope, account_id):
            # An incomplete page may still contribute catalog rows.
            # It never advances the committed cursor or publishes.
            staged = self._stage_facts(
                conn,
                state.generation,
                page.facts,
                folder_id=None,
                account_id=account_id,
                observation_order=observation_order,
                expected_revision=_directory_work_revision(state),
            )
            if not staged:
                return True
            conn.execute(
                "UPDATE dialog_directory_state SET status='incomplete', ordinary_status='incomplete', reason=?, retry_at=? "
                "WHERE singleton=1 AND account_id=? AND generation=?",
                (reason, int(time.time()) + 900, account_id, state.generation),
            )
        return _SavedRetry.RETRY

    def _mark_source_incomplete(
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        reason: str,
        account_id: int,
        scope: ScopeToken,
    ) -> bool:
        with write_transaction(conn), self._source_scope(scope, account_id):
            current = self._load_state(conn)
            if (
                current.account_id != account_id
                or current.status not in {"in_progress", "incomplete"}
                or _directory_work_revision(current) != _directory_work_revision(state)
            ):
                return False
            updated = conn.execute(
                "UPDATE dialog_directory_state SET status='incomplete', reason=?, retry_at=? "
                "WHERE singleton=1 AND account_id=? AND generation=?",
                (reason, int(time.time()) + 60, account_id, state.generation),
            )
            return updated.rowcount == 1

    def _mark_not_modified_without_cache(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        state: _DirectoryState,
        reason: str,
        account_id: int,
        scope: ScopeToken,
        *,
        source_column: str,
    ) -> bool:
        with write_transaction(conn), self._source_scope(scope, account_id):
            current = self._load_state(conn)
            if (
                current.account_id != account_id
                or current.status not in {"in_progress", "incomplete"}
                or _directory_work_revision(current) != _directory_work_revision(state)
            ):
                return False
            updated = conn.execute(
                f"UPDATE dialog_directory_state SET status='incomplete', {source_column}='incomplete', reason=?, retry_at=? "
                "WHERE singleton=1 AND account_id=? AND generation=?",
                (reason, int(time.time()) + 900, account_id, state.generation),
            )
            return updated.rowcount == 1

    def _latch_semantic_invalid(  # noqa: PLR0913, PLR0917
        self, conn: sqlite3.Connection, generation: int, source: str, specific: str, account_id: int, scope: ScopeToken
    ) -> None:
        """Latch an impossible source outcome without destroying prior work."""
        column = {
            "ordinary": "ordinary_status",
            "pinned_0": "pinned_main_status",
            "pinned_1": "pinned_archive_status",
        }.get(source)
        if column is None:
            raise ValueError(f"unknown directory source: {source}")
        with write_transaction(conn), self._source_scope(scope, account_id):
            cursor = conn.execute(
                f"UPDATE dialog_directory_state SET status='invalid', {column}='invalid', reason=?, retry_at=NULL "
                "WHERE singleton=1 AND account_id=? AND generation=? AND status != 'invalid'",
                (f"{source}:invalid:{specific}", account_id, generation),
            )
            first_latch = cursor.rowcount == 1
        if first_latch:
            logger.warning(
                "canonical_dialog_directory_semantic_invalid generation=%d source=%s reason=%s",
                generation,
                source,
                specific,
            )

    def _stage_facts(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        generation: int,
        facts: tuple[RawDialogFact, ...],
        *,
        folder_id: int | None,
        account_id: int,
        observation_order: int | None = None,
        expected_revision: str | None = None,
        field_observed_at: int | None = None,
    ) -> bool:
        require_write_transaction(conn)
        state = self._load_state(conn)
        if expected_revision is not None and _directory_work_revision(state) != expected_revision:
            return False
        observed_at = state.observation_started_at
        if observed_at is None:
            raise RuntimeError("directory generation has no observation start")
        if state.generation != generation or state.account_id != account_id or state.status != "in_progress":
            raise RuntimeError("stale_directory_page")
        source = "ordinary" if folder_id is None else f"pinned:{folder_id}"
        rows = [self._staged_fact(fact, observed_at, folder_id, source) for fact in facts]
        for fact, row in zip(facts, rows, strict=True):
            self._stage_fact_row(conn, generation, row, observation_order)
            _stage_scheduled_permission(conn, generation, row.dialog_id, fact.entity)
        _retain_directory_observations(conn, account_id, facts, observation_order, field_observed_at)
        return True

    def _stage_fact_row(
        self,
        conn: sqlite3.Connection,
        generation: int,
        row: _StagedFact,
        observation_order: int | None,
    ) -> None:
        baseline = cast(
            tuple[object, ...] | None,
            conn.execute(
                "SELECT baseline_revision,baseline_identity_revision FROM dialog_directory_baseline WHERE generation=? AND dialog_id=?",
                (generation, row.dialog_id),
            ).fetchone(),
        )
        baseline_revision = _required_int(baseline[0], "baseline revision") if baseline is not None else None
        baseline_identity_revision = (
            _required_int(baseline[1], "baseline identity revision") if baseline is not None else None
        )
        conn.execute(
            "INSERT INTO dialog_directory_staging("
            "generation,dialog_id,source,peer_kind,top_message,name,type,archived,pinned,members,created,last_message_at,read_inbox_max_id,read_outbox_max_id,unread_mentions_count,unread_reactions_count,unread_count,unread_mark,snapshot_at,baseline_revision,baseline_identity_revision,identity_fields_observed,username,identity_observed_at,identity_complete,identity_source,eligibility_category,eligibility_archived,eligibility_unread,eligibility_mute_until,eligibility_observed_at,joined_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(generation,dialog_id) DO UPDATE SET "
            "source=excluded.source,peer_kind=excluded.peer_kind,top_message=excluded.top_message,"
            "name=CASE WHEN (excluded.identity_fields_observed & 1) != 0 THEN excluded.name ELSE dialog_directory_staging.name END,"
            "type=CASE WHEN (excluded.identity_fields_observed & 4) != 0 THEN excluded.type ELSE dialog_directory_staging.type END,"
            "archived=excluded.archived,pinned=excluded.pinned,members=excluded.members,"
            "created=COALESCE(excluded.created,dialog_directory_staging.created),last_message_at=excluded.last_message_at,read_inbox_max_id=excluded.read_inbox_max_id,"
            "read_outbox_max_id=excluded.read_outbox_max_id,unread_mentions_count=excluded.unread_mentions_count,"
            "unread_reactions_count=excluded.unread_reactions_count,unread_count=COALESCE(excluded.unread_count,dialog_directory_staging.unread_count),"
            "unread_mark=COALESCE(excluded.unread_mark,dialog_directory_staging.unread_mark),snapshot_at=excluded.snapshot_at,"
            "baseline_revision=excluded.baseline_revision,baseline_identity_revision=excluded.baseline_identity_revision,"
            "identity_fields_observed=dialog_directory_staging.identity_fields_observed | excluded.identity_fields_observed,"
            "username=CASE WHEN (excluded.identity_fields_observed & 2) != 0 THEN excluded.username ELSE dialog_directory_staging.username END,"
            "identity_observed_at=CASE WHEN excluded.identity_fields_observed=0 THEN dialog_directory_staging.identity_observed_at "
            "WHEN excluded.identity_complete=1 OR dialog_directory_staging.identity_fields_observed=0 THEN excluded.identity_observed_at "
            "ELSE MIN(dialog_directory_staging.identity_observed_at,excluded.identity_observed_at) END,"
            "identity_complete=CASE WHEN excluded.identity_fields_observed=0 THEN dialog_directory_staging.identity_complete ELSE excluded.identity_complete END,"
            "identity_source=CASE WHEN excluded.identity_fields_observed=0 THEN dialog_directory_staging.identity_source ELSE excluded.identity_source END,"
            "eligibility_category=excluded.eligibility_category,"
            "eligibility_archived=excluded.eligibility_archived,eligibility_unread=excluded.eligibility_unread,"
            "eligibility_mute_until=COALESCE(excluded.eligibility_mute_until,dialog_directory_staging.eligibility_mute_until),eligibility_observed_at=excluded.eligibility_observed_at,"
            "joined_at=COALESCE(excluded.joined_at,dialog_directory_staging.joined_at),"
            "created_at=COALESCE(excluded.created_at,dialog_directory_staging.created_at)",
            (
                generation,
                row.dialog_id,
                row.source,
                row.peer_kind,
                row.top_message,
                row.name,
                row.dialog_type,
                row.archived,
                row.pinned,
                row.members,
                row.created,
                row.last_message_at,
                row.read_inbox_max_id,
                row.read_outbox_max_id,
                row.unread_mentions_count,
                row.unread_reactions_count,
                row.unread_count,
                row.unread_mark,
                row.snapshot_at,
                baseline_revision,
                baseline_identity_revision,
                row.identity_fields_observed,
                row.username,
                row.snapshot_at,
                row.identity_complete,
                row.identity_source,
                row.eligibility_category,
                row.eligibility_archived,
                row.eligibility_unread,
                row.eligibility_mute_until,
                row.snapshot_at,
                row.dates.joined_at,
                row.dates.created_at,
            ),
        )
        _stage_fact_orders(conn, generation, row, observation_order)
        conn.execute(
            "UPDATE dialog_directory_baseline SET seen=1 WHERE generation=? AND dialog_id=?",
            (generation, row.dialog_id),
        )

    @staticmethod
    def _new_dialog_ids(conn: sqlite3.Connection, generation: int, facts: tuple[RawDialogFact, ...]) -> set[int]:
        staged_ids = {
            _required_int(row[0], "staged dialog id")
            for row in cast(
                list[tuple[object]],
                conn.execute(
                    "SELECT dialog_id FROM dialog_directory_staging WHERE generation=? AND source='ordinary'",
                    (generation,),
                ).fetchall(),
            )
        }
        return {fact.dialog_id for fact in facts if fact.dialog_id not in staged_ids}

    def _staged_fact(self, fact: RawDialogFact, observed_at: int, folder_id: int | None, source: str) -> _StagedFact:
        entity = _staged_entity_projection(fact.entity, dialog_id=fact.dialog_id, observed_at=observed_at)
        dialog = _staged_dialog_projection(fact, observed_at, folder_id)
        return _StagedFact(
            fact.dialog_id,
            source,
            dialog.peer_kind,
            dialog.top_message,
            entity.name,
            entity.dialog_type,
            dialog.archived,
            dialog.pinned,
            entity.members,
            entity.created,
            extract_dialog_dates(fact.entity),
            dialog.last_message_at,
            dialog.read_inbox_max_id,
            dialog.read_outbox_max_id,
            dialog.unread_mentions_count,
            dialog.unread_reactions_count,
            dialog.unread_count,
            dialog.unread_mark,
            dialog.snapshot_at,
            entity.username,
            entity.identity_complete,
            "directory",
            entity.identity_fields_observed,
            entity.eligibility_category,
            dialog.archived,
            dialog.unread,
            dialog.mute_until,
        )

    def _publish_if_complete(self, conn: sqlite3.Connection, generation: int, account_id: int) -> bool:
        require_write_transaction(conn)
        state = self._load_state(conn)
        if not _publication_ready(state, generation, account_id):
            return False
        _publish_generation_pin_snapshots(conn, generation)
        permissions = cast(
            list[tuple[int, str]],
            conn.execute(
                "SELECT staged.dialog_id,staged.scheduled_permission_signature "
                "FROM dialog_directory_staging staged LEFT JOIN dialogs d ON d.dialog_id=staged.dialog_id "
                "LEFT JOIN scheduled_reconciliation_state sr ON sr.dialog_id=staged.dialog_id "
                "WHERE staged.generation=? AND staged.scheduled_permission_signature IS NOT NULL "
                "AND COALESCE(sr.dirty_generation,-1)=staged.scheduled_permission_generation "
                "AND ((d.dialog_id IS NULL AND staged.baseline_revision IS NULL) OR d.revision=staged.baseline_revision)",
                (generation,),
            ).fetchall(),
        )
        for dialog_id, signature in permissions:
            apply_scheduled_permission(conn, dialog_id, signature, int(time.time()))
        # Eligibility facts must merge before the dialogs UPDATE below. That
        # UPDATE fires the revision trigger, so doing this afterwards would
        # make the pre-acquisition revision fence reject every existing row.
        # Realtime always wins when its revision already differs.
        conn.execute(
            "UPDATE dialog_directory_facts AS current SET "
            "category=CASE WHEN staged.eligibility_category IS NULL THEN current.category ELSE staged.eligibility_category END, "
            "archived=CASE WHEN staged.archived_observation_order IS NOT NULL OR staged.eligibility_archived IS NULL THEN current.archived ELSE staged.eligibility_archived END, "
            "unread=CASE WHEN staged.observation_order IS NOT NULL OR staged.eligibility_unread IS NULL THEN current.unread ELSE staged.eligibility_unread END, "
            "mute_until=CASE WHEN staged.mute_until_observation_order IS NOT NULL OR staged.eligibility_mute_until IS NULL THEN current.mute_until ELSE staged.eligibility_mute_until END, "
            "observed_at=CASE WHEN staged.eligibility_category IS NULL AND staged.eligibility_archived IS NULL "
            "AND staged.eligibility_unread IS NULL AND staged.eligibility_mute_until IS NULL THEN current.observed_at "
            "WHEN current.observed_at IS NULL THEN staged.eligibility_observed_at "
            "WHEN staged.eligibility_observed_at IS NULL THEN current.observed_at "
            "ELSE MIN(current.observed_at,staged.eligibility_observed_at) END "
            "FROM dialog_directory_staging AS staged JOIN dialogs AS dialog ON dialog.dialog_id=staged.dialog_id "
            "WHERE staged.generation=? AND staged.dialog_id=current.dialog_id AND staged.baseline_revision=dialog.revision",
            (generation,),
        )
        # Insert missing eligibility facts under the same revision fence.
        conn.execute(
            "INSERT INTO dialog_directory_facts(dialog_id,category,archived,unread,mute_until,observed_at) "
            "SELECT staged.dialog_id,staged.eligibility_category,"
            "CASE WHEN staged.archived_observation_order IS NULL THEN staged.eligibility_archived ELSE NULL END,"
            "CASE WHEN staged.observation_order IS NULL THEN staged.eligibility_unread ELSE NULL END,"
            "CASE WHEN staged.mute_until_observation_order IS NULL THEN staged.eligibility_mute_until ELSE NULL END,"
            "staged.eligibility_observed_at FROM dialog_directory_staging AS staged "
            "JOIN dialogs AS dialog ON dialog.dialog_id=staged.dialog_id "
            "WHERE staged.generation=? AND staged.baseline_revision=dialog.revision "
            "AND NOT EXISTS (SELECT 1 FROM dialog_directory_facts current WHERE current.dialog_id=staged.dialog_id)",
            (generation,),
        )
        # Positive dialog facts are fenced by the revision captured before RPC.
        conn.execute(
            "UPDATE dialogs AS current SET "
            "archived=CASE WHEN staged.archived_observation_order IS NULL THEN staged.archived ELSE current.archived END, "
            "pinned=CASE WHEN EXISTS (SELECT 1 FROM dialog_directory_pins pin WHERE pin.generation=staged.generation AND pin.folder_id=0 AND pin.dialog_id=staged.dialog_id) THEN 1 ELSE 0 END, "
            "members=staged.members, created=COALESCE(staged.created,current.created), "
            "last_message_at=staged.last_message_at, top_message_id=NULLIF(staged.top_message,0), "
            "snapshot_at=staged.snapshot_at, unread_mentions_count=staged.unread_mentions_count, "
            "unread_reactions_count=staged.unread_reactions_count, "
            "read_inbox_max_id=CASE WHEN staged.read_inbox_max_id IS NULL THEN current.read_inbox_max_id "
            "WHEN current.read_inbox_max_id IS NULL THEN staged.read_inbox_max_id "
            "ELSE MAX(current.read_inbox_max_id, staged.read_inbox_max_id) END, "
            "read_outbox_max_id=CASE WHEN staged.read_outbox_max_id IS NULL THEN current.read_outbox_max_id "
            "WHEN current.read_outbox_max_id IS NULL THEN staged.read_outbox_max_id "
            "ELSE MAX(current.read_outbox_max_id, staged.read_outbox_max_id) END, "
            "unread_count=CASE WHEN staged.unread_count_observation_order IS NULL AND staged.unread_count IS NOT NULL AND (current.unread_count_observed_at IS NULL OR current.unread_count_observed_at < staged.snapshot_at) THEN staged.unread_count ELSE current.unread_count END, "
            "unread_count_observed_at=CASE WHEN staged.unread_count_observation_order IS NULL AND staged.unread_count IS NOT NULL AND (current.unread_count_observed_at IS NULL OR current.unread_count_observed_at < staged.snapshot_at) THEN staged.snapshot_at ELSE current.unread_count_observed_at END, "
            "unread_mark=CASE WHEN staged.unread_mark_observation_order IS NULL AND staged.unread_mark IS NOT NULL AND (current.unread_mark_observed_at IS NULL OR current.unread_mark_observed_at < staged.snapshot_at) THEN staged.unread_mark ELSE current.unread_mark END, "
            "unread_mark_observed_at=CASE WHEN staged.unread_mark_observation_order IS NULL AND staged.unread_mark IS NOT NULL AND (current.unread_mark_observed_at IS NULL OR current.unread_mark_observed_at < staged.snapshot_at) THEN staged.snapshot_at ELSE current.unread_mark_observed_at END, "
            "needs_refresh=current.needs_refresh "
            "FROM dialog_directory_staging AS staged WHERE staged.generation=? AND staged.dialog_id=current.dialog_id "
            "AND staged.baseline_revision=current.revision",
            (generation,),
        )
        # Preserve the identity fence captured before acquisition. A row absent
        # at generation start is eligible only when this publication inserts it.
        inserted_rows = cast(
            list[tuple[int]],
            conn.execute(
                "SELECT staged.dialog_id FROM dialog_directory_staging staged "
                "WHERE staged.generation=? AND staged.baseline_revision IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM dialogs current WHERE current.dialog_id=staged.dialog_id) "
                f"AND {not_access_lost_sql('staged.dialog_id')}",
                (generation,),
            ).fetchall(),
        )
        inserted_ids = {dialog_id for (dialog_id,) in inserted_rows}
        conn.execute(
            "INSERT INTO dialogs(dialog_id,archived,pinned,members,created,last_message_at,top_message_id,snapshot_at,needs_refresh,unread_mentions_count,unread_reactions_count,unread_count,unread_mark,unread_count_observed_at,unread_mark_observed_at,read_inbox_max_id,read_outbox_max_id) "
            "SELECT staged.dialog_id,staged.archived,"
            "CASE WHEN EXISTS (SELECT 1 FROM dialog_directory_pins pin WHERE pin.generation=staged.generation AND pin.folder_id=0 AND pin.dialog_id=staged.dialog_id) THEN 1 ELSE 0 END,"
            "staged.members,staged.created,staged.last_message_at,NULLIF(staged.top_message,0),"
            "staged.snapshot_at,0,staged.unread_mentions_count,staged.unread_reactions_count,staged.unread_count,staged.unread_mark,"
            "CASE WHEN staged.unread_count IS NULL THEN NULL ELSE staged.snapshot_at END,"
            "CASE WHEN staged.unread_mark IS NULL THEN NULL ELSE staged.snapshot_at END,"
            "staged.read_inbox_max_id,staged.read_outbox_max_id FROM dialog_directory_staging AS staged "
            "WHERE staged.generation=? AND staged.baseline_revision IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM dialogs current WHERE current.dialog_id=staged.dialog_id) "
            f"AND {not_access_lost_sql('staged.dialog_id')}",
            (generation,),
        )
        _publish_staged_identities(conn, generation, inserted_ids)
        # New rows did not have a revision to fence before insertion. Their
        # eligibility facts are inserted only after the canonical row exists.
        conn.execute(
            "INSERT INTO dialog_directory_facts(dialog_id,category,archived,unread,mute_until,observed_at) "
            "SELECT staged.dialog_id,staged.eligibility_category,"
            "CASE WHEN staged.archived_observation_order IS NULL THEN staged.eligibility_archived ELSE NULL END,"
            "CASE WHEN staged.observation_order IS NULL THEN staged.eligibility_unread ELSE NULL END,"
            "CASE WHEN staged.mute_until_observation_order IS NULL THEN staged.eligibility_mute_until ELSE NULL END,"
            "staged.eligibility_observed_at FROM dialog_directory_staging AS staged "
            "JOIN dialogs AS dialog ON dialog.dialog_id=staged.dialog_id "
            "WHERE staged.generation=? AND staged.baseline_revision IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM dialog_directory_facts current WHERE current.dialog_id=staged.dialog_id)",
            (generation,),
        )
        # Read cursors are monotonic facts of the completed publication. Apply
        # them even when a concurrent realtime dialog update advanced revision
        # and therefore fenced the mutable snapshot fields above.
        conn.execute(
            "UPDATE dialogs AS current SET "
            "read_inbox_max_id=CASE WHEN staged.read_inbox_max_id IS NULL THEN current.read_inbox_max_id "
            "WHEN current.read_inbox_max_id IS NULL THEN staged.read_inbox_max_id "
            "ELSE MAX(current.read_inbox_max_id, staged.read_inbox_max_id) END, "
            "read_outbox_max_id=CASE WHEN staged.read_outbox_max_id IS NULL THEN current.read_outbox_max_id "
            "WHEN current.read_outbox_max_id IS NULL THEN staged.read_outbox_max_id "
            "ELSE MAX(current.read_outbox_max_id, staged.read_outbox_max_id) END "
            "FROM dialog_directory_staging AS staged "
            "WHERE staged.generation=? AND staged.dialog_id=current.dialog_id",
            (generation,),
        )
        _publish_ordered_scalar_facts(conn, generation)
        _publish_staged_read_cursors(conn, generation)
        # Absence is checked after positive merge. New rows and changed rows
        # therefore survive an in-flight snapshot even when unseen by it.
        _publish_directory_absence(conn, state, generation)
        observed_count = self._staged_count(conn, generation)
        visible_count = self._visible_count(conn)
        completed_at = int(time.time())
        conn.execute(
            "UPDATE dialog_directory_state SET status='complete', observation_completed_at=?, observed_count=?, reason=NULL, retry_at=NULL "
            "WHERE singleton=1 AND account_id=? AND generation=?",
            (completed_at, observed_count, account_id, generation),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO daemon_state(key,value) VALUES (?,?)",
            (
                ("dialog_unread_sweep_status", "complete"),
                ("dialog_unread_sweep_completed_at", str(completed_at)),
                ("dialog_unread_sweep_observed_count", str(observed_count)),
                ("dialog_unread_sweep_last_visible_count", str(visible_count)),
            ),
        )
        conn.execute("DELETE FROM dialog_directory_published_pins")
        conn.execute(
            "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) "
            "SELECT folder_id,dialog_id,position FROM dialog_directory_pins WHERE generation=?",
            (generation,),
        )
        conn.execute(
            "UPDATE dialogs SET pinned=EXISTS (SELECT 1 FROM dialog_directory_published_pins p "
            "WHERE p.folder_id=0 AND p.dialog_id=dialogs.dialog_id) "
            "WHERE pinned<>EXISTS (SELECT 1 FROM dialog_directory_published_pins p "
            "WHERE p.folder_id=0 AND p.dialog_id=dialogs.dialog_id)"
        )
        conn.execute("DELETE FROM daemon_state WHERE key LIKE 'dialog_directory_pin_fence:%'")
        conn.execute(
            "UPDATE dialog_directory_publication SET account_id=?,generation=?,observation_started_at=?,observation_completed_at=? WHERE singleton=1",
            (account_id, generation, state.observation_started_at, completed_at),
        )
        # Folder rules are already accepted local state.  Reproject them in
        # this transaction so readers cannot observe a new catalog with an
        # old membership generation, and do not trigger another Telegram RPC.
        SQLiteFolderSnapshotRepository(conn).reproject_current_rules_in_transaction(now=completed_at)
        conn.execute("DELETE FROM dialog_directory_staging WHERE generation=?", (generation,))
        conn.execute("DELETE FROM dialog_directory_baseline WHERE generation=?", (generation,))
        conn.execute("DELETE FROM dialog_directory_scheduled_baseline WHERE generation=?", (generation,))
        conn.execute("DELETE FROM dialog_directory_pins WHERE generation=?", (generation,))
        conn.execute("DELETE FROM dialog_directory_pin_snapshots WHERE generation=?", (generation,))
        request_profile_directory_pass(conn, account_id, generation)
        return True

    def _save_cursor(self, conn: sqlite3.Connection, cursor: DialogCursor, generation: int, account_id: int) -> None:
        require_write_transaction(conn)
        peer_json = _encode_input_peer(cursor)
        conn.execute(
            "UPDATE dialog_directory_state SET offset_date=?, offset_id=?, offset_peer=? "
            "WHERE singleton=1 AND account_id=? AND generation=?",
            (cursor.offset_date.isoformat(), cursor.offset_id, peer_json, account_id, generation),
        )

    @staticmethod
    def _staged_count(conn: sqlite3.Connection, generation: int) -> int:
        row = cast(
            tuple[object] | None,
            conn.execute("SELECT COUNT(*) FROM dialog_directory_staging WHERE generation=?", (generation,)).fetchone(),
        )
        return _required_int(row[0], "directory staged count") if row is not None else 0

    @staticmethod
    def _visible_count(conn: sqlite3.Connection) -> int:
        row = cast(
            tuple[object] | None,
            conn.execute(
                "SELECT COUNT(*) FROM dialogs d WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations l JOIN dialog_directory_state s ON s.singleton=1 AND s.account_id=l.account_id WHERE l.dialog_id=d.dialog_id AND l.state='not_returned')"
            ).fetchone(),
        )
        return _required_int(row[0], "directory visible count") if row is not None else 0

    @staticmethod
    def _load_state(conn: sqlite3.Connection) -> _DirectoryState:
        row = cast(
            tuple[object, ...] | None,
            conn.execute(
                "SELECT generation,status,ordinary_status,pinned_main_status,pinned_archive_status,offset_date,offset_id,offset_peer,"
                "observation_started_at,observation_completed_at,account_id,retry_at,reason FROM dialog_directory_state WHERE singleton=1"
            ).fetchone(),
        )
        if row is None:
            raise RuntimeError("canonical dialog directory state is missing")
        cursor = None
        cursor_error = False
        if row[1] != "invalid" and row[12] != "legacy_wrapper_cursor_unverified":
            try:
                cursor = _decode_cursor(row[5], row[6], row[7])
            except ValueError, TypeError, json.JSONDecodeError, RuntimeError:
                cursor_error = True
        return _DirectoryState(
            _required_int(row[0], "directory generation"),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
            cursor,
            _nullable_int(row[8]),
            _nullable_int(row[9]),
            _nullable_int(row[10]),
            _nullable_int(row[11]),
            str(row[12]) if row[12] is not None else None,
            cursor_error,
        )


class CanonicalDialogDirectoryDemandAdapter:
    """One durable lifecycle for bootstrap and recurring raw directory refresh."""

    demand_kind = DemandKind.DIALOG_BOOTSTRAP

    def __init__(self, directory: CanonicalDialogDirectory, conn: sqlite3.Connection) -> None:
        self._directory = directory
        self._conn = conn
        self._demand_sink: DemandOfferSink | None = None

    def bind_demand_sink(self, sink: DemandOfferSink) -> None:
        self._demand_sink = sink

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        return self._directory.status(now, self._conn, excluded=excluded)

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        if not isinstance(budget, RpcAttemptBudget):
            raise TypeError("budget must be an RpcAttemptBudget")
        selected = budget.selected
        if selected is None:
            raise ValueError("directory demand requires a selected revision")
        current = self.status(time.time())
        if current is None or current.selected != selected:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if budget.exhausted and not budget.can_prepare_retry:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        before = self._directory._load_state(self._conn)
        with durable_demand_context(self.demand_kind):
            with acquisition_context(AcquisitionKind.DIALOG_TRAVERSAL):
                with rpc_attempt_budget(budget):
                    with rpc_scope(TelegramRpcSource.DIALOG_SYNC):
                        successor = await self._directory.run_slice()
        if successor is _SavedRetry.RETRY:
            return SliceOutcome(selected, SliceOutcomeKind.RETRYABLE_FAILURE)
        if successor is None:
            return SliceOutcome(selected, SliceOutcomeKind.NO_PROGRESS)
        self._offer_after_publication(before)
        return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, successor)

    def _offer_after_publication(self, before: _DirectoryState) -> None:
        after = self._directory._load_state(self._conn)
        if (
            self._demand_sink is not None
            and after.status == "complete"
            and (before.status != "complete" or before.generation != after.generation)
        ):
            offer_durable_demand(self._demand_sink, DemandKind.FULL_SYNC_PAGE)


def _directory_work_revision(state: _DirectoryState) -> str:
    phase = next(
        (
            name
            for name, status in (
                ("pinned_main", state.pinned_main_status),
                ("pinned_archive", state.pinned_archive_status),
                ("ordinary", state.ordinary_status),
            )
            if status != "complete"
        ),
        "refresh",
    )
    cursor = state.cursor
    return repr(
        (
            state.generation,
            phase,
            None if cursor is None else (cursor.offset_date.isoformat(), cursor.offset_id, _encode_input_peer(cursor)),
        )
    )


def _retain_directory_observations(
    conn: sqlite3.Connection,
    account_id: int,
    facts: tuple[RawDialogFact, ...],
    order: int | None,
    observed_at: int | None,
) -> None:
    if order is None or observed_at is None:
        return
    identities = [
        identity
        for fact in facts
        if (
            identity := observe_dialog_identity(
                fact.entity, dialog_id=fact.dialog_id, source="directory", observed_at=observed_at
            )
        )
        is not None
    ]
    for identity in identities:
        retain_observed_identity(conn, account_id, identity, order)
    observe_identity_deletions(conn, account_id, identities, order, allow_catalog_creation=True)


def _stage_fact_orders(
    conn: sqlite3.Connection, generation: int, row: _StagedFact, observation_order: int | None
) -> None:
    order_assignments = ["observation_order=?"]
    order_values: list[int | None] = [observation_order]
    supplied_fields = (
        ("name", bool(row.identity_fields_observed & 1)),
        ("username", bool(row.identity_fields_observed & 2)),
        ("archived", True),
        ("unread_count", row.unread_count is not None),
        ("unread_mark", row.unread_mark is not None),
        ("mute_until", row.eligibility_mute_until is not None),
    )
    for field, supplied in supplied_fields:
        if supplied:
            order_assignments.append(f"{field}_observation_order=?")
            order_values.append(observation_order)
    conn.execute(
        "UPDATE dialog_directory_staging SET " + ",".join(order_assignments) + " WHERE generation=? AND dialog_id=?",
        (*order_values, generation, row.dialog_id),
    )


def _publish_staged_identities(conn: sqlite3.Connection, generation: int, inserted_ids: set[int]) -> None:
    rows = cast(
        list[_StagedIdentityRow],
        conn.execute(
            "SELECT dialog_id,name,username,type,identity_complete,snapshot_at,baseline_identity_revision,identity_fields_observed,joined_at,created_at "
            "FROM dialog_directory_staging WHERE generation=? AND identity_fields_observed<>0",
            (generation,),
        ).fetchall(),
    )
    for row in rows:
        dialog_id, _, _, _, _, _, baseline_revision, mask, _, _ = row
        expected_revision = (
            baseline_revision if baseline_revision is not None else (0 if dialog_id in inserted_ids else None)
        )
        if expected_revision is None or capture_identity_baseline(conn, dialog_id) != expected_revision:
            continue
        mask = _ordered_identity_mask(conn, generation, dialog_id, mask)
        publish_dialog_identity(
            conn,
            dialog_id,
            _staged_identity_observation(row, mask),
            expected_revision,
        )


def _staged_identity_observation(row: _StagedIdentityRow, mask: int) -> DialogIdentityObservation:
    dialog_id, name, username, raw_type, complete, observed_at, _, _, joined_at, created_at = row
    return DialogIdentityObservation(
        dialog_id=dialog_id,
        name=name if mask & 1 else IDENTITY_OMITTED,
        username=username if mask & 2 else IDENTITY_OMITTED,
        dialog_type=raw_type if mask & 4 else IDENTITY_OMITTED,
        complete=bool(complete) and (mask & 1 != 0) and (mask & 2 != 0) and (mask & 4 != 0),
        source="directory",
        observed_at=observed_at,
        joined_at=joined_at,
        created_at=created_at,
    )


def _ordered_identity_mask(conn: sqlite3.Connection, generation: int, dialog_id: int, mask: int) -> int:
    row = cast(
        tuple[int | None, int | None] | None,
        conn.execute(
            "SELECT name_observation_order,username_observation_order FROM dialog_directory_staging "
            "WHERE generation=? AND dialog_id=?",
            (generation, dialog_id),
        ).fetchone(),
    )
    assert row is not None
    for field, bit, order in (("name", 1, row[0]), ("username", 2, row[1])):
        if mask & bit and order is not None and not claim_dialog_fact(conn, dialog_id, field, order):
            existing = cast(
                tuple[int] | None,
                conn.execute(
                    "SELECT observation_order FROM dialog_fact_observations WHERE dialog_id=? AND field=?",
                    (dialog_id, field),
                ).fetchone(),
            )
            if existing is None or existing[0] != order:
                mask &= ~bit
    return mask


def _publish_ordered_scalar_facts(conn: sqlite3.Connection, generation: int) -> None:
    rows = cast(
        list[_StagedScalarRow],
        conn.execute(
            "SELECT staged.dialog_id,staged.snapshot_at,staged.archived,"
            "staged.unread_count,staged.unread_mark,staged.eligibility_mute_until,"
            "staged.archived_observation_order,staged.unread_count_observation_order,"
            "staged.unread_mark_observation_order,staged.mute_until_observation_order "
            "FROM dialog_directory_staging staged JOIN dialogs d ON d.dialog_id=staged.dialog_id "
            "WHERE staged.generation=? AND staged.observation_order IS NOT NULL",
            (generation,),
        ).fetchall(),
    )
    for (
        dialog_id,
        observed_at,
        archived,
        count,
        mark,
        mute_until,
        archive_order,
        count_order,
        mark_order,
        mute_order,
    ) in rows:
        if count_order is not None:
            apply_unread_facts(
                conn, dialog_id, observed_at=observed_at, unread_count=count, observation_order=count_order
            )
        if mark_order is not None:
            apply_unread_facts(conn, dialog_id, observed_at=observed_at, unread_mark=mark, observation_order=mark_order)
        if archive_order is not None and claim_dialog_fact(conn, dialog_id, "archived", archive_order):
            conn.execute("UPDATE dialogs SET archived=? WHERE dialog_id=?", (archived, dialog_id))
            conn.execute("UPDATE dialog_directory_facts SET archived=? WHERE dialog_id=?", (archived, dialog_id))
        if mute_order is not None and claim_dialog_fact(conn, dialog_id, "mute_until", mute_order):
            conn.execute("UPDATE dialog_directory_facts SET mute_until=? WHERE dialog_id=?", (mute_until, dialog_id))
        conn.execute(
            "UPDATE dialog_directory_facts SET unread=COALESCE((SELECT CASE "
            "WHEN unread_count>0 OR unread_mentions_count>0 OR unread_mark=1 THEN 1 "
            "WHEN unread_count IS NOT NULL AND unread_mark IS NOT NULL THEN 0 ELSE NULL END "
            "FROM dialogs WHERE dialog_id=?),unread) WHERE dialog_id=?",
            (dialog_id, dialog_id),
        )


def _publish_staged_read_cursors(conn: sqlite3.Connection, generation: int) -> None:
    rows = cast(
        list[tuple[int, int | None, int | None]],
        conn.execute(
            "SELECT dialog_id,read_inbox_max_id,read_outbox_max_id FROM dialog_directory_staging WHERE generation=?",
            (generation,),
        ).fetchall(),
    )
    for dialog_id, inbox, outbox in rows:
        if inbox is not None:
            apply_read_cursor(conn, dialog_id, "inbox", inbox)
        if outbox is not None:
            apply_read_cursor(conn, dialog_id, "outbox", outbox)


def _publish_directory_absence(conn: sqlite3.Connection, state: _DirectoryState, generation: int) -> None:
    require_write_transaction(conn)
    if state.observation_started_at is None or state.account_id is None:
        raise RuntimeError("complete directory generation has no account or observation start")
    conn.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "SELECT ?,baseline.dialog_id,CASE WHEN baseline.seen=1 THEN 'returned' ELSE 'not_returned' END,"
        "'completed_directory',?,? FROM dialog_directory_baseline baseline "
        "LEFT JOIN dialogs d ON d.dialog_id=baseline.dialog_id "
        "WHERE baseline.generation=? AND (d.dialog_id IS NULL OR (baseline.baseline_exists=1 AND d.revision=baseline.baseline_revision) OR baseline.seen=1) "
        "ON CONFLICT(account_id,dialog_id) DO UPDATE SET state=excluded.state,source=excluded.source,"
        "observed_at=excluded.observed_at,generation=excluded.generation",
        (state.account_id, state.observation_started_at, generation, generation),
    )
    conn.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "SELECT ?,dialog_id,'returned','completed_directory',?,? FROM dialog_directory_staging WHERE generation=? "
        "ON CONFLICT(account_id,dialog_id) DO UPDATE SET state=excluded.state,source=excluded.source,"
        "observed_at=excluded.observed_at,generation=excluded.generation",
        (state.account_id, state.observation_started_at, generation, generation),
    )


def _nullable_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _identity_is_complete(entity: object | None) -> bool:
    """Return whether this entity can authoritatively replace identity fields."""
    if isinstance(entity, types.User):
        return not bool(entity.min)
    if isinstance(entity, types.Chat):
        return True
    if isinstance(entity, types.Channel):
        return not bool(entity.min)
    return False


def _eligibility_category(entity: object | None) -> str | None:
    """Classify only flags whose source object is complete and authoritative."""
    category: str | None = None
    if not _identity_is_complete(entity):
        return category
    if isinstance(entity, types.User):
        if entity.bot is True:
            category = "bot"
        elif isinstance(entity.contact, bool):
            category = "contact" if entity.contact else "non_contact"
    elif isinstance(entity, types.Chat):
        category = "group"
    elif isinstance(entity, types.Channel):
        if entity.megagroup is True:
            category = "group"
        elif entity.broadcast is True:
            category = "broadcast"
    return category


def _three_valued_unread(raw: object) -> int | None:
    operands: list[bool | None] = []
    for field in ("unread_count", "unread_mentions_count"):
        value = _nullable_int(getattr(raw, field, None))
        operands.append(None if value is None else value > 0)
    mark = getattr(raw, "unread_mark", None)
    operands.append(mark if isinstance(mark, bool) else None)
    if any(operand is True for operand in operands):
        return 1
    if all(operand is False for operand in operands):
        return 0
    return None


def _mute_until(settings: object | None) -> int | None:
    value = getattr(settings, "mute_until", None)
    if isinstance(value, datetime):
        return int(value.timestamp())
    return _nullable_int(value)


def _state_wire(state: _DirectoryState) -> dict[str, object]:
    return {
        "generation": state.generation,
        "status": state.status,
        "reason": state.reason,
    }


def recover_invalid_generation_in_transaction(conn: sqlite3.Connection) -> dict[str, object]:
    """Explicitly replace only a semantic-invalid attempt on the daemon writer."""
    state = CanonicalDialogDirectory._load_state(conn)
    previous = _state_wire(state)
    if state.status != "invalid":
        return {"ok": False, "error": "dialog_directory_not_invalid", "state": previous}
    CanonicalDialogDirectory._start_generation(conn, state.generation + 1)
    current = CanonicalDialogDirectory._load_state(conn)
    return {"ok": True, "previous": previous, "current": _state_wire(current)}


def sync_active_generation_pins_from_publication(conn: sqlite3.Connection, folder_id: int) -> None:
    """Fence an active source against newer realtime pin membership and order."""
    require_write_transaction(conn)
    row = cast(
        tuple[int, str] | None,
        conn.execute("SELECT generation,status FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    if row is None or row[1] != "in_progress":
        return
    generation = int(cast(int, row[0]))
    if (
        conn.execute(
            "SELECT 1 FROM dialog_directory_pin_snapshots staged JOIN dialog_pin_snapshot_observations published "
            "ON published.folder_id=staged.folder_id WHERE staged.generation=? AND staged.folder_id=? "
            "AND published.observation_order<=staged.observation_order",
            (generation, folder_id),
        ).fetchone()
        is not None
    ):
        return
    conn.execute("DELETE FROM dialog_directory_pins WHERE generation=? AND folder_id=?", (generation, folder_id))
    conn.execute(
        "INSERT INTO dialog_directory_pins(generation,folder_id,dialog_id,position) "
        "SELECT ?,folder_id,dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=?",
        (generation, folder_id),
    )


def apply_active_generation_pin_delta(conn: sqlite3.Connection, folder_id: int, dialog_id: int, pinned: bool) -> None:
    """Apply a realtime single-peer pin delta to the active generation.

    The active generation is the source of truth while acquisition is in
    progress.  Reading the published relation here would discard pins already
    acquired by the in-flight generation.
    """
    require_write_transaction(conn)
    row = cast(
        tuple[object, object] | None,
        conn.execute("SELECT generation,status FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    if row is None or row[1] != "in_progress":
        return
    generation = int(cast(int, row[0]))
    if (
        conn.execute(
            "SELECT 1 FROM dialog_directory_pin_snapshots staged JOIN dialog_pin_observations delta "
            "ON delta.folder_id=staged.folder_id WHERE staged.generation=? AND staged.folder_id=? "
            "AND delta.dialog_id=? AND delta.observation_order<=staged.observation_order",
            (generation, folder_id, dialog_id),
        ).fetchone()
        is not None
    ):
        return
    current = _generation_pin_ids(conn, generation, folder_id)
    if pinned:
        current = [dialog_id, *(existing for existing in current if existing != dialog_id)]
    else:
        current = [existing for existing in current if existing != dialog_id]
    current = ordered_pin_overlay(conn, folder_id, current, _staged_pin_snapshot_order(conn, generation, folder_id))
    conn.execute(
        "DELETE FROM dialog_directory_pins WHERE generation=? AND folder_id=?",
        (generation, folder_id),
    )
    conn.executemany(
        "INSERT INTO dialog_directory_pins(generation,folder_id,dialog_id,position) VALUES (?,?,?,?)",
        [(generation, folder_id, current_id, position) for position, current_id in enumerate(current)],
    )


def _pin_fence_key(generation: int, folder_id: int) -> str:
    return f"dialog_directory_pin_fence:{generation}:{folder_id}"


def record_realtime_pin_fence(
    conn: sqlite3.Connection,
    folder_id: int,
    event: dict[str, object],
) -> None:
    """Record an in-flight pin event for the next source commit.

    Events and source RPC commits use separate connections and cannot share a
    Python flag.  This small durable fence keeps event ordering across that
    await boundary without changing the published schema.
    """
    require_write_transaction(conn)
    row = cast(
        tuple[object, object] | None,
        conn.execute("SELECT generation,status FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    if row is None or row[1] != "in_progress":
        return
    generation = int(cast(int, row[0]))
    key = _pin_fence_key(generation, folder_id)
    prior = cast(
        tuple[object] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key=?", (key,)).fetchone(),
    )
    events: list[dict[str, object]] = []
    if prior is not None and prior[0] is not None:
        decoded = cast(object, json.loads(str(cast(object, prior[0]))))
        if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
            raise RuntimeError("invalid dialog directory pin fence")
        events = cast(list[dict[str, object]], decoded)
    events.append(event)
    conn.execute(
        "INSERT OR REPLACE INTO daemon_state(key,value) VALUES (?,?)",
        (key, json.dumps(events, separators=(",", ":"))),
    )


def read_realtime_pin_fence(conn: sqlite3.Connection, generation: int, folder_id: int) -> list[dict[str, object]]:
    row = cast(
        tuple[object] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key=?", (_pin_fence_key(generation, folder_id),)).fetchone(),
    )
    if row is None or row[0] is None:
        return []
    decoded = cast(object, json.loads(str(cast(object, row[0]))))
    if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
        raise RuntimeError("invalid dialog directory pin fence")
    return cast(list[dict[str, object]], decoded)


def replace_active_generation_pins(
    conn: sqlite3.Connection, generation: int, folder_id: int, dialog_ids: list[int]
) -> None:
    require_write_transaction(conn)
    conn.execute(
        "DELETE FROM dialog_directory_pins WHERE generation=? AND folder_id=?",
        (generation, folder_id),
    )
    conn.executemany(
        "INSERT INTO dialog_directory_pins(generation,folder_id,dialog_id,position) VALUES (?,?,?,?)",
        [(generation, folder_id, dialog_id, position) for position, dialog_id in enumerate(dialog_ids)],
    )


def apply_realtime_pin_fence(
    conn: sqlite3.Connection, generation: int, folder_id: int, dialog_ids: list[int]
) -> list[int]:
    """Replay fenced realtime pin events onto an acquired RPC order."""
    current = list(dialog_ids)
    for event in read_realtime_pin_fence(conn, generation, folder_id):
        current = _apply_realtime_pin_fence_event(current, event)
    replace_active_generation_pins(conn, generation, folder_id, current)
    return current


def _apply_realtime_pin_fence_event(current: list[int], event: dict[str, object]) -> list[int]:
    kind = event.get("kind")
    if kind == "rewrite":
        return _pin_rewrite_from_fence(event)
    if kind == "delta":
        return _pin_delta_from_fence(current, event)
    raise RuntimeError("invalid dialog directory pin event fence")


def _pin_rewrite_from_fence(event: dict[str, object]) -> list[int]:
    raw_ids = event.get("dialog_ids")
    if not isinstance(raw_ids, list) or not all(isinstance(item, int) for item in raw_ids):
        raise RuntimeError("invalid dialog directory pin rewrite fence")
    return list(cast(list[int], raw_ids))


def _pin_delta_from_fence(current: list[int], event: dict[str, object]) -> list[int]:
    event_id = event.get("dialog_id")
    event_pinned = event.get("pinned")
    if not isinstance(event_id, int) or not isinstance(event_pinned, bool):
        raise RuntimeError("invalid dialog directory pin delta fence")
    if event_pinned:
        return [event_id, *(existing for existing in current if existing != event_id)]
    return [existing for existing in current if existing != event_id]


def _commit_pinned_generation(
    conn: sqlite3.Connection,
    generation: int,
    folder_id: int,
    rpc_ids: list[int],
    *,
    observation_order: int | None = None,
) -> None:
    if observation_order is not None:
        conn.execute(
            "INSERT INTO dialog_directory_pin_snapshots(generation,folder_id,observation_order) VALUES (?,?,?) "
            "ON CONFLICT(generation,folder_id) DO UPDATE SET observation_order=excluded.observation_order",
            (generation, folder_id, observation_order),
        )
        current = ordered_pin_overlay(conn, folder_id, rpc_ids, observation_order)
        for event in read_realtime_pin_fence(conn, generation, folder_id):
            if "observation_order" not in event:
                current = _apply_realtime_pin_fence_event(current, event)
        replace_active_generation_pins(conn, generation, folder_id, current)
        return
    fence_events = read_realtime_pin_fence(conn, generation, folder_id)
    if fence_events:
        apply_realtime_pin_fence(conn, generation, folder_id, rpc_ids)
    else:
        # No realtime writer published this source during the request, so this
        # RPC is the authoritative, replaceable source order.
        replace_active_generation_pins(conn, generation, folder_id, rpc_ids)


def _generation_pin_ids(conn: sqlite3.Connection, generation: int, folder_id: int) -> list[int]:
    rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT dialog_id FROM dialog_directory_pins WHERE generation=? AND folder_id=? ORDER BY position,dialog_id",
            (generation, folder_id),
        ).fetchall(),
    )
    return [dialog_id for (dialog_id,) in rows]


def _staged_pin_snapshot_order(conn: sqlite3.Connection, generation: int, folder_id: int) -> int | None:
    row = cast(
        tuple[int] | None,
        conn.execute(
            "SELECT observation_order FROM dialog_directory_pin_snapshots WHERE generation=? AND folder_id=?",
            (generation, folder_id),
        ).fetchone(),
    )
    return None if row is None else row[0]


def _publish_generation_pin_snapshots(conn: sqlite3.Connection, generation: int) -> None:
    snapshots = cast(
        list[tuple[int, int]],
        conn.execute(
            "SELECT folder_id,observation_order FROM dialog_directory_pin_snapshots WHERE generation=?", (generation,)
        ).fetchall(),
    )
    for folder_id, order in snapshots:
        current = claim_pin_snapshot(conn, folder_id, order, _generation_pin_ids(conn, generation, folder_id))
        if current is None:
            rows = cast(
                list[tuple[int]],
                conn.execute(
                    "SELECT dialog_id FROM dialog_directory_published_pins WHERE folder_id=? ORDER BY position",
                    (folder_id,),
                ).fetchall(),
            )
            current = [dialog_id for (dialog_id,) in rows]
        replace_active_generation_pins(conn, generation, folder_id, current)


def _insert_realtime_eligibility(
    conn: sqlite3.Connection,
    dialog_id: int,
    supplied: tuple[str | None, int | None, int | None, int | None],
    observed_at: int,
) -> None:
    require_write_transaction(conn)
    conn.execute(
        "INSERT INTO dialog_directory_facts(dialog_id,category,archived,unread,mute_until,observed_at) VALUES (?,?,?,?,?,?)",
        (dialog_id, *supplied, observed_at),
    )


def _merge_realtime_eligibility(
    conn: sqlite3.Connection,
    dialog_id: int,
    supplied: tuple[str | None, int | None, int | None, int | None],
    prior: tuple[str | None, int | None, int | None, int | None, int | None],
    observed_at: int,
) -> bool:
    require_write_transaction(conn)
    values: tuple[str | None, int | None, int | None, int | None] = (
        supplied[0] if supplied[0] is not None else prior[0],
        supplied[1] if supplied[1] is not None else prior[1],
        supplied[2] if supplied[2] is not None else prior[2],
        supplied[3] if supplied[3] is not None else prior[3],
    )
    if values == prior[:4]:
        return False
    retained = any(new is None and old is not None for new, old in zip(supplied, prior[:4], strict=True))
    boundary = min(prior[4], observed_at) if retained and prior[4] is not None else observed_at
    conn.execute(
        "UPDATE dialog_directory_facts SET category=?,archived=?,unread=?,mute_until=?,observed_at=? WHERE dialog_id=?",
        (*values, boundary, dialog_id),
    )
    return True


def apply_realtime_eligibility(  # noqa: PLR0913
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    observed_at: int,
    category: str | None = None,
    archived: int | None = None,
    unread: int | None = None,
    mute_until: int | None = None,
    observation_order: int | None = None,
) -> int:
    """Merge a partial realtime eligibility observation without renewing retained facts."""
    require_write_transaction(conn)
    if archived is not None and not claim_dialog_fact(conn, dialog_id, "archived", observation_order):
        archived = None
    if mute_until is not None and not claim_dialog_fact(conn, dialog_id, "mute_until", observation_order):
        mute_until = None
    if archived is not None:
        conn.execute("UPDATE dialogs SET archived=? WHERE dialog_id=? AND archived<>?", (archived, dialog_id, archived))
    supplied = (category, archived, unread, mute_until)
    if all(value is None for value in supplied):
        return 0
    prior = cast(
        tuple[str | None, int | None, int | None, int | None, int | None] | None,
        conn.execute(
            "SELECT category,archived,unread,mute_until,observed_at FROM dialog_directory_facts WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    if prior is None:
        _insert_realtime_eligibility(conn, dialog_id, supplied, observed_at)
    elif not _merge_realtime_eligibility(conn, dialog_id, supplied, prior, observed_at):
        return 0
    conn.execute("UPDATE dialogs SET revision=revision+1 WHERE dialog_id=?", (dialog_id,))
    return 1


def clear_realtime_mute(conn: sqlite3.Connection, dialog_id: int, *, observed_at: int) -> int:
    """Clear a realtime mute fact while fencing an in-flight directory snapshot."""
    require_write_transaction(conn)
    if not claim_dialog_fact(conn, dialog_id, "mute_until"):
        return 0
    cursor = conn.execute(
        "UPDATE dialog_directory_facts SET mute_until=NULL, "
        "observed_at=CASE WHEN observed_at IS NULL THEN ? ELSE MIN(observed_at,?) END "
        "WHERE dialog_id=? AND mute_until IS NOT NULL",
        (observed_at, observed_at, dialog_id),
    )
    if cursor.rowcount:
        conn.execute("UPDATE dialogs SET revision=revision+1 WHERE dialog_id=?", (dialog_id,))
    return cursor.rowcount


def _account_id_from_profile(profile: object) -> int:
    account_id = getattr(profile, "id", None)
    if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
        raise RuntimeError("directory requires an authenticated account id")
    return account_id


def _encode_input_peer(cursor: DialogCursor) -> str:
    peer = cursor.offset_peer
    if isinstance(peer, InputPeerUser):
        payload = {"kind": "user", "id": peer.user_id, "access_hash": peer.access_hash}
    elif isinstance(peer, InputPeerChat):
        payload = {"kind": "chat", "id": peer.chat_id}
    elif isinstance(peer, InputPeerChannel):
        payload = {"kind": "channel", "id": peer.channel_id, "access_hash": peer.access_hash}
    elif isinstance(peer, InputPeerSelf):
        payload = {"kind": "self"}
    else:
        raise ValueError("directory cursor must use a reconstructible peer")
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _decode_cursor(raw_date: object, raw_id: object, raw_peer: object) -> DialogCursor | None:
    offset_id = _required_int(raw_id, "cursor offset id")
    if raw_date is None and raw_peer is None and offset_id == 0:
        return None
    if not isinstance(raw_date, str) or not isinstance(raw_peer, str):
        raise RuntimeError("directory cursor is not reconstructible")
    payload = cast(dict[str, object], json.loads(raw_peer))
    kind = payload.get("kind")
    if kind == "self":
        peer = InputPeerSelf()
    else:
        peer_id = _required_int(payload.get("id"), "cursor peer id")
        if kind == "user":
            peer = InputPeerUser(peer_id, _required_int(payload.get("access_hash"), "cursor access hash"))
        elif kind == "chat":
            peer = InputPeerChat(peer_id)
        elif kind == "channel":
            peer = InputPeerChannel(peer_id, _required_int(payload.get("access_hash"), "cursor access hash"))
        else:
            raise RuntimeError("directory cursor has an unknown peer kind")
    return DialogCursor(datetime.fromisoformat(raw_date), offset_id, peer)


def _required_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise RuntimeError(f"{label} is invalid")
    return int(value)
