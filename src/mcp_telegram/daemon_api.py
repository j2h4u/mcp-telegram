"""Daemon API server — Unix socket request dispatcher.

DaemonAPIServer listens on a Unix domain socket and handles seventeen methods:
  - list_messages: read from sync.db (synced dialogs) or Telegram (on-demand)
  - search_messages: FTS5 stemmed full-text search against messages_fts
  - trace_account_messages: observable authored-message evidence for one account
  - list_dialogs: canonical local dialog list enriched with sync_status
  - list_topics: retained local topic facts and catalog coverage
  - get_me: current user info via Telegram API
  - mark_dialog_for_sync: add/remove dialog from sync scope
  - get_sync_status: sync status and message statistics for a dialog
  - list_conversation_changes: durable edits, deletions, and access changes
  - get_entity_info: type-tagged entity profile, DB-first with configured entity-detail TTL
  - list_unread_messages: prioritized unread messages across dialogs
  - record_telemetry: write telemetry event to sync.db
  - get_usage_stats: read usage statistics from sync.db
  - upsert_entities: batch upsert entities into sync.db
  - resolve_entity: fuzzy entity resolution from sync.db
  - get_dialog_stats: aggregate analytics (reactions, mentions, hashtags, forwards) for a synced dialog
  - submit_feedback: write a feedback row to feedback.db

Protocol: newline-delimited JSON (one request line → one response line).

Dialog name resolution: when dialog_id is absent or 0 and a "dialog" string
is present, _resolve_dialog_name() resolves it from the canonical local dialog
directory. Dialog selectors are resolved locally without identity RPCs.

Architecture:
- One DaemonAPIServer instance is created per daemon run; it holds a
  reference to the long-lived sqlite3.Connection and TelegramClient.
- handle_client() is passed directly to asyncio.start_unix_server().
- Formatting (format_messages) stays on the MCP server side — the daemon
  returns raw row dicts that the MCP tools format.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import dataclasses
import json
import logging
import re
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, SupportsIndex, cast

from telethon import utils as telethon_utils  # type: ignore[import-untyped]

from . import daemon_activity_stats as _activity_stats
from .auth_scope import TelegramAuthScope
from .conversation_changes import ConversationChangesTokenCodec, query_conversation_changes
from .daemon_account_trace import (
    DaemonAccountTraceDeps,
    DaemonAccountTraceService,
)
from .daemon_dialog_queries import (
    _COUNT_SYNCED_MESSAGES_SQL,
    _GET_SYNC_STATUS_SQL,
    _LATEST_RETAINED_MESSAGE_SQL,
    _LIST_TOPICS_SQL,
)
from .daemon_entity_info import DaemonEntityInfoService
from .daemon_ipc import write_response
from .demand_wiring import DemandOfferSink, offer_durable_demand
from .dialog_directory import recover_invalid_generation_in_transaction
from .dialog_directory_coverage import (
    DialogDirectoryCoverage,
    classify_directory_coverage,
    read_dialog_directory_coverage,
)
from .dialog_identity import read_automatic_group_metadata, read_dialog_identities, read_local_dialog_identities
from .dialog_selector import SELF_DIALOG_ALIASES, DialogSelector, DialogSelectorError, required_dialog_selector
from .drafts.read_service import read_draft_request
from .entity_profile.ports import (
    ChannelProfilePort,
    ChatAvatarHistoryPort,
    GroupProfilePort,
    ProfilePairObservationHook,
    UserAvatarHistoryPort,
    UserProfilePort,
)
from .entity_profile.refresh import RefreshLimits
from .entity_profile.repository import EntityProfileRepository
from .entity_store import EntitySnapshot, upsert_entity_snapshots
from .flood import TelegramRpcThrottled
from .folders.read_model import folder_snapshot, folder_summaries
from .history_enrollment import (
    EnrollmentOutcome,
    disable_history,
    enable_history,
    read_intent,
)
from .local_entity_username import local_username_candidates
from .mention_matcher import MentionProfile
from .mention_query import MentionAccess, parse_mentions_request, query_mentions
from .message_images.contracts import ImageReadResult, sniff_inline_image_mime
from .models import DialogType, ReadMessage
from .profile_service_owner import ProfileIdentity, ProfileServiceOwner
from .reading import ReadingDeps, ReadingService
from .request_timing import (
    TIMING_KIND,
    DaemonRequestTiming,
    SelectorTiming,
    current_timing,
    is_valid_operation_id,
    is_valid_request_id,
    standalone_operation_id,
    standalone_request_id,
    timing_context,
    timing_phase,
)
from .runtime_observations import (
    RuntimeObservationPolicy,
    RuntimeObservationSink,
    tool_telemetry_identity,
)
from .sqlite_writer import SQLiteWriter
from .sync_db import open_sync_db_reader
from .sync_read_model import (
    DM_DELETION_RECONCILIATION_STATE_KEY,
    AutomaticGroupFacts,
    InvalidDmDeletionCheckpointError,
    SyncStatus,
    automatic_group_status,
    build_sync_read_model,
    decode_dm_deletion_checkpoint,
    dm_deletion_reconciliation_is_blocked,
    history_sync_state,
)
from .sync_transactions import read_snapshot, write_transaction
from .telegram_demand import AcquisitionKind, RpcAttemptBudget, demand_context
from .telegram_demand_progress import WorkRevision
from .telegram_rpc_consumers import DemandKind
from .telegram_rpc_scheduler import (
    RpcAdmissionError,
    RpcAdmissionExpiredError,
    RpcAdmissionSaturatedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcSource,
    UnclassifiedTelegramRpcError,
    rpc_attempt_budget,
    rpc_scope,
)
from .topics.catalog import TopicCatalogRepository

_CHANNEL_MARK_OFFSET = 1_000_000_000_000
_MAX_DELETION_TARGETS = 99
_DIRECTORY_AUDIT_KEYS = (
    "navigation",
    "order",
    "dialog_type",
    "last_message_since_utc",
    "last_message_until_utc",
    "first_message_since_utc",
    "first_message_until_utc",
    "last_message_direction",
)


def _valid_message_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**31


def _valid_channel_deletion_request(dialog_id: object, ids: object, control: object) -> bool:
    if type(dialog_id) is not int or not -(2**63) <= dialog_id < -_CHANNEL_MARK_OFFSET:
        return False
    if not _valid_message_id(control):
        return False
    if not isinstance(ids, list) or not 1 <= len(ids) <= _MAX_DELETION_TARGETS:
        return False
    return all(_valid_message_id(value) for value in ids) and control not in ids and len(set(ids)) == len(ids)


def _deletion_verification_response(result: dict[str, object], count: int) -> dict[str, object]:
    requested, confirmed, not_marked = (result.get(key) for key in ("requested", "newly_marked", "not_marked"))
    if not all(type(value) is int for value in (requested, confirmed, not_marked)):
        return {"ok": False, "error": "verification_failed", "message": "Verification result is invalid."}
    requested, confirmed, not_marked = cast(int, requested), cast(int, confirmed), cast(int, not_marked)
    if requested != count or min(confirmed, not_marked) < 0 or confirmed + not_marked != requested:
        return {"ok": False, "error": "verification_failed", "message": "Verification result is invalid."}
    return {"ok": True, "data": {"requested": requested, "newly_marked": confirmed, "not_marked": not_marked}}


def _dm_deletion_reconciliation_is_blocked(conn: sqlite3.Connection) -> bool:
    row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT value FROM daemon_state WHERE key = ?",
            (DM_DELETION_RECONCILIATION_STATE_KEY,),
        ).fetchone(),
    )
    try:
        state = decode_dm_deletion_checkpoint(row)
    except InvalidDmDeletionCheckpointError:
        return True
    return dm_deletion_reconciliation_is_blocked(state)


# Entity / telemetry SQL
_ALL_ENTITY_NAMES_SQL = "SELECT id, name FROM entities WHERE name IS NOT NULL"
_ALL_ENTITY_NAMES_NORMALIZED_SQL = "SELECT id, name_normalized FROM entities WHERE name_normalized IS NOT NULL"
_TELEMETRY_OUTCOMES = frozenset({"success", "tool_error", "validation_error", "exception", "cancelled"})
_TELEMETRY_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_EXPORT_STACK_FRAMES = 20
_EXPORT_LOOP_STALL_SECONDS = 10


def _export_loop_stack(thread_id: int) -> str:
    """Bounded function/line stack only: no source lines, locals or message data."""
    frame = sys._current_frames().get(thread_id)
    stack: list[str] = []
    while frame is not None and len(stack) < _EXPORT_STACK_FRAMES:
        stack.append(f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return " <- ".join(stack)


def _export_response_metadata(response: Mapping[str, object]) -> dict[str, object]:
    data = response.get("data")
    detail = data if isinstance(data, dict) else {}
    result: dict[str, object] = {}
    for field in ("error", "reason", "status"):
        value = response.get(field, detail.get(field))
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value):
            result[field] = value
    retry_after = response.get("retry_after")
    if type(retry_after) in (int, float) and 0 <= cast(float, retry_after) < 2**31:
        result["retry_after"] = retry_after
    return result


def _export_observation_payload(
    req: Mapping[str, object],
    timing: DaemonRequestTiming,
    response: Mapping[str, object] | None,
    *,
    cancelled: bool,
) -> dict[str, object]:
    from .chat_export import EXPORT_OPERATION_SECONDS

    operation = req.get("operation")
    payload: dict[str, object] = {
        "method": "export_chat",
        "operation": operation
        if operation in ("open", "history", "reactions", "participant", "topic", "admin_log")
        else "invalid",
        "request_id": timing.request_id,
        "operation_id": timing.operation_id,
        "outcome": "started"
        if response is None
        else "cancelled"
        if cancelled
        else "success"
        if response.get("ok")
        else "failed",
        "duration_ms": round(timing.duration_ms(), 3),
        "rpc_admission_ms": timing.phases.get("rpc_admission"),
        "rpc_execution_ms": timing.phases.get("rpc_execution"),
        "rpc_attempts": timing.rpc_attempts,
    }
    for field in ("dialog_id", "message_id", "user_id", "topic_id", "before_id", "min_id", "upper_id"):
        value = req.get(field)
        if type(value) is int and -(2**63) < value < 2**63:
            payload[field] = value
    if response is not None:
        payload.update(_export_response_metadata(response))
        payload["deadline_exceeded"] = timing.duration_ms() > EXPORT_OPERATION_SECONDS * 1000
    return payload


@contextmanager
def _preserve_or_rpc_scope(
    source: TelegramRpcSource,
    *,
    acquisition_kind: AcquisitionKind | None = None,
) -> Iterator[None]:
    """Classify direct calls and refine, but never replace, an active root."""
    with rpc_scope(source, acquisition_kind=acquisition_kind):
        yield


def _rpc_busy_response() -> dict[str, object]:
    """Project recoverable admission pressure without exposing scheduler internals."""
    return {
        "ok": False,
        "error": "telegram_rpc_busy",
        "message": "Telegram request capacity is currently busy; retry shortly or narrow the request.",
        "retryable": True,
        "required_action": "Retry shortly, or narrow the request scope.",
    }


def _account_protection_error() -> dict[str, object]:
    """Project a latched acquisition outcome without inventing a retry deadline."""
    return {
        "ok": False,
        "error": "flood_wait_kill_switch_open",
        "message": "Telegram acquisition is blocked by account protection.",
        "required_action": "manual_operator_recovery",
        "retryable": False,
    }


def _account_recovery_context(reason: object, history_count: object) -> str:
    context = (
        "A Telegram request has no confirmed response; its effects and any rate limit are unknown. "
        "Background acquisition is blocked. "
        if reason == "unresolved_outbound_outcome"
        else "Background Telegram acquisition is blocked by account protection. "
    )
    context += "Local reads remain available; check source and coverage. New data may be limited. "
    if type(history_count) is int and history_count > 0:
        context += "Historical unknown outcomes remain recorded and do not themselves block acquisition. "
    return context


def _account_recovery_notice(automatic: object, reason: object, history_count: object = None) -> tuple[str, str]:
    context = _account_recovery_context(reason, history_count)
    if isinstance(automatic, dict) and automatic.get("enabled") is True:
        state = automatic.get("state")
        if state == "reconciling":
            return "automatic", context + "Automatic recovery is reconciling the current protection."
        if automatic.get("phase") == "fencing" and automatic.get("eligible") is True:
            return (
                "automatic",
                context + "Automatic recovery is preparing; consult its status for eligibility and blocks.",
            )
        if state == "waiting":
            if automatic.get("next_trial_at_utc") is not None:
                return (
                    "automatic",
                    context + "An automatic trial is scheduled; its time is conditional, not a recovery ETA.",
                )
            return "automatic", context + "Automatic recovery is waiting; no next trial time is available."
        if state in {"trial", "stability"}:
            return (
                "automatic",
                context + "Automatic recovery is in progress; consult its status for eligibility and blocks.",
            )
    return "manual", context + "Recovery requires operator action."


def _rpc_admission_response(error: RpcAdmissionError) -> dict[str, object] | None:
    """Project typed pre-transport admission rejection."""
    if not isinstance(error, (RpcAdmissionSaturatedError, RpcAdmissionExpiredError)):
        return None
    return _rpc_busy_response()


def _telemetry_input_error(message: str) -> dict[str, object]:
    return {"ok": False, "error": "invalid_input", "message": message}


def _operation_id_or_error(value: object) -> str | dict[str, object]:
    if value is None:
        return standalone_operation_id(None)
    if not is_valid_operation_id(value):
        return {"ok": False, "error": "invalid_operation_id", "message": "operation_id is invalid"}
    return cast(str, value)


def _request_id_or_error(value: object) -> str | dict[str, object] | None:
    if value is None:
        return None
    if not is_valid_request_id(value):
        return {"ok": False, "error": "invalid_request_id", "message": "request_id is invalid"}
    return cast(str, value)


def _served_source(response: Mapping[str, object]) -> str:
    data = response.get("data")
    if isinstance(data, Mapping):
        source = data.get("source")
        if source in {
            "sync_db",
            "scheduled_messages",
            "draft_current",
            "sync_db+scheduled_messages",
            "sync_db+scheduled_messages+draft_current",
        }:
            return "local"
        if source == "telegram":
            return "telegram"
    return "unknown" if response.get("ok") else "error"


def _normalize_telemetry_outcome(event: dict[str, object]) -> tuple[str, str | None] | dict[str, object]:
    raw_outcome = event.get("outcome")
    if raw_outcome is None:
        raw_outcome = "exception" if event.get("error_type") is not None else "success"
    if not isinstance(raw_outcome, str) or raw_outcome not in _TELEMETRY_OUTCOMES:
        return _telemetry_input_error("outcome is invalid")
    raw_error_code = event.get("error_code")
    if raw_outcome == "success":
        normalized_error_code = None
    elif isinstance(raw_error_code, str) and _TELEMETRY_ERROR_CODE_RE.fullmatch(raw_error_code):
        normalized_error_code = raw_error_code
    else:
        normalized_error_code = raw_outcome if raw_outcome != "tool_error" else "tool_error"
    return raw_outcome, normalized_error_code


def _normalize_telemetry_event(
    req: dict[str, object],
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    event_obj = req.get("event")
    if not isinstance(event_obj, dict):
        return None, _telemetry_input_error("event must be a JSON object")
    event = dict(cast(Mapping[str, object], event_obj))
    tool_name = event.get("tool_name", "")
    if not isinstance(tool_name, str) or len(tool_name) > _TELEMETRY_TOOL_NAME_MAX_LEN:
        return None, _telemetry_input_error("tool_name must be a string (max 200 chars)")
    event["tool_name"] = tool_name
    operation_id = event.get("operation_id")
    if operation_id is not None and not is_valid_operation_id(operation_id):
        return None, _telemetry_input_error("operation_id is invalid")
    event["tool_capability"], event["contract_version"] = tool_telemetry_identity(tool_name)
    return event, None


def _mcp_timing_payload(event: Mapping[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {"timing_scope": "mcp_call"}
    for field in ("primary_duration_ms", "account_protection_ms"):
        value = event.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= sys.float_info.max:
            payload[field] = value
    return payload


class TelemetryPolicy(Protocol):
    """Typed telemetry policy retained at the daemon composition boundary."""

    @property
    def retention_ttl_seconds(self) -> int: ...

    @property
    def runtime_observations(self) -> RuntimeObservationPolicy: ...


class AutomaticGroupPolicy(Protocol):
    @property
    def max_members(self) -> int: ...

    @property
    def recent_days(self) -> int: ...


@dataclasses.dataclass(frozen=True, slots=True)
class DaemonApiPolicy:
    """Operator-controlled cache and retention policy supplied by the daemon root."""

    read_at_ttl_seconds: int
    deleted_message_visibility_seconds: int
    entity_detail_ttl_seconds: int
    user_directory_ttl_seconds: int
    group_directory_ttl_seconds: int
    resolver_enrichment_ttl_seconds: int
    folder_snapshot_stale_after_seconds: int
    telemetry: TelemetryPolicy
    slow_request_seconds: float
    draft_response_budget_bytes: int
    entity_profile: RefreshLimits
    context_messages: int
    mention_profiles: tuple[MentionProfile, ...]
    full_user_pair_enabled: bool = False
    automatic_group_history: AutomaticGroupPolicy | None = None


def _automatic_group_type(value: object) -> bool | None:
    if not isinstance(value, str) or value == DialogType.UNKNOWN.value:
        return None
    if value in {DialogType.GROUP.value, DialogType.SUPERGROUP.value, DialogType.FORUM.value}:
        return True
    if value in {item.value for item in DialogType}:
        return False
    return None


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(cast(int | str, value))
    except TypeError, ValueError:
        return default


from .feedback_service import FeedbackService


class _LoggerLike(Protocol):
    def debug(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def info(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def warning(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def error(self, msg: str, *_args: object, **_kwargs: object) -> None: ...

    def exception(self, msg: str, *_args: object, **_kwargs: object) -> None: ...


class DaemonClientLike(Protocol):
    async def get_entity(self, entity_id: str | int) -> object: ...

    async def get_me(self) -> object | None: ...

    async def get_input_entity(self, dialog_id: int) -> object: ...

    async def get_messages(self, entity: object, ids: list[int]) -> object: ...

    def iter_messages(self, dialog_id: int, **kwargs: object) -> AsyncIterator[object]: ...

    async def __call__(self, request: object) -> object: ...


class DraftCommands(Protocol):
    async def execute(self, request: Mapping[str, object]) -> dict[str, object]: ...


class DaemonHealthStatus(Protocol):
    """Daemon-wide operational health gate exposed to the API boundary."""

    @property
    def open(self) -> bool: ...

    @property
    def reason(self) -> str | None: ...

    @property
    def opened_at(self) -> int | None: ...

    def detail(self) -> str: ...


class _HealthyDaemonStatus:
    @property
    def open(self) -> bool:
        return False

    @property
    def reason(self) -> None:
        return None

    @property
    def opened_at(self) -> None:
        return None

    def detail(self) -> str:
        return "daemon health gate is closed"


def _healthy_daemon_status() -> DaemonHealthStatus:
    return _HealthyDaemonStatus()


type _DispatchHandler = Callable[
    [dict[str, object]],
    Awaitable[dict[str, object]] | dict[str, object],
]

_NATIVE_WRITE_HANDLERS: dict[str, Callable[[DaemonAPIServer], _DispatchHandler]] = {
    "manage_draft": lambda api: api._manage_draft,
    "manage_scheduled_message": lambda api: api._manage_scheduled_message,
    "manage_folder": lambda api: api._manage_folder,
    "manage_contact_note": lambda api: api._manage_contact_note,
    "manage_contact": lambda api: api._manage_contact,
}


if TYPE_CHECKING:
    from .daemon_account_trace import _AccountTraceClientLike
    from .daemon_account_trace import _LoggerLike as AccountTraceLoggerLike
    from .inbox_projection import InboxProjectionOptions
    from .pagination import HistoryDirection
else:
    _AccountTraceClientLike = object
    AccountTraceLoggerLike = object

# Phase 39.2 §Key technical decisions: per-message TTL for JIT reactions freshen-on-read.
# Amortizes rapid paginated reads on the same ids; live events catch most mutations.
_TELEMETRY_TOOL_NAME_MAX_LEN = 200
_UPSERT_ENTITIES_MAX_LEN = 10000


from .resolver import (
    Candidates,
    MatchInfo,
    NotFound,
    Resolved,
    ResolverEnrichmentPolicy,
    _fuzzy_resolve,
    _parse_tme_link,
    apply_disambiguation_hint,
    latinize,
)
from .resolver import (
    resolve as resolve_entity_sync,
)

logger = logging.getLogger(__name__)

type _DialogMetadata = Mapping[int, bool]
type _DialogDirectoryResult = tuple[
    dict[int, str],
    dict[int, str],
    dict[int, str],
    dict[int, str],
    dict[int, str],
    set[int],
]


class ResolvedDialogId(int):
    """An int-compatible dialog id carrying the local directory receipt."""

    coverage: DialogDirectoryCoverage

    def __new__(cls, entity_id: int, coverage: DialogDirectoryCoverage) -> ResolvedDialogId:
        value = cast(ResolvedDialogId, int.__new__(cls, entity_id))
        value.coverage = coverage
        return value

    def __reduce_ex__(
        self, protocol: SupportsIndex
    ) -> tuple[type[ResolvedDialogId], tuple[int, DialogDirectoryCoverage]]:
        """Preserve the receipt when ``copy.deepcopy`` crosses message storage."""
        del protocol
        return type(self), (int(self), self.coverage)


def _selector_dialog_name(entity_id: int, dialog_name: str | None, entity_name: object) -> str | None:
    name = dialog_name or (entity_name if isinstance(entity_name, str) else None)
    if entity_id == 0 or not isinstance(name, str) or not name.strip():
        return None
    return name


@dataclasses.dataclass(slots=True)
class _LocalDialogDirectory:
    """Mutable assembly state for one local selector directory snapshot."""

    names: dict[int, str] = dataclasses.field(default_factory=dict)
    normalized: dict[int, str] = dataclasses.field(default_factory=dict)
    fuzzy_names: dict[int, str] = dataclasses.field(default_factory=dict)
    fuzzy_normalized: dict[int, str] = dataclasses.field(default_factory=dict)
    entity_types: dict[int, str] = dataclasses.field(default_factory=dict)
    ineligible_ids: set[int] = dataclasses.field(default_factory=set)

    @classmethod
    def from_metadata(cls, metadata: _DialogMetadata) -> _LocalDialogDirectory:
        return cls(ineligible_ids={entity_id for entity_id, eligible in metadata.items() if not eligible})

    def add(
        self,
        entity_id: int,
        *,
        stored_name: object,
        stored_type: str | None,
        dialog_metadata: _DialogMetadata,
    ) -> None:
        eligible = dialog_metadata.get(entity_id, True)
        if not eligible:
            return
        name = _selector_dialog_name(entity_id, None, stored_name)
        if name is None:
            return
        self.names[entity_id] = name
        self.normalized[entity_id] = latinize(name)
        if stored_type is not None:
            self.entity_types[entity_id] = stored_type
        if entity_id in dialog_metadata:
            self.fuzzy_names[entity_id] = name
            self.fuzzy_normalized[entity_id] = latinize(name)

    def result(self) -> _DialogDirectoryResult:
        return (
            self.names,
            self.normalized,
            self.fuzzy_names,
            self.fuzzy_normalized,
            self.entity_types,
            self.ineligible_ids,
        )


_current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_request_id",
    default=None,
)
_selector_timing: contextvars.ContextVar[SelectorTiming | None] = contextvars.ContextVar(
    "selector_timing", default=None
)


@dataclasses.dataclass(frozen=True, slots=True)
class _ResolverEntityCache:
    """SQLite-backed view of durable local entity identity facts."""

    conn: sqlite3.Connection

    def get(self, entity_id: int, ttl_seconds: int) -> Mapping[str, object] | None:
        del ttl_seconds  # The resolver protocol's age limit cannot expire canonical identity.
        row = cast(
            tuple[str | None, str | None] | None,
            self.conn.execute(
                "SELECT username, type FROM entities WHERE id = ?",
                (entity_id,),
            ).fetchone(),
        )
        if row is None:
            return None
        return {"username": row[0], "type": row[1]}

    def get_by_username(self, username: str) -> tuple[int, str] | None:
        ids = local_username_candidates(self.conn, username)
        if len(ids) != 1:
            return None
        row = cast(
            tuple[str | None] | None, self.conn.execute("SELECT name FROM entities WHERE id = ?", (ids[0],)).fetchone()
        )
        assert row is not None
        return (ids[0], str(row[0] or f"@{username}"))


_DATABASE_LIST_NAME_INDEX = 1
_DATABASE_LIST_PATH_INDEX = 2


def request_log_suffix() -> str:
    """Return ' request_id=X' suffix for log lines, or empty string."""
    rid = _current_request_id.get()
    return f" request_id={rid}" if rid else ""


def _clamp(value: int, low: int, high: int) -> int:
    """Clamp *value* to the inclusive range [low, high]."""
    return max(low, min(value, high))


def _sync_db_path_from_connection(conn: sqlite3.Connection) -> Path | None:
    rows = cast(Sequence[Sequence[object]], conn.execute("PRAGMA database_list").fetchall())
    for values in rows:
        if len(values) > _DATABASE_LIST_PATH_INDEX and values[_DATABASE_LIST_NAME_INDEX] == "main":
            db_path = values[_DATABASE_LIST_PATH_INDEX]
            if db_path:
                return Path(str(db_path))
    return None


def _resolve_sync_db_path(conn: sqlite3.Connection, explicit_path: Path | None) -> Path | None:
    if explicit_path is not None:
        return explicit_path
    return _sync_db_path_from_connection(conn)


# ---------------------------------------------------------------------------
# DaemonAPIServer
# ---------------------------------------------------------------------------


def _valid_inbox_projection_budgets(preview: object, response: object) -> bool:
    return preview is None or (
        type(preview) is int
        and 32 <= preview <= 4000  # noqa: PLR2004
        and type(response) is int
        and 4000 <= response <= 64000  # noqa: PLR2004
    )


def _parse_inbox_projection_types(raw: object) -> tuple[DialogType, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw or any(not isinstance(value, str) for value in raw):
        raise ValueError("dialog types must be a non-empty list of strings")
    return tuple(DialogType(value) for value in raw)


def _parse_inbox_projection_options(req: dict[str, object]) -> InboxProjectionOptions | dict[str, object]:
    """Validate the requested wire budgets and presentation before inbox acquisition."""
    from .inbox_projection import InboxProjectionOptions
    from .temporal import validate_timezone

    preview_chars = req.get("preview_chars")
    response_chars = req.get("response_chars", 24000)
    if not _valid_inbox_projection_budgets(preview_chars, response_chars):
        return {"ok": False, "error": "invalid_params", "message": "Invalid inbox projection budgets"}
    try:
        timezone_raw = req.get("timezone", "UTC")
        if not isinstance(timezone_raw, str):
            raise TypeError("timezone must be a string")
        timezone = validate_timezone(timezone_raw)
    except ValueError, TypeError:
        return {"ok": False, "error": "invalid_params", "message": "Invalid inbox timezone"}
    limit = req.get("limit", 40)
    group_size_threshold = req.get("group_size_threshold", 100)
    dialogs_per_page = req.get("dialogs_per_page", 20)
    messages_per_dialog = req.get("messages_per_dialog", 5)
    raw_types = req.get("include_dialog_types")
    if any(type(value) is not int for value in (limit, group_size_threshold, dialogs_per_page, messages_per_dialog)):
        return {"ok": False, "error": "invalid_params", "message": "Invalid inbox projection options"}
    try:
        dialog_types = _parse_inbox_projection_types(raw_types)
    except ValueError:
        return {"ok": False, "error": "invalid_params", "message": "Invalid inbox projection options"}
    return InboxProjectionOptions(
        limit=cast(int, limit),
        group_size_threshold=cast(int, group_size_threshold),
        dialogs_per_page=cast(int, dialogs_per_page),
        messages_per_dialog=cast(int, messages_per_dialog),
        preview_chars=cast(int, preview_chars),
        response_chars=cast(int, response_chars),
        timezone=timezone,
        include_dialog_types=dialog_types,
    )


class MessageImageServicePort(Protocol):
    async def fetch(self, dialog_id: int, message_id: int) -> ImageReadResult: ...


def _image_response(result: ImageReadResult) -> dict[str, object]:
    response: dict[str, object] = {"ok": True, "data": result.status}
    image = result.image_bytes
    if image is None:
        return response
    sniffed = sniff_inline_image_mime(image)
    if sniffed is None or result.mime_type != sniffed or not 0 < len(image) <= 4 * 1024 * 1024:
        return {"ok": False, "error": "invalid_image_response"}
    response["image_base64"] = base64.b64encode(image).decode("ascii")
    response["image_mime_type"] = sniffed
    return response


def _contact_note_error_action(error: object, action: object) -> str:
    if error == "contact_required":
        if action in ("create", "update"):
            return "If you intend to save this person as a contact, create it with manage_contact, then read the current note version and use a new operation key."
        if action == "clear":
            return "No note was cleared. Read the current note and contact state before proceeding."
    return "Read the contact note and check the same operation key."


def _project_message_delivery(snapshot: Mapping[str, object]) -> dict[str, object]:
    result: dict[str, object] = {"observed_at_ms": snapshot["observed_at_ms"]}
    for scope in ("account", "channel"):
        if scope not in snapshot:
            continue
        stream = snapshot[scope]
        if not isinstance(stream, Mapping):
            stream = {}
        gap_state = stream.get("gap_state")
        gap = {"observed": "gap_observed", "none_observed": "no_gap_observed"}.get(
            gap_state if isinstance(gap_state, str) else "unknown", "unknown"
        )
        catch_up = {
            "scope": scope,
            "state": stream.get("catch_up_state", "unknown"),
            "reason": stream.get("reason", "owner_unavailable"),
        }
        for field in ("overdue_seconds", "eligible_in_seconds"):
            if field in stream:
                catch_up[field] = stream[field]
        result[scope] = {"continuity": gap, "catch_up": catch_up}
    for field in ("intake_queue_depth", "pending_channels"):
        if field in snapshot:
            result[field] = snapshot[field]
    return result


class DaemonAPIServer:
    """Unix socket server that dispatches JSON requests to Telegram/sync.db.

    Instantiated once per daemon run by sync_main().  handle_client() is
    passed to asyncio.start_unix_server() as the client connected callback.
    """

    def __init__(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        client: DaemonClientLike,
        request_shutdown: Callable[[str], None],
        feedback_service: FeedbackService | None = None,
        sync_db_path: Path | None = None,
        *,
        writer: SQLiteWriter,
        hydration_requester: Callable[[sqlite3.Connection, int, int], None] | None = None,
        folder_projection_reproject: Callable[[], Awaitable[object]] | None = None,
        group_profile_port: GroupProfilePort,
        user_profile_port: UserProfilePort,
        channel_profile_port: ChannelProfilePort,
        policy: DaemonApiPolicy,
        health_status: Callable[[], DaemonHealthStatus] = _healthy_daemon_status,
        transport_connected: Callable[[], bool] | None = None,
        account_safety_status: Callable[[], dict[str, object] | None] | None = None,
        message_delivery_snapshot: Callable[[int | None], dict[str, object]] | None = None,
        account_recovery: Callable[[str, bool], Awaitable[None]] | None = None,
        account_logout: Callable[[], Awaitable[None]] | None = None,
        user_avatar_history_port: UserAvatarHistoryPort,
        chat_avatar_history_port: ChatAvatarHistoryPort,
        profile_owner: ProfileServiceOwner | None = None,
    ) -> None:
        conn.row_factory = sqlite3.Row
        self._conn = conn
        self._writer = writer
        self._sync_db_path = _resolve_sync_db_path(conn, sync_db_path)
        self._feedback_service = feedback_service
        self._client = client
        self._request_shutdown = request_shutdown
        # Phase 39.1: cached authenticated user id, populated once by
        # sync_main() after client.connect() completes (see daemon.py).
        # Query-build paths (Plan 39.1-02) read this as a bound SQL parameter
        # to collapse DM direction (`out`) into an effective sender id without
        # calling Telethon on every read.
        self._owns_profile_service = profile_owner is None
        self._profile_owner = profile_owner or ProfileServiceOwner(
            conn,
            writer,
            client,
            ProfileIdentity(),
            request_log_suffix,
            telethon_utils.get_peer_id,
            policy.entity_detail_ttl_seconds,
            policy.entity_profile,
            policy.full_user_pair_enabled,
            group_profile_port,
            user_profile_port,
            channel_profile_port,
            user_avatar_history_port,
            chat_avatar_history_port,
        )
        self._identity = self._profile_owner.identity
        # Set to True once Telegram is connected and all startup steps complete.
        # While False, handle_client returns daemon_not_ready with startup_detail.
        self._ready: bool = False
        self.startup_detail: str = "connecting to Telegram"
        self._reading_service: ReadingService | None = None
        self._folder_projection_reproject = folder_projection_reproject
        self._hydration_requester = hydration_requester
        self._policy = policy
        self._health_status = health_status
        self._transport_connected = transport_connected
        self._account_safety_status = account_safety_status
        self._message_delivery_snapshot = message_delivery_snapshot
        self._account_recovery = account_recovery
        self._account_logout = account_logout
        self._activity_stats_service: _activity_stats.DaemonActivityStatsService | None = None
        self._demand_sink: DemandOfferSink | None = None
        self._profile_job_inspector: Callable[[WorkRevision], dict[str, object]] | None = None
        self._profile_observer: ProfilePairObservationHook | None = None
        self._conversation_changes_token_codec = ConversationChangesTokenCodec()
        self._runtime_observation_sink: RuntimeObservationSink | None = None
        self._closing_clients = False
        self._status_read_task: asyncio.Task[tuple[dict, int | None, int]] | None = None
        self._selector_read_slots = asyncio.Semaphore(4)
        self._selector_read_tasks: set[asyncio.Task[int | dict]] = set()
        self._client_handlers: dict[asyncio.Task[object], asyncio.StreamWriter] = {}
        self._draft_commands: DraftCommands | None = None
        self._scheduled_commands: DraftCommands | None = None
        self._folder_commands: DraftCommands | None = None
        self._contact_note_commands: DraftCommands | None = None
        self._contact_commands: DraftCommands | None = None
        self._message_image_service: MessageImageServicePort | None = None
        self._channel_deletion_verifier: Callable[[int, tuple[int, ...], int], Awaitable[dict[str, object]]] | None = (
            None
        )

    @property
    def self_id(self) -> int | None:
        return self._identity.self_id

    @self_id.setter
    def self_id(self, value: int | None) -> None:
        self._identity.self_id = value

    @property
    def self_profile(self) -> dict[str, object] | None:
        return self._identity.self_profile

    @self_profile.setter
    def self_profile(self, value: dict[str, object] | None) -> None:
        self._identity.self_profile = value

    @property
    def _auth_scope(self) -> TelegramAuthScope | None:
        return self._identity.auth_scope

    @_auth_scope.setter
    def _auth_scope(self, value: TelegramAuthScope | None) -> None:
        self._identity.auth_scope = value

    def bind_channel_deletion_verifier(
        self, verifier: Callable[[int, tuple[int, ...], int], Awaitable[dict[str, object]]]
    ) -> None:
        """Attach the daemon-owned finite channel deletion verifier."""
        self._channel_deletion_verifier = verifier

    def bind_message_image_service(self, service: MessageImageServicePort) -> None:
        """Attach the account-fenced image service after daemon composition."""
        self._message_image_service = service

    def bind_draft_commands(self, commands: DraftCommands) -> None:
        """Attach draft writes only after the authenticated account is bound."""
        self._draft_commands = commands

    def bind_scheduled_commands(self, commands: DraftCommands) -> None:
        """Attach native scheduled writes after authenticated account binding."""
        self._scheduled_commands = commands

    def bind_folder_commands(self, commands: DraftCommands) -> None:
        self._folder_commands = commands

    def bind_contact_note_commands(self, commands: DraftCommands) -> None:
        self._contact_note_commands = commands

    def bind_contact_commands(self, commands: DraftCommands) -> None:
        self._contact_commands = commands

    def bind_runtime_observation_sink(self, sink: RuntimeObservationSink) -> None:
        """Attach the bounded asynchronous sink used for daemon timing evidence."""
        self._runtime_observation_sink = sink

    def bind_demand_sink(self, sink: DemandOfferSink) -> None:
        """Attach the process-wide coordinator after daemon composition."""
        self._demand_sink = sink
        self._profile_owner.bind_demand_sink(sink)

    def bind_profile_job_inspector(self, inspector: Callable[[WorkRevision], dict[str, object]]) -> None:
        """Bind the coordinator's read-only exact-work snapshot."""
        self._profile_job_inspector = inspector

    def bind_profile_observer(self, observer: ProfilePairObservationHook) -> None:
        """Attach the process-wide profile telemetry observer after startup composition."""
        self._profile_observer = observer
        self._profile_owner.bind_profile_observer(observer)

    async def _publish_auth_scope(self, scope: TelegramAuthScope | None) -> None:
        """Publish private session identity to already-composed domain services."""
        self._auth_scope = scope

    def _require_demand_sink(self) -> DemandOfferSink:
        sink = self._demand_sink
        if sink is None:
            raise RuntimeError("durable demand sink is not bound")
        return sink

    async def _reproject_due_folder_memberships(self) -> None:
        if self._folder_projection_reproject is not None:
            await self._folder_projection_reproject()

    def _get_reading_service(self) -> ReadingService:
        """Get memoized reading-service instance with explicit daemon dependencies."""
        if self._reading_service is None:
            self._reading_service = ReadingService(
                ReadingDeps(
                    conn=self._conn,
                    sync_db_path=self._sync_db_path,
                    self_id=self.self_id,
                    resolve_dialog_id=self._resolve_dialog_id_local,
                    logger=cast(_LoggerLike, logger),
                    rid=request_log_suffix,
                    deleted_message_visibility_seconds=self._policy.deleted_message_visibility_seconds,
                    draft_response_budget_bytes=self._policy.draft_response_budget_bytes,
                )
            )
        return self._reading_service

    def _get_activity_stats_service(self) -> _activity_stats.DaemonActivityStatsService:
        """Get memoized activity/stats service with explicit daemon dependencies."""
        if self._activity_stats_service is None:
            self._activity_stats_service = _activity_stats.DaemonActivityStatsService(
                _activity_stats.DaemonActivityStatsDeps(
                    conn=self._conn,
                    sync_db_path=self._sync_db_path,
                    resolve_dialog_id=self._resolve_dialog_id,
                    logger=cast(_activity_stats._LoggerLike, logger),
                )
            )
        return self._activity_stats_service

    # ------------------------------------------------------------------
    # Connection handler
    # ------------------------------------------------------------------

    async def _handle_client_line(
        self, line: bytes, method: str, request_id: str | None
    ) -> tuple[dict, str, str | None]:
        try:
            req = cast(dict[str, object], json.loads(line.decode()))
        except json.JSONDecodeError as exc:
            logger.warning("daemon_api invalid JSON: %s", exc)
            return (
                {
                    "ok": False,
                    "error": "invalid_json",
                    "message": "invalid JSON",
                },
                method,
                request_id,
            )

        request_id_obj = req.get("request_id")
        method_obj = req.get("method", "")
        method = method_obj if isinstance(method_obj, str) else ""
        request_result = _request_id_or_error(request_id_obj)
        if isinstance(request_result, dict):
            return (
                request_result,
                method,
                None,
            )
        request_id = request_result
        if not self._ready and method not in {"get_account_protection", "recover_account", "logout_account"}:
            return (
                {
                    "ok": False,
                    "error": "daemon_not_ready",
                    "detail": self.startup_detail,
                },
                method,
                request_id,
            )

        operation_result = _operation_id_or_error(req.get("operation_id"))
        if isinstance(operation_result, dict):
            return (
                operation_result,
                method,
                request_id,
            )
        operation_id = operation_result
        if request_id:
            logger.debug(
                "daemon_api_request method=%s request_id=%s",
                method,
                request_id,
            )

        response = await self._dispatch_request_with_timing(req, method, request_id, operation_id)

        if request_id:
            response = {**response, "request_id": request_id}
        return response, method, request_id

    async def _dispatch_request_with_timing(
        self,
        req: dict[str, object],
        method: str,
        request_id: str | None,
        operation_id: str,
    ) -> dict[str, object]:
        request_token = _current_request_id.set(request_id)
        started_at = time.perf_counter()
        cancelled = False
        with timing_context(operation_id, request_id=standalone_request_id(request_id)) as timing:
            response: dict[str, object] = {"ok": False, "error": "cancelled"}
            with self._observe_export_loop(req, timing) if method == "export_chat" else nullcontext():
                try:
                    response = await self._dispatch_with_error_projection(req, method=method, request_id=request_id)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                finally:
                    _current_request_id.reset(request_token)
                    if timing is not None:
                        self._finish_request_timing(req, method, timing, response, cancelled=cancelled)

        self._log_request_completion(method, request_id, response, time.perf_counter() - started_at)
        return response

    def _finish_request_timing(
        self,
        req: Mapping[str, object],
        method: str,
        timing: DaemonRequestTiming,
        response: Mapping[str, object],
        *,
        cancelled: bool,
    ) -> None:
        if method == "export_chat":
            self._record_export_observation(req, timing, response, cancelled=cancelled)
        elif method in {"list_messages", "get_inbox"}:
            timing.set_served_source(
                "local" if method == "get_inbox" and response.get("ok") else _served_source(response)
            )
            self._record_request_timing(timing, response, cancelled=cancelled)
        elif cancelled or not response.get("ok") or timing.duration_ms() >= self._policy.slow_request_seconds * 1000:
            self._record_request_timing(timing, response, cancelled=cancelled, method=method)

    def _generic_timing_payload(
        self, timing: DaemonRequestTiming, method: str, duration_ms: float
    ) -> dict[str, object]:
        payload = timing.payload()
        payload["method"] = method if method in self._dispatch_handlers() else "unknown"
        if payload["unattributed_ms"] is None:
            measured = [*timing.writer_phases.values(), *timing.phases.values()]
            if not measured:
                payload["unattributed_ms"] = duration_ms
            else:
                payload["unattributed_upper_bound_ms"] = duration_ms
        return payload

    def _record_export_observation(
        self,
        req: Mapping[str, object],
        timing: DaemonRequestTiming,
        response: Mapping[str, object] | None = None,
        *,
        cancelled: bool = False,
        diagnostic: Mapping[str, object] | None = None,
    ) -> None:
        """Record only export control metadata, never selectors or Telegram facts."""
        payload = _export_observation_payload(req, timing, response, cancelled=cancelled)
        payload.update(diagnostic or {})
        logger.info("daemon_export_operation %s", json.dumps(payload, separators=(",", ":")))
        if self._runtime_observation_sink is None:
            return
        try:
            self._runtime_observation_sink.record(
                kind=TIMING_KIND,
                operation_id=timing.operation_id,
                dialog_id=cast(int | None, payload.get("dialog_id")),
                outcome=cast(str, payload["outcome"]),
                reason_code=cast(str | None, payload.get("reason")),
                duration_ms=timing.duration_ms(),
                payload=payload,
            )
        except Exception:
            logger.debug("daemon_export_observation_record_failed", exc_info=True)

    @contextmanager
    def _observe_export_loop(self, req: Mapping[str, object], timing: DaemonRequestTiming | None) -> Iterator[None]:
        """Sample a stalled event loop once while this export operation is active."""
        if timing is None:
            yield
            return
        self._record_export_observation(req, timing)
        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()
        stopped = threading.Event()
        last_pulse = time.monotonic()
        pulse_handle: asyncio.TimerHandle | None = None

        def pulse() -> None:
            nonlocal last_pulse, pulse_handle
            last_pulse = time.monotonic()
            if not stopped.is_set():
                pulse_handle = loop.call_later(_EXPORT_LOOP_STALL_SECONDS / 10, pulse)

        def watch() -> None:
            while not stopped.wait(_EXPORT_LOOP_STALL_SECONDS / 2):
                delay = time.monotonic() - last_pulse
                if delay < _EXPORT_LOOP_STALL_SECONDS:
                    continue
                stack = _export_loop_stack(loop_thread_id)
                logger.warning(
                    "daemon_export_loop_stalled request_id=%s operation_id=%s delay_s=%.3f stack=%s",
                    timing.request_id,
                    timing.operation_id,
                    delay,
                    stack,
                )
                self._record_export_observation(
                    req,
                    timing,
                    diagnostic={
                        "outcome": "loop_stalled",
                        "reason": "loop_stalled",
                        "loop_delay_ms": round(delay * 1000),
                        "stack": stack[:200],
                    },
                )
                return

        pulse()
        watcher = threading.Thread(target=watch, name="export-loop-watchdog", daemon=True)
        watcher.start()
        try:
            yield
        finally:
            stopped.set()
            if pulse_handle is not None:
                pulse_handle.cancel()

    def _record_request_timing(
        self,
        timing: DaemonRequestTiming,
        response: Mapping[str, object],
        *,
        cancelled: bool = False,
        method: str | None = None,
    ) -> None:
        """Enqueue one content-free daemon timing observation."""
        if self._runtime_observation_sink is None:
            return
        try:
            duration_ms = timing.duration_ms()
            payload = timing.payload() if method is None else self._generic_timing_payload(timing, method, duration_ms)
            operation_id = timing.operation_id
            self._runtime_observation_sink.record(
                kind=TIMING_KIND,
                operation_id=operation_id,
                dialog_id=None,
                outcome=("cancelled" if cancelled else "success" if response.get("ok") else "tool_error"),
                reason_code=("cancelled" if cancelled else None if response.get("ok") else "request_failed"),
                duration_ms=duration_ms,
                payload=payload,
            )
        except Exception:
            logger.debug("daemon_request_timing_record_failed", exc_info=True)

    async def _dispatch_with_error_projection(
        self,
        req: dict[str, object],
        *,
        method: str,
        request_id: str | None,
    ) -> dict[str, object]:
        try:
            return await self._dispatch(req)
        except TelegramRpcAdmissionDeferred as exc:
            logger.warning(
                "daemon_api_rpc_admission_deferred retry_after=%s request_id=%s",
                exc.retry_after_seconds,
                request_id,
            )
            response = _rpc_busy_response()
        except TelegramRpcThrottled as exc:
            if exc.latched:
                response = _account_protection_error()
            else:
                logger.warning(
                    "daemon_api_rpc_throttled retry_after=%s request_id=%s",
                    exc.retry_after_seconds,
                    request_id,
                )
                response = {"ok": False, "error": "internal", "message": "internal error"}
        except RpcAdmissionError as exc:
            logger.warning(
                "daemon_api_rpc_admission_rejected source=%s service_class=%s error_type=%s request_id=%s",
                exc.source.value,
                exc.service_class.value,
                type(exc).__name__,
                request_id,
            )
            response = _rpc_admission_response(exc) or {
                "ok": False,
                "error": "internal",
                "message": "internal error",
            }
        except UnclassifiedTelegramRpcError:
            logger.exception("daemon_api_unclassified_rpc method=%s request_id=%s", method, request_id)
            response = {"ok": False, "error": "internal", "message": "internal error"}
        except Exception:
            logger.exception(
                "daemon_api_dispatch_error method=%s request_id=%s",
                method,
                request_id,
            )
            response = {"ok": False, "error": "internal", "message": "internal error"}
        return response

    def _log_request_completion(
        self,
        method: str,
        request_id: str | None,
        response: Mapping[str, object],
        duration_s: float,
    ) -> None:
        ok = bool(response.get("ok"))
        if ok and duration_s < self._policy.slow_request_seconds:
            return
        log = logger.warning if ok else logger.info
        event = "daemon_api_slow_request" if ok else "daemon_api_request_complete"
        log(
            "%s timing_scope=daemon_dispatch method=%s ok=%s duration_s=%.3f threshold_s=%.3f request_id=%s error=%s",
            event,
            method,
            ok,
            duration_s,
            self._policy.slow_request_seconds,
            request_id,
            response.get("error"),
        )

    @staticmethod
    async def _cancel_abandoned_foreground_request(
        line: bytes,
        pending_read: asyncio.Task[bytes],
        request_task: asyncio.Task[tuple[dict, str, str | None]],
    ) -> bool:
        """Drain disconnected foreground work while preserving durable mutation ownership."""
        await asyncio.wait((request_task, pending_read), return_when=asyncio.FIRST_COMPLETED)
        if not pending_read.done() or pending_read.result() or request_task.done():
            return False
        try:
            request = cast(object, json.loads(line))
        except ValueError:
            request = {}
        # Durable mutations outlive their caller; only foreground work is owned here.
        foreground = (
            isinstance(request, dict)
            and request.get("method")
            not in {
                "recover_account",
                "logout_account",
                "mark_dialog_for_sync",
                "repair_message",
                "recover_dialog_directory",
                "record_telemetry",
                "upsert_entities",
                "submit_feedback",
                "update_feedback_status",
            }
            and request.get("method") not in _NATIVE_WRITE_HANDLERS
        )
        if foreground:
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        return foreground

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle one client connection: read JSON-line requests until EOF.

        DaemonConnection supports multiple sequential request() calls inside one
        async-with block, so the server keeps the stream open and returns one
        logical response per request line (large responses use bounded frames).
        """
        if self._closing_clients:
            writer.close()
            await writer.wait_closed()
            return
        handler = asyncio.current_task()
        assert handler is not None
        self._client_handlers[handler] = writer
        method = ""
        request_id: str | None = None
        pending_read: asyncio.Task[bytes] | None = None
        request_task: asyncio.Task[tuple[dict, str, str | None]] | None = None
        restart_authorized = False

        async def read_line() -> bytes:
            try:
                return await reader.readline()
            except ConnectionResetError:
                return b""

        try:
            line = await read_line()
            while line:
                pending_read = asyncio.create_task(read_line())
                request_task = asyncio.create_task(self._handle_client_line(line, method, request_id))
                if await self._cancel_abandoned_foreground_request(line, pending_read, request_task):
                    break
                response, method, request_id = await request_task
                restart_authorized = method in {"recover_account", "logout_account"} and response.get("ok") is True
                await write_response(writer, response)
                if restart_authorized:
                    break
                line = await pending_read
                pending_read = None
                request_task = None
        except ConnectionResetError, BrokenPipeError:
            # MCP client (or healthcheck) disconnected before we finished
            # writing the response — expected on tool-call timeouts and
            # short-lived health probes. Don't log a stack trace.
            logger.debug(
                "daemon_api client_disconnected method=%s request_id=%s",
                method,
                request_id,
            )
        except Exception:
            logger.exception(
                "daemon_api handle_client_write_error method=%s request_id=%s",
                method,
                request_id,
            )
        finally:
            await self._finish_client_connection(handler, writer, method, (pending_read, request_task))
            if restart_authorized:
                self._request_shutdown(method)

    async def _finish_client_connection(
        self,
        handler: asyncio.Task[object],
        writer: asyncio.StreamWriter,
        method: str,
        pending: tuple[asyncio.Task[object] | None, ...],
    ) -> None:
        tasks = [task for task in pending if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            logger.debug("wait_closed error method=%s", method, exc_info=True)
        finally:
            self._client_handlers.pop(handler, None)

    # ------------------------------------------------------------------
    # Dispatcher
    # ------------------------------------------------------------------

    def _dispatch_handlers(self) -> dict[str, _DispatchHandler]:
        return {
            **{method: handler(self) for method, handler in _NATIVE_WRITE_HANDLERS.items()},
            "export_chat": self._export_chat,
            "verify_channel_deletions": self._verify_channel_deletions,
            "list_messages": self._list_messages,
            "request_message_history": self._request_message_history,
            "get_draft": self._get_draft,
            "fetch_message_media": self._fetch_message_media,
            "get_folder": self._get_folder,
            "list_contacts": self._list_contacts,
            "search_messages": self._search_messages,
            "trace_account_messages": self._trace_account_messages,
            "list_dialogs": self._list_dialogs,
            "get_unread_summary": self._get_unread_summary,
            "list_folders": self._list_folders,
            "list_topics": self._list_topics,
            "get_me": self._get_me,
            "get_account_protection": self._get_account_protection,
            "recover_account": self._recover_account,
            "logout_account": self._logout_account,
            "mark_dialog_for_sync": self._mark_dialog_for_sync,
            "repair_message": self._repair_message,
            "get_sync_status": self._get_sync_status,
            "recover_dialog_directory": self._recover_dialog_directory,
            "list_conversation_changes": self._list_conversation_changes,
            "list_mentions": self._list_mentions,
            "get_entity_info": self._get_entity_info,
            "get_inbox": self._list_unread_messages,
            "record_telemetry": self._record_telemetry,
            "get_usage_stats": self._get_usage_stats,
            "upsert_entities": self._upsert_entities,
            "resolve_entity": self._resolve_entity,
            "get_dialog_stats": self._get_dialog_stats,
            "get_my_recent_activity": self._get_my_recent_activity,
            "submit_feedback": self._submit_feedback,
            "update_feedback_status": self._update_feedback_status,
        }

    async def _dispatch(self, req: dict[str, object]) -> dict[str, object]:
        """Route request to the appropriate handler by method name."""
        method_raw = req.get("method", "")
        method = method_raw if isinstance(method_raw, str) else ""
        handler = cast(_DispatchHandler | None, self._dispatch_handlers().get(method))
        if handler is None:
            return {"ok": False, "error": "unknown_method"}

        if method == "verify_channel_deletions":
            return await self._verify_channel_deletions(req)

        if method == "export_chat":
            with demand_context(DemandKind.CHAT_EXPORT_OPERATION):
                with _preserve_or_rpc_scope(TelegramRpcSource.CHAT_EXPORT):
                    result = handler(req)
                    if isinstance(result, dict):
                        return result
                    return cast(dict[str, object], await result)

        if method == "logout_account":
            with demand_context(DemandKind.OPERATOR_LOGOUT):
                with _preserve_or_rpc_scope(TelegramRpcSource.OPERATOR_LOGOUT):
                    return await self._logout_account(req)

        return await self._dispatch_regular(method, handler, req)

    async def _dispatch_regular(
        self, method: str, handler: _DispatchHandler, req: dict[str, object]
    ) -> dict[str, object]:
        mutation = method in _NATIVE_WRITE_HANDLERS
        source = (
            TelegramRpcSource.HISTORY_REQUEST
            if method == "request_message_history"
            else TelegramRpcSource.MCP_INTERACTIVE
        )
        scope = nullcontext() if mutation else _preserve_or_rpc_scope(source)
        with scope:
            budget = rpc_attempt_budget(RpcAttemptBudget(2)) if method == "request_message_history" else nullcontext()
            with budget:
                result = handler(req)
                return result if isinstance(result, dict) else cast(dict[str, object], await result)

    async def _verify_channel_deletions(self, req: dict[str, object]) -> dict[str, object]:
        dialog_id, ids, control = req.get("dialog_id"), req.get("message_ids"), req.get("control_id")
        if not _valid_channel_deletion_request(dialog_id, ids, control):
            return {
                "ok": False,
                "error": "invalid_input",
                "message": "Supply one channel, 1–99 unique message IDs and a distinct control ID.",
            }
        scope, verifier = self._auth_scope, self._channel_deletion_verifier
        if scope is None or scope.account_id != self.self_id or verifier is None:
            return {
                "ok": False,
                "error": "account_unverified",
                "message": "Verified account or deletion verifier unavailable.",
            }
        try:
            with demand_context(DemandKind.MCP_REMOTE_ACQUISITION) as demand:
                with _preserve_or_rpc_scope(
                    TelegramRpcSource.MCP_INTERACTIVE, acquisition_kind=AcquisitionKind.MESSAGE_LOOKUP
                ):
                    async with asyncio.timeout_at(demand.admission_deadline):
                        with rpc_attempt_budget(RpcAttemptBudget(1)):
                            result = await verifier(
                                cast(int, dialog_id), tuple(cast(list[int], ids)), cast(int, control)
                            )
        except TimeoutError:
            return {
                "ok": False,
                "error": "verification_timeout",
                "message": "Verification timed out; result is unconfirmed.",
            }
        except Exception as exc:  # noqa: BLE001 - no raw Telegram error details cross the operator boundary
            logger.warning("channel_deletion_verification_failed error_type=%s", type(exc).__name__)
            return {
                "ok": False,
                "error": "verification_failed",
                "message": "Verification failed; result is unconfirmed.",
            }
        if self._auth_scope != scope or self.self_id != scope.account_id:
            return {"ok": False, "error": "account_changed", "message": "Account changed; result is unconfirmed."}
        return _deletion_verification_response(result, len(cast(list[int], ids)))

    async def _export_chat(self, req: dict[str, object]) -> dict[str, object]:
        from .chat_export import export_operation

        return await export_operation(self._client, req, self._conn)

    async def _request_message_history(self, req: dict[str, object]) -> dict[str, object]:
        from .history_request import HistoryClient, request_history

        return await request_history(cast(HistoryClient, self._client), self._writer, req)

    # ------------------------------------------------------------------
    # Dialog name resolution
    # ------------------------------------------------------------------

    def _local_dialog_eligibility(self, conn: sqlite3.Connection | None = None) -> dict[int, bool]:
        conn = self._conn if conn is None else conn
        rows = cast(
            list[tuple[int]],
            conn.execute(
                "SELECT d.dialog_id FROM dialogs d WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations lo JOIN dialog_directory_publication p ON p.singleton=1 AND p.account_id=lo.account_id WHERE lo.dialog_id=d.dialog_id AND lo.state='not_returned')"
            ).fetchall(),
        )
        return {row[0]: True for row in rows}

    def _local_dialog_directory(
        self,
        conn: sqlite3.Connection | None = None,
    ) -> _DialogDirectoryResult:
        """Return exact-name cache entries and fuzzy-eligible dialog entries."""
        conn = self._conn if conn is None else conn
        dialog_metadata = self._local_dialog_eligibility(conn)
        identities = read_local_dialog_identities(conn)
        directory = _LocalDialogDirectory.from_metadata(dialog_metadata)
        for entity_id, identity in identities.items():
            if identity.display_name_source == "numeric":
                continue
            directory.add(
                entity_id,
                stored_name=identity.display_name,
                stored_type=identity.dialog_type.value if identity.dialog_type.value != "unknown" else None,
                dialog_metadata=dialog_metadata,
            )
        return directory.result()

    @staticmethod
    def _resolve_exact_natural_name(
        query: str,
        names: dict[int, str],
        normalized: dict[int, str],
        entity_types: Mapping[int, str],
    ) -> Resolved | Candidates | None:
        norm_query = latinize(query)
        exact_names = {entity_id: name for entity_id, name in names.items() if normalized.get(entity_id) == norm_query}
        if not exact_names:
            return None
        exact_normalized = dict.fromkeys(exact_names, norm_query)
        result = _fuzzy_resolve(query, exact_names, normalized_name_map=exact_normalized)
        DaemonAPIServer._apply_dialog_candidate_types(result, entity_types)
        if isinstance(result, Candidates):
            apply_disambiguation_hint(
                result.matches,
                collision_query=query,
                collision_count=len(exact_names),
            )
        return result if isinstance(result, Resolved | Candidates) else None

    @staticmethod
    def _apply_dialog_candidate_types(
        result: Resolved | Candidates | NotFound,
        entity_types: Mapping[int, str],
    ) -> None:
        """Replace resolver id-sign guesses with observed local types or unknown."""
        if isinstance(result, Candidates):
            for match in result.matches:
                match["entity_type"] = entity_types.get(match["entity_id"])

    @staticmethod
    def _resolve_local_username_matches(query: str, matches: list[MatchInfo]) -> Resolved | Candidates | NotFound:
        matches.sort(key=lambda item: (item["display_name"].casefold(), item["entity_id"]))
        if len(matches) == 1:
            match = matches[0]
            return Resolved(entity_id=match["entity_id"], display_name=match["display_name"])
        if matches:
            return Candidates(query=query, matches=matches)
        return NotFound(query=query)

    def _resolve_local_dialog_username(
        self, username: str, query: str, conn: sqlite3.Connection | None = None
    ) -> Resolved | Candidates | NotFound:
        conn = self._conn if conn is None else conn
        eligible = self._local_dialog_eligibility(conn)
        matches: list[MatchInfo] = []
        for dialog_id, identity in read_local_dialog_identities(conn).items():
            if not eligible.get(dialog_id, False) or identity.username is None:
                continue
            if identity.username.casefold().removeprefix("@") != username.casefold().removeprefix("@"):
                continue
            matches.append(
                {
                    "entity_id": dialog_id,
                    "display_name": identity.display_name,
                    "score": 100,
                    "username": identity.username,
                    "entity_type": identity.dialog_type.value if identity.dialog_type.value != "unknown" else None,
                    "disambiguation_hint": None,
                }
            )
        return self._resolve_local_username_matches(query, matches)

    @staticmethod
    def _sorted_dialog_matches(matches: list[MatchInfo]) -> list[MatchInfo]:
        return sorted(
            matches,
            key=lambda item: (-item["score"], item["display_name"].casefold(), item["entity_id"]),
        )

    @staticmethod
    def _natural_username(dialog: str) -> str | None:
        tme = _parse_tme_link(dialog)
        return tme[0] if tme is not None else dialog[1:] if dialog.startswith("@") else None

    def _resolve_username_dialog_name(
        self,
        dialog: str,
        username: str,
        conn: sqlite3.Connection | None = None,
    ) -> Resolved | Candidates | NotFound:
        return self._resolve_local_dialog_username(username, dialog, conn)

    def _resolve_non_username_dialog_name(
        self, dialog: str, conn: sqlite3.Connection | None = None
    ) -> Resolved | Candidates | NotFound:
        (
            local_names,
            local_normalized,
            fuzzy_names,
            fuzzy_normalized,
            entity_types,
            _ineligible_ids,
        ) = self._local_dialog_directory(conn)
        if not latinize(dialog):
            return NotFound(query=dialog)
        exact_result = self._resolve_exact_natural_name(dialog, local_names, local_normalized, entity_types)
        if exact_result is not None:
            return exact_result
        local_result = _fuzzy_resolve(dialog, fuzzy_names, normalized_name_map=fuzzy_normalized)
        self._apply_dialog_candidate_types(local_result, entity_types)
        return local_result

    def _resolve_dialog_name(
        self, dialog: str, conn: sqlite3.Connection | None = None
    ) -> Resolved | Candidates | NotFound:
        """Resolve a dialog selector using only the current local identity snapshot."""
        username = self._natural_username(dialog)
        if username is not None:
            return self._resolve_username_dialog_name(dialog, username, conn)
        return self._resolve_non_username_dialog_name(dialog, conn)

    @classmethod
    def _dialog_resolution_candidates_response(
        cls,
        selector: DialogSelector,
        result: Candidates,
        coverage: DialogDirectoryCoverage,
    ) -> dict[str, object]:
        candidates = cls._sorted_dialog_matches(result.matches)
        if len(candidates) == 1:
            response = cls._dialog_resolution_no_match_response(selector, coverage)
            response["message"] = f"{response['message']} One approximate match is available."
            response["suggestion"] = candidates[0]
            response["required_action"] = "Retry with the suggestion's exact dialog id, or refine the dialog name."
            return response
        return {
            "ok": False,
            "error": "ambiguous_dialog",
            "message": f"Dialog {selector.label!r} matched multiple dialogs.",
            "candidates": candidates,
            "directory_coverage": coverage.to_wire(),
            "required_action": "Retry with an exact dialog id from structuredContent.error.details.candidates.",
        }

    @staticmethod
    def _dialog_resolution_no_match_response(
        selector: DialogSelector,
        coverage: DialogDirectoryCoverage,
    ) -> dict[str, object]:
        coverage_wire = coverage.to_wire()
        diagnosis = classify_directory_coverage(coverage)
        if diagnosis == "incomplete":
            return {
                "ok": False,
                "error": "dialog_directory_incomplete",
                "message": "No local match; coverage incomplete/unknown.",
                "directory_coverage": coverage_wire,
                "required_action": "Use an exact dialog id or @username when known, or retry after a future directory refresh.",
            }
        if diagnosis == "stale":
            return {
                "ok": False,
                "error": "stale_local_directory",
                "message": "No local match; the local dialog directory or identity lookup is stale.",
                "directory_coverage": coverage_wire,
                "required_action": "Use an exact dialog id or @username when known, or retry after a future directory refresh.",
            }
        return {
            "ok": False,
            "error": "dialog_not_found",
            "message": f"Dialog {selector.label!r} was not found.",
            "directory_coverage": coverage_wire,
            "required_action": "Call list_dialogs, then retry with an exact dialog id or full dialog name.",
        }

    async def _resolve_dialog_id(self, selector: DialogSelector) -> int | dict:
        timing = current_timing()
        selector_timing = timing.begin_selector() if timing is not None and self._sync_db_path is not None else None
        token = _selector_timing.set(selector_timing)
        try:
            return await self._run_selector_read(
                lambda conn, account_id: self._resolve_dialog_id_from_conn(selector, conn, account_id),
            )
        finally:
            _selector_timing.reset(token)

    async def _run_selector_read(
        self,
        read: Callable[[sqlite3.Connection, int | None], int | dict],
    ) -> int | dict:
        scope, account_id = self._auth_scope, self.self_id
        if self._sync_db_path is None:
            return read(self._conn, account_id)
        result = await self._run_local_read(lambda: self._read_selector_snapshot(read, account_id, scope is not None))
        if self._auth_scope != scope or self.self_id != account_id:
            return self._directory_account_unverified("The verified account changed during the read.")
        return result

    async def _run_local_read(self, read: Callable[[], int | dict]) -> int | dict:
        timing = _selector_timing.get()
        try:
            await self._selector_read_slots.acquire()
        except asyncio.CancelledError:
            if timing is not None:
                timing.cancel()
            raise
        if self._closing_clients:
            self._selector_read_slots.release()
            if timing is not None:
                timing.finish()
            raise RuntimeError("daemon is shutting down")
        if timing is not None:
            timing.mark("executor_queue")

        def run() -> int | dict:
            try:
                return read()
            finally:
                if timing is not None:
                    timing.finish()

        task = asyncio.create_task(asyncio.to_thread(run))
        self._selector_read_tasks.add(task)

        def finish(completed: asyncio.Task[int | dict]) -> None:
            self._selector_read_tasks.discard(completed)
            self._selector_read_slots.release()
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finish)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if timing is not None:
                timing.cancel()
            raise

    def _read_selector_snapshot(
        self,
        read: Callable[[sqlite3.Connection, int | None], int | dict],
        account_id: int | None,
        verify_account: bool,
    ) -> int | dict:
        from .entity_profile.repository import bound_profile_account

        def selector_read(conn: sqlite3.Connection) -> int | dict:
            timing = _selector_timing.get()
            if verify_account:
                if timing is not None:
                    timing.mark("account_check")
                if bound_profile_account(conn) != account_id:
                    return self._directory_account_unverified(
                        "The retained dialog directory belongs to a different account."
                    )
            if timing is not None:
                timing.mark("dialog_selection")
            return read(conn, account_id)

        return self._read_local_snapshot(selector_read)

    def _read_local_snapshot(self, read: Callable[[sqlite3.Connection], int | dict]) -> int | dict:
        assert self._sync_db_path is not None
        timing = _selector_timing.get()
        if timing is not None:
            timing.mark("reader_open")
        conn = open_sync_db_reader(self._sync_db_path)
        try:
            with read_snapshot(conn):
                return read(conn)
        finally:
            conn.close()

    def _resolve_dialog_id_from_conn(
        self,
        selector: DialogSelector,
        conn: sqlite3.Connection,
        self_id: int | None,
    ) -> int | dict:
        """Resolve a validated selector to one id or a stable failure response."""
        if selector.exact_id is not None:
            return ResolvedDialogId(selector.exact_id, read_dialog_directory_coverage(conn))
        assert selector.query is not None
        if selector.query.strip().casefold() in SELF_DIALOG_ALIASES:
            if type(self_id) is not int or self_id <= 0:
                return {"ok": False, "error": "daemon_not_ready", "message": "Account identity is not ready."}
            return ResolvedDialogId(self_id, read_dialog_directory_coverage(conn))
        directory_coverage = read_dialog_directory_coverage(conn)
        result = self._resolve_dialog_name(selector.query, conn)
        if isinstance(result, Resolved):
            return ResolvedDialogId(result.entity_id, directory_coverage)
        if isinstance(result, Candidates):
            return self._dialog_resolution_candidates_response(selector, result, directory_coverage)
        return self._local_dialog_resolution_no_match_response(selector, directory_coverage)

    async def _resolve_dialog_id_local(
        self,
        selector: DialogSelector,
    ) -> int | dict:
        """Resolve a read from the local directory without Telegram acquisition."""
        return await self._resolve_dialog_id(selector)

    @staticmethod
    def _local_dialog_resolution_no_match_response(
        selector: DialogSelector,
        coverage: DialogDirectoryCoverage,
    ) -> dict[str, object]:
        """Describe the actionable local-only recovery for an uncached selector."""
        response = DaemonAPIServer._dialog_resolution_no_match_response(selector, coverage)
        if selector.query is not None and selector.query.startswith("@"):
            response["required_action"] = (
                "Use an exact dialog id, or refresh the local dialog directory before retrying this username."
            )
        return response

    def _trace_service(self) -> DaemonAccountTraceService:
        observe = cast(Callable[..., None] | None, getattr(self._profile_observer, "observe_membership", None))
        return DaemonAccountTraceService(
            DaemonAccountTraceDeps(
                conn=self._conn,
                writer=self._writer,
                client=cast(_AccountTraceClientLike, self._client),
                resolve_dialog_id=self._resolve_dialog_id,
                self_id=self.self_id,
                logger=cast(AccountTraceLoggerLike, logger),
                rid=request_log_suffix,
                offer_profile_refresh=lambda: offer_durable_demand(
                    self._require_demand_sink(), DemandKind.ENTITY_PROFILE_REFRESH
                ),
                observe_membership=partial(observe, source="message_membership") if observe is not None else None,
            )
        )

    async def _trace_account_messages(self, req: dict) -> dict:
        """Return observable authored-message evidence for one account reference."""
        return await self._trace_service()._trace_account_messages(req)

    async def _list_messages_context_window(
        self,
        *,
        dialog_id: int,
        anchor_message_id: int,
        context_size: int,
    ) -> dict:
        """Delegate context-window reads to the reading service."""
        return await self._get_reading_service().list_messages_context_window(
            dialog_id=dialog_id,
            anchor_message_id=anchor_message_id,
            context_size=context_size,
        )

    # ------------------------------------------------------------------
    # list_messages — helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _maybe_encode_next_nav(
        messages: list[ReadMessage] | list[dict],
        limit: int,
        dialog_id: int,
        direction: str,
        direction_enum: HistoryDirection,
    ) -> str | None:
        """Delegate pagination encoding to the reading service."""
        return ReadingService.encode_next_navigation(
            messages=messages,
            limit=limit,
            dialog_id=dialog_id,
            direction=direction,
            direction_enum=direction_enum,
            logger=cast(_LoggerLike, logger),
            request_id=request_log_suffix,
        )

    async def _resolve_unread_position(
        self,
        dialog_id: int,
        unread_after_id: int | None,
    ) -> int | dict:
        """Delegate unread-position resolution to the reading service."""
        return await self._get_reading_service().resolve_unread_position(dialog_id, unread_after_id)

    # ------------------------------------------------------------------
    # list_messages — navigation decoding
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_history_navigation(
        navigation: str | None,
        dialog_id: int,
        direction: str,
        message_state: str,
        topic_id: int | None,
    ) -> tuple[int | None, str] | dict:
        """Delegate history-navigation decoding to the reading service."""
        return ReadingService.decode_history_navigation(
            navigation,
            dialog_id,
            direction,
            message_state,
            topic_id,
        )

    # ------------------------------------------------------------------
    # list_messages — main handler
    # ------------------------------------------------------------------

    async def _list_messages(self, req: dict[str, object]) -> dict:
        """Delegate list_messages orchestration to the reading service."""
        decoded = ReadingService.decode_list_messages(req)
        if isinstance(decoded, dict):
            return decoded
        result = await self._get_reading_service().list_messages(*decoded)
        if result.get("ok"):
            data = result.get("data")
            if isinstance(data, dict):
                dialog_id = data.get("dialog_id")
                if isinstance(dialog_id, int) and not isinstance(dialog_id, bool):
                    data["is_self"] = dialog_id == self.self_id
        return result

    # ------------------------------------------------------------------
    # search_messages
    # ------------------------------------------------------------------

    async def _search_messages(self, req: dict[str, object]) -> dict:
        """Delegate full-text search to the reading service."""
        decoded = ReadingService.decode_search_messages(req)
        if isinstance(decoded, dict):
            return decoded
        return await self._get_reading_service().search_messages(*decoded)

    # ------------------------------------------------------------------
    # list_dialogs
    # ------------------------------------------------------------------

    async def _list_dialogs(self, req: dict[str, object]) -> dict:
        """Delegate list_dialogs reads to the reading service."""
        await self._reproject_due_folder_memberships()
        scope = self._auth_scope
        account_id: int | None
        if self._directory_audit_requested(req):
            if scope is None or self.self_id != scope.account_id:
                return self._directory_account_unverified("The current account is not verified.")
            account_id = scope.account_id
        else:
            account_id = self._verified_folder_account()
        result = await self._get_reading_service().list_dialogs(
            ReadingService.directory_request(
                req,
                account_id=account_id,
                folder_snapshot_stale_after_seconds=self._policy.folder_snapshot_stale_after_seconds,
            )
        )
        if scope != self._auth_scope or (scope is not None and self.self_id != scope.account_id):
            return self._directory_account_unverified("The verified account changed during the read.")
        return result

    @staticmethod
    def _directory_audit_requested(req: dict[str, object]) -> bool:
        return (
            any(req.get(key) is not None for key in _DIRECTORY_AUDIT_KEYS)
            or (req.get("exclude_self") is not None and req.get("exclude_self") is not False)
            or (req.get("unread_only") is not None and req.get("unread_only") is not False)
            or req.get("message_state") == "draft"
        )

    @staticmethod
    def _directory_account_unverified(message: str) -> dict[str, object]:
        return {
            "ok": False,
            "error": "account_unverified",
            "message": message,
            "required_action": "Verify the current account and restart the directory traversal.",
        }

    async def _get_unread_summary(self, req: dict[str, object]) -> dict:
        """Delegate the Dialog-projection unread overview to the read service."""
        decoded = ReadingService.decode_unread_summary(req)
        if isinstance(decoded, dict):
            return decoded
        return await self._get_reading_service().get_unread_summary(decoded)

    async def _list_folders(self, _req: dict[str, object]) -> dict:
        from .folders.commands import folder_catalog_identity, folder_catalog_owner

        scope = self._auth_scope
        if scope is None or self.self_id != scope.account_id:
            return self._directory_account_unverified("The connected account is not verified.")

        def owner_matches(conn: sqlite3.Connection) -> bool:
            owner = folder_catalog_owner(conn)
            return owner is None or owner == scope.account_id

        if self._sync_db_path is None:
            owner_verified = owner_matches(self._conn)
        else:
            owner_verified = cast(bool, await self._run_local_read(lambda: self._read_local_snapshot(owner_matches)))
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the read.")
        if not owner_verified:
            return self._directory_account_unverified("The retained folder catalog belongs to a different account.")
        await self._reproject_due_folder_memberships()

        def read(conn: sqlite3.Connection) -> dict:
            owner, version = folder_catalog_identity(conn, scope.account_id)
            if owner is not None and owner != scope.account_id:
                return self._directory_account_unverified("The retained folder catalog belongs to a different account.")
            return {
                "ok": True,
                "data": {
                    "account_id": scope.account_id,
                    "catalog_version": version,
                    "folders": folder_summaries(conn, account_id=scope.account_id),
                    "directory_coverage": read_dialog_directory_coverage(conn).to_wire(),
                    "folder_snapshot": folder_snapshot(
                        conn,
                        stale_after_seconds=self._policy.folder_snapshot_stale_after_seconds,
                        account_id=scope.account_id,
                    ),
                },
            }

        if self._sync_db_path is None:
            response = read(self._conn)
        else:
            response = cast(dict, await self._run_local_read(lambda: self._read_local_snapshot(read)))
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the read.")
        return response

    # list_topics
    # ------------------------------------------------------------------

    async def _list_topics(self, req: dict[str, object]) -> dict:
        """Project retained topic facts and enumeration coverage without acquisition."""
        try:
            selector = required_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog"))
        except DialogSelectorError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}

        resolved = await self._resolve_dialog_id(selector)
        if isinstance(resolved, dict):
            return resolved
        dialog_id = resolved

        if dialog_id == self.self_id:
            return {
                "ok": False,
                "error": "saved_messages_not_supported",
                "message": "Saved Messages is a personal self-dialog and does not contain forum topics.",
                "required_action": "Use ListMessages to read Saved Messages, or ListDialogs to find the intended bot or forum.",
            }

        rows = self._topic_rows(dialog_id)
        catalog = TopicCatalogRepository(self._conn).coverage(dialog_id)
        topics = [
            {
                "id": int(cast(int | str, row[0])),
                "title": row[1],
                "icon_emoji_id": row[2],
                "date": row[3],
                "icon_emoji": row[4],
                "icon_color": row[5],
                "pinned": None if row[6] is None else bool(row[6]),
                "hidden": None if row[7] is None else bool(row[7]),
                "snapshot_at": row[8],
            }
            for row in rows
        ]
        empty_reason = None
        if not topics:
            empty_reason = {
                "complete": "no_active_topics",
                "not_applicable": "not_topic_capable",
            }.get(
                str(catalog["coverage"]),
                "topic_catalog_not_observed" if catalog["coverage"] == "not_observed" else "topic_catalog_partial",
            )
        data = {"topics": topics, "dialog_id": dialog_id, "catalog": catalog, "empty_reason": empty_reason}
        return {"ok": True, "data": data}

    def _topic_rows(self, dialog_id: int) -> list[tuple[object, ...]]:
        return cast(
            list[tuple[object, ...]],
            self._conn.execute(_LIST_TOPICS_SQL, (dialog_id,)).fetchall(),
        )

    # ------------------------------------------------------------------
    # get_me
    # ------------------------------------------------------------------

    async def _get_me(self, req: dict[str, object]) -> dict:
        """Return the daemon-owned account identity snapshot.

        Request: no parameters.
        Response data: {"id", "first_name", "last_name", "username"}.
        Errors: not_found.
        """
        if self.self_profile is None:
            return {"ok": False, "error": "not_found", "message": "account info unavailable"}
        return {"ok": True, "data": dict(self.self_profile)}

    def _get_account_protection(self, req: dict[str, object]) -> dict[str, object]:
        """Return the current process-local account-protection status."""
        del req
        status = self._health_status()
        safety = self._account_safety_status() if self._account_safety_status is not None else None
        if not status.open and safety is None:
            return {"ok": True, "data": {"account_protection": None, "telegram_connected": self._telegram_connected()}}
        protection: dict[str, object] = {
            "status": "active",
            "outbound_acquisition": "blocked",
            "recovery": "manual",
            "notice": (
                "Background Telegram acquisition is blocked by account protection. Retained local reads remain "
                "available; use this result's source and coverage to assess requested data. New incoming data and "
                "freshness may be limited. Recovery requires operator action."
            ),
        }
        if status.reason is not None:
            protection["reason"] = status.reason
        if status.opened_at is not None:
            protection["opened_at"] = status.opened_at
        if safety is not None:
            protection.update(safety)
            protection["recovery"], protection["notice"] = _account_recovery_notice(
                safety.get("automatic_resume"), safety.get("reason"), safety.get("historical_unknown_request_count")
            )
        return {
            "ok": True,
            "data": {"account_protection": protection, "telegram_connected": self._telegram_connected()},
        }

    def _telegram_connected(self) -> bool:
        return self._transport_connected() if self._transport_connected is not None else True

    async def _recover_account(self, req: dict[str, object]) -> dict[str, object]:
        generation = req.get("expected_generation")
        if not isinstance(generation, str) or not generation or req.get("acknowledge_unknown_outcome") is not True:
            return {"ok": False, "error": "recovery_not_available"}
        if self._account_recovery is None:
            return {"ok": False, "error": "recovery_not_available"}
        try:
            await self._account_recovery(generation, True)
        except ValueError:
            safety = self._account_safety_status() if self._account_safety_status is not None else None
            if safety is not None and safety.get("generation") != generation:
                return {"ok": False, "error": "stale_protection_generation"}
            return {"ok": False, "error": "recovery_not_eligible"}
        except RuntimeError, TelegramRpcThrottled:
            return {"ok": False, "error": "safety_storage_failure"}
        return {"ok": True, "data": {"recovery": "authorized", "restart_scheduled": True}}

    async def _logout_account(self, req: dict[str, object]) -> dict[str, object]:
        """Unpublish account identity only after the owned gate confirms logout."""
        del req
        if self._account_logout is None:
            return {"ok": False, "error": "logout_not_available"}
        try:
            await self._account_logout()
        except ValueError:
            return {"ok": False, "error": "logout_not_eligible"}
        except RuntimeError, TelegramRpcThrottled:
            return {"ok": False, "error": "logout_not_confirmed"}
        self._ready = False
        self.self_id = None
        self.self_profile = None
        await self._publish_auth_scope(None)
        return {"ok": True, "data": {"logout": "confirmed", "restart_scheduled": True}}

    # ------------------------------------------------------------------
    # mark_dialog_for_sync
    # ------------------------------------------------------------------

    async def _repair_message(self, req: dict[str, object]) -> dict:
        from .entity_profile.repository import bound_profile_account
        from .messages.sqlite_hydration_jobs import request_rich_composition_repair

        dialog_id = _coerce_int(req.get("dialog_id"), 0)
        message_id = _coerce_int(req.get("message_id"), 0)
        scope = self._auth_scope
        if not dialog_id or message_id <= 0 or scope is None or self.self_id != scope.account_id:
            return {"ok": False, "error": "invalid_or_unverified", "message": "Invalid message or unverified account."}

        def persist(conn: sqlite3.Connection) -> dict[str, object]:
            with write_transaction(conn):
                if self._auth_scope != scope or bound_profile_account(conn) != scope.account_id:
                    return {"status": "account_unverified"}
                return request_rich_composition_repair(conn, dialog_id, message_id, now=int(time.time()))

        data = await self._writer.run(persist)
        if data["status"] == "queued":
            offer_durable_demand(self._require_demand_sink(), DemandKind.BACKFILL_HYDRATION_BATCH)
        return {"ok": True, "data": data}

    async def _mark_dialog_for_sync(self, req: dict[str, object]) -> dict:
        """Persist explicit full-history intent and report factual coverage."""
        dialog_id = _coerce_int(req.get("dialog_id", 0), 0)
        enable = bool(req.get("enable", True))
        now = int(time.time())

        def persist(conn: sqlite3.Connection) -> EnrollmentOutcome:
            with write_transaction(conn):
                outcome = enable_history(conn, dialog_id, now=now) if enable else disable_history(conn, dialog_id)
                if enable and self._hydration_requester is not None:
                    self._hydration_requester(conn, dialog_id, now)
                if enable:
                    TopicCatalogRepository(conn).request(dialog_id, "enrollment")
                return outcome

        outcome = await self._writer.run(persist)
        if enable:
            if outcome.action in {
                "queue_full_history",
                "already_syncing",
            }:
                offer_durable_demand(self._require_demand_sink(), DemandKind.FULL_SYNC_PAGE)
            elif outcome.action == "request_delta_refresh":
                offer_durable_demand(self._require_demand_sink(), DemandKind.DELTA_GAP_FILL)
            offer_durable_demand(
                self._require_demand_sink(),
                DemandKind.BACKFILL_HYDRATION_BATCH,
                DemandKind.READ_RECEIPT_BATCH,
                DemandKind.TOPIC_SNAPSHOT,
            )
        logger.info("mark_dialog_for_sync dialog_id=%d enable=%s", dialog_id, enable)
        return {
            "ok": True,
            "data": {
                "dialog_id": dialog_id,
                "enabled": outcome.enabled,
                "history_sync_state": history_sync_state(outcome.coverage_status),
                "action": outcome.action,
                "blocked_reason": outcome.blocked_reason,
                "full_history_will_be_fetched": outcome.full_history_will_be_fetched,
            },
        }

    # ------------------------------------------------------------------
    # get_sync_status
    # ------------------------------------------------------------------

    @staticmethod
    def _profile_job_error(code: str, message: str) -> dict[str, object]:
        return {
            "ok": False,
            "error": code,
            "message": f"{message} Action: check the exact entity and verified account.",
        }

    def _profile_job_status(self, req: dict[str, object]) -> dict[str, object]:
        entity_id = self._get_entity_info_service().extract_profile_job_entity_id(req)
        if isinstance(entity_id, dict):
            return entity_id
        scope = self._auth_scope
        if scope is None or self.self_id != scope.account_id:
            return self._profile_job_error("account_unverified", "The current account is not verified.")
        try:
            repository = EntityProfileRepository(self._conn, section_ttl_seconds=self._policy.entity_detail_ttl_seconds)
            durable, revision = repository.inspect_refresh_job(entity_id, scope.account_id)
        except PermissionError:
            return self._profile_job_error("account_unverified", "The persisted account does not match.")
        except sqlite3.Error, ValueError, TypeError, KeyError:
            return self._profile_job_error("profile_job_unavailable", "The profile job could not be read.")
        if self._auth_scope != scope or self.self_id != scope.account_id:
            return self._profile_job_error("account_unverified", "The current account changed during the read.")
        live = self._profile_job_live(revision)
        return {
            "ok": True,
            "data": {
                "view": "profile_job",
                "entity_id": entity_id,
                "observed_at": int(time.time()),
                "consistency": "live",
                "durable": durable,
                "live": live,
            },
        }

    def _profile_job_live(self, revision: WorkRevision | None) -> dict[str, object]:
        if revision is None:
            return {
                "availability": "unavailable",
                "persistence": "process",
                "unavailable_reason": "no_current_revision",
            }
        if self._profile_job_inspector is None:
            return {
                "availability": "unavailable",
                "persistence": "process",
                "unavailable_reason": "coordinator_unavailable",
            }
        try:
            snapshot = self._profile_job_inspector(revision)
            keys = (
                "coordinator_state",
                "active_for_target",
                "active_revision_matches",
                "selected_for_kind",
                "excluded",
                "hold_kind",
                "reason",
                "retry_after_seconds",
                "attempts",
                "invocation_remaining_seconds",
            )
            return {"availability": "available", "persistence": "process", **{key: snapshot[key] for key in keys}}
        except KeyError, RuntimeError, ValueError, TypeError:
            return {
                "availability": "unavailable",
                "persistence": "process",
                "unavailable_reason": "coordinator_unavailable",
            }

    async def _get_sync_status(self, req: dict[str, object]) -> dict:
        """Return local dialog status or the private exact profile job view."""
        if req.get("view") is not None:
            if req.get("view") != "profile_job" or "dialog_id" in req:
                return self._profile_job_error("invalid_arguments", "Use only an exact profile entity id.")
            return self._profile_job_status(req)
        if "entity_id" in req:
            return self._profile_job_error("invalid_arguments", "Use the profile job view with an entity id.")
        scope, account_id = self._auth_scope, self.self_id
        result, channel_id, observed_now = await self._await_history_sync_status(req)
        if self._auth_scope != scope or self.self_id != account_id:
            return self._directory_account_unverified("The verified account changed during the read.")
        result["data"]["message_delivery"] = self._message_delivery_for_dialog(channel_id, observed_now)
        return result

    async def _await_history_sync_status(self, req: dict[str, object]) -> tuple[dict, int | None, int]:
        """Own at most one status reader until its thread has actually settled."""
        while self._status_read_task is not None:
            previous = self._status_read_task
            await asyncio.wait({previous})
            if self._status_read_task is previous:
                self._status_read_task = None
        if self._closing_clients:
            raise RuntimeError("daemon is shutting down")
        task = asyncio.create_task(asyncio.to_thread(self._read_history_sync_status, dict(req)))
        task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
        self._status_read_task = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._status_read_task is task:
                self._status_read_task = None

    def _read_history_sync_status(self, req: dict[str, object]) -> tuple[dict, int | None, int]:
        if self._sync_db_path is None:
            raise RuntimeError("sync database path is unavailable")
        conn = open_sync_db_reader(self._sync_db_path)
        try:
            return self._get_history_sync_status(conn, req)
        finally:
            conn.close()

    def _get_history_sync_status(  # noqa: PLR0914
        self, conn: sqlite3.Connection, req: dict[str, object]
    ) -> tuple[dict, int | None, int]:
        """Return local sync status and message statistics for a dialog."""
        dialog_id = _coerce_int(req.get("dialog_id", 0), 0)
        row = cast(tuple[object, ...] | None, conn.execute(_GET_SYNC_STATUS_SQL, (dialog_id,)).fetchone())

        if row is not None:
            persisted_status = cast(str, row[0])
            last_synced_at = cast(int | None, row[1])
            last_event_at = cast(int | None, row[2])
            sync_progress = cast(int | None, row[3])
            total_messages = cast(int | None, row[4])
            access_lost_at = cast(int | None, row[5])
            last_delta_checked_at = cast(int | None, row[6])
            delta_refresh_requested_at = cast(int | None, row[7])
            access_revalidation = (cast(int | None, row[8]), cast(int | None, row[9]))
            enrollment_enabled = bool(row[10]) if row[10] is not None else None
            history_depth_complete = bool(row[11])
        else:
            persisted_status = None
            last_synced_at = None
            last_event_at = None
            sync_progress = None
            total_messages = None
            access_lost_at = None
            last_delta_checked_at = None
            delta_refresh_requested_at = None
            access_revalidation = (None, None)
            intent = read_intent(conn, dialog_id)
            enrollment_enabled = intent.enabled
            history_depth_complete = False

        count_row = cast(tuple[object] | None, conn.execute(_COUNT_SYNCED_MESSAGES_SQL, (dialog_id,)).fetchone())
        message_count = int(cast(int | str, count_row[0])) if count_row is not None else 0
        latest = cast(tuple[int, int] | None, conn.execute(_LATEST_RETAINED_MESSAGE_SQL, (dialog_id,)).fetchone())
        observed_now = int(time.time())
        sync_read_model = build_sync_read_model(
            persisted_status=persisted_status,
            history_depth_complete=history_depth_complete,
            enrollment_enabled=enrollment_enabled,
            last_synced_at=last_synced_at,
            last_event_at=last_event_at,
            last_delta_checked_at=last_delta_checked_at,
            saved_message_count=message_count,
            total_messages=total_messages,
            now=observed_now,
        )

        data: dict = {
            "dialog_id": dialog_id,
            "latest_retained_message": None if latest is None else {"message_id": latest[0], "sent_at": latest[1]},
            "delta_refresh_requested_at": delta_refresh_requested_at,
            "sync_progress_message_id": sync_progress,
            "delete_detection": (
                "reliable (channel)"
                if dialog_id < 0
                else "paused (DM; older deletions may be stale)"
                if _dm_deletion_reconciliation_is_blocked(conn)
                else "best-effort weekly (DM)"
            ),
            "access_lost_at": access_lost_at,
            "access_last_revalidated_at": access_revalidation[0],
            "access_next_revalidate_at": access_revalidation[1],
            "automatic_group_sync": self._automatic_group_status(
                dialog_id, enrollment_enabled, persisted_status, observed_now, conn=conn
            ),
            **sync_read_model.to_wire(),
        }
        if sync_read_model.sync_status is SyncStatus.ACCESS_LOST and total_messages is None:
            data["archived_message_count"] = message_count
        return {"ok": True, "data": data}, self._status_channel_id(conn, dialog_id), observed_now

    @staticmethod
    def _status_channel_id(conn: sqlite3.Connection, dialog_id: int) -> int | None:
        """Resolve the channel identity needed by the live delivery snapshot."""
        identity = read_dialog_identities(conn, (dialog_id,)).get(dialog_id)
        if identity is not None and identity.dialog_type in {
            DialogType.CHANNEL,
            DialogType.SUPERGROUP,
            DialogType.FORUM,
        }:
            raw_id, peer_type = telethon_utils.resolve_id(dialog_id)
            if peer_type.__name__ == "PeerChannel":
                return raw_id
        return None

    def _message_delivery_for_dialog(self, channel_id: int | None, observed_now: int) -> dict[str, object]:
        snapshot = (
            self._message_delivery_snapshot(channel_id)
            if self._message_delivery_snapshot is not None
            else {"observed_at_ms": observed_now * 1000, "account": {}}
        )
        return _project_message_delivery(snapshot)

    def _automatic_group_status(
        self, dialog_id: int, enabled: bool | None, coverage: str | None, now: int, *, conn: sqlite3.Connection
    ) -> dict[str, object]:
        row, retry_row = self._automatic_group_rows(dialog_id, conn=conn)
        policy = self._policy.automatic_group_history
        facts = AutomaticGroupFacts(
            enrollment_enabled=enabled,
            is_group=None if row is None else _automatic_group_type(row[0]),
            members=None if row is None else cast(int | None, row[1]),
            created=None if row is None else cast(int | None, row[2]),
            coverage_status=coverage,
            retry_at=None if retry_row is None else _coerce_int(retry_row[0], 0),
        )
        return automatic_group_status(
            facts,
            now=now,
            max_members=None if policy is None else policy.max_members,
            recent_days=None if policy is None else policy.recent_days,
        )

    def _automatic_group_rows(
        self, dialog_id: int, *, conn: sqlite3.Connection | None = None
    ) -> tuple[tuple[object, object, object] | None, tuple[object] | None]:
        conn = self._conn if conn is None else conn
        row = read_automatic_group_metadata(conn, dialog_id)
        retry_row = cast(
            tuple[object] | None,
            conn.execute(
                "SELECT value FROM daemon_state WHERE key=?", (f"automatic_group_history_retry:{dialog_id}",)
            ).fetchone(),
        )
        return row, retry_row

    async def _recover_dialog_directory(self, req: dict[str, object]) -> dict[str, object]:
        """Start a new unpublished attempt only after a semantic-invalid latch."""

        def persist(conn: sqlite3.Connection) -> dict[str, object]:
            with write_transaction(conn):
                return recover_invalid_generation_in_transaction(conn)

        result = await self._writer.run(persist)
        if result["ok"]:
            return {"ok": True, "data": result}
        return {"ok": False, "error": result["error"], "data": {"state": result["state"]}}

    # ------------------------------------------------------------------
    # list_conversation_changes
    # ------------------------------------------------------------------

    async def _list_conversation_changes(self, req: dict[str, object]) -> dict:
        """Return one globally ordered, snapshot-bounded conversation-change page."""
        return query_conversation_changes(self._conn, req, self._conversation_changes_token_codec)

    async def _list_mentions(self, req: dict[str, object]) -> dict:
        """Return one newest-first page of recorded mentions, read off the event loop."""
        try:
            request = parse_mentions_request(req)
        except DialogSelectorError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}
        except ValueError as exc:
            return {"ok": False, "error": "invalid_input", "message": str(exc)}
        dialog_id = None
        if request.selector is not None:
            resolved = await self._resolve_dialog_id(request.selector)
            if isinstance(resolved, dict):
                return resolved
            dialog_id = resolved

        def read(conn: sqlite3.Connection) -> dict:
            access = MentionAccess(self._policy.mention_profiles, self._policy.context_messages, self.self_id)
            return query_mentions(conn, request, dialog_id, access)

        if self._sync_db_path is None:
            return read(self._conn)
        return cast(dict, await self._run_local_read(lambda: self._read_local_snapshot(read)))

    # ------------------------------------------------------------------
    # get_entity_info
    # ------------------------------------------------------------------

    def _get_entity_info_service(self) -> DaemonEntityInfoService:
        return self._profile_owner.get()

    def _verified_folder_account(self) -> int | None:
        return self._identity.verified_account()

    async def _get_entity_info(self, req: dict[str, object]) -> dict:
        """Type-tagged entity inspector covering 5 Telegram entity kinds."""
        started_at = time.perf_counter()
        result = await self._get_entity_info_service().get_entity_info(req)
        fetched_at = time.perf_counter()
        if result.get("error") == "entity_info_pending" and self._health_status().open:
            return _account_protection_error()
        if result.get("error") == "entity_not_observed":
            coverage = await self._run_selector_read(lambda conn, _account_id: self._entity_miss_coverage(conn))
            assert isinstance(coverage, dict)
            if coverage.get("error") == "account_unverified":
                return coverage
            result.update(coverage)
        logger.info(
            "entity_info_dispatch_timing service_s=%.3f%s",
            fetched_at - started_at,
            request_log_suffix(),
        )
        return result

    async def shutdown_clients(self) -> None:
        """Close keepalive transports and settle requests before closing SQLite."""
        self._closing_clients = True
        handlers = tuple(self._client_handlers)
        for handler in handlers:
            self._client_handlers[handler].transport.abort()
            handler.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if self._status_read_task is not None:
            await asyncio.gather(self._status_read_task, return_exceptions=True)
        if self._selector_read_tasks:
            await asyncio.gather(*self._selector_read_tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        """Stop profile refresh tasks before the daemon closes SQLite."""
        self._closing_clients = True
        if self._status_read_task is not None:
            await asyncio.gather(self._status_read_task, return_exceptions=True)
        if self._selector_read_tasks:
            await asyncio.gather(*self._selector_read_tasks, return_exceptions=True)
        if self._owns_profile_service:
            await self._profile_owner.shutdown()

    # ------------------------------------------------------------------
    # list_unread_messages
    # ------------------------------------------------------------------

    async def _list_unread_messages(self, req: dict[str, object]) -> dict[str, object]:
        """Acquire unread facts and apply the MCP projection before Unix IPC."""
        from .inbox_projection import project_inbox_payload

        options = None
        if req.get("preview_chars") is not None:
            parsed_options = _parse_inbox_projection_options(req)
            if isinstance(parsed_options, dict):
                return parsed_options
            options = parsed_options
        decoded = ReadingService.decode_inbox(req)
        if isinstance(decoded, dict):
            return dict(decoded)
        response = await self._get_reading_service().list_unread_messages(decoded)
        if options is None:
            return dict(response)
        if response["ok"] is False:
            return dict(response)
        with timing_phase("response_shape"):
            payload = project_inbox_payload(
                options,
                response["data"],
                applied_since_utc=cast(str | None, req.get("since_utc")),
            )
            if payload is None:
                return {
                    "ok": False,
                    "error": "response_budget_exceeded",
                    "message": "Inbox metadata exceeds response_chars. Action: narrow include_dialog_types or reduce dialogs_per_page.",
                }
            return {"ok": True, "data": payload, "inbox_projected": True}

    # ------------------------------------------------------------------
    # record_telemetry
    # ------------------------------------------------------------------

    async def _record_telemetry(self, req: dict[str, object]) -> dict:
        """Write one bounded ``mcp.call`` observation to ``runtime_observations``.

        Retention is owned by the asynchronous runtime observation sink.
        """
        event, error = _normalize_telemetry_event(req)
        if error is not None:
            return error
        assert event is not None
        outcome = _normalize_telemetry_outcome(event)
        if isinstance(outcome, dict):
            return outcome
        event["outcome"], event["error_code"] = outcome
        try:
            sink = self._runtime_observation_sink
            if sink is None:
                return {"ok": False, "error": "internal", "message": "runtime observation sink is not bound"}
            sink.record(
                kind="mcp.call",
                observed_at_ms=int(float(cast(float, event.get("timestamp", time.time()))) * 1000),
                operation_id=cast(str | None, event.get("operation_id")),
                tool_name=str(event["tool_name"]),
                tool_capability=cast(str | None, event.get("tool_capability")),
                contract_version=cast(int | None, event.get("contract_version")),
                duration_ms=float(cast(float, event.get("duration_ms", 0))),
                result_count=int(cast(int, event.get("result_count", 0))),
                has_cursor=bool(event.get("has_cursor")),
                page_depth=int(cast(int, event.get("page_depth", 1))),
                has_filter=bool(event.get("has_filter")),
                outcome=str(event.get("outcome", "success")),
                reason_code=cast(str | None, event.get("error_code")),
                error_type=cast(str | None, event.get("error_type")),
                payload=_mcp_timing_payload(event),
            )
        except Exception as exc:
            logger.exception("record_telemetry failed: %s", exc)
            return {"ok": False, "error": "internal", "message": "internal error"}
        return {"ok": True}

    # ------------------------------------------------------------------
    # submit_feedback
    # ------------------------------------------------------------------

    def _draft_selector(self, req: dict[str, object]) -> DialogSelector | dict[str, object]:
        if type(self.self_id) is not int or self.self_id <= 0:
            return {"ok": False, "error": "daemon_not_ready", "message": "Account identity is not ready."}
        account_id = req.get("account_id", self.self_id)
        if type(account_id) is not int or account_id != self.self_id:
            return {"ok": False, "error": "account_mismatch", "message": "Use the connected Telegram account."}
        try:
            return required_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog"))
        except DialogSelectorError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}

    async def _draft_request(self, req: dict[str, object]) -> dict[str, object]:
        selector = self._draft_selector(req)
        if isinstance(selector, dict):
            return selector
        resolved = await self._resolve_dialog_id_local(selector)
        if isinstance(resolved, dict):
            return resolved
        return {
            **{key: value for key, value in req.items() if key != "dialog"},
            "dialog_id": int(resolved),
            "account_id": self.self_id,
        }

    async def _fetch_message_media(self, req: dict[str, object]) -> dict[str, object]:
        dialog_id, message_id = req.get("dialog_id"), req.get("message_id")
        if type(dialog_id) is not int or dialog_id == 0 or type(message_id) is not int or message_id <= 0:
            return {"ok": False, "error": "invalid_arguments", "message": "Expected exact dialog and message ids."}
        service = self._message_image_service
        if service is None:
            return {"ok": False, "error": "daemon_not_ready", "message": "Media service is not ready."}
        return _image_response(await service.fetch(dialog_id, message_id))

    async def _get_draft(self, req: dict[str, object]) -> dict[str, object]:
        selector = self._draft_selector(req)
        if isinstance(selector, dict):
            return selector
        topic_id = req.get("topic_id")
        subdialog_peer_id = req.get("subdialog_peer_id")
        history_id = req.get("history_id")

        def read(conn: sqlite3.Connection, current_account: int | None) -> dict[str, object]:
            resolved: int | dict[str, object] | None
            if selector.exact_id is not None:
                resolved = selector.exact_id
            elif selector.query is not None and selector.query.strip().casefold() in SELF_DIALOG_ALIASES:
                resolved = current_account
            else:
                resolved = self._resolve_dialog_id_from_conn(selector, conn, current_account)
            if isinstance(resolved, dict):
                return resolved
            request = {
                "dialog_id": None if resolved is None else int(resolved),
                "topic_id": topic_id,
                "subdialog_peer_id": subdialog_peer_id,
                "history_id": history_id,
            }
            return read_draft_request(conn, request, account_id=current_account)

        return cast(dict[str, object], await self._run_selector_read(read))

    def _verified_directory_scope(self) -> TelegramAuthScope | None:
        scope = self._auth_scope
        return scope if scope is not None and self.self_id == scope.account_id else None

    def _directory_scope_current(self, scope: TelegramAuthScope) -> bool:
        return self._auth_scope == scope and self.self_id == scope.account_id

    @staticmethod
    def _directory_command_payload(req: dict[str, object]) -> dict[str, object]:
        return {
            key: value for key, value in req.items() if key not in {"method", "request_id", "operation_id", "timezone"}
        }

    async def _get_folder(self, req: dict[str, object]) -> dict[str, object]:
        from .folders.commands import read_folder

        scope = self._auth_scope
        folder_id = req.get("folder_id")
        if scope is None or self.self_id != scope.account_id:
            return self._directory_account_unverified("The connected account is not verified.")
        if type(folder_id) is not int:
            return {"ok": False, "error": "invalid_arguments", "required_action": "Supply an exact folder ID."}

        def read(conn: sqlite3.Connection) -> dict[str, object]:
            return read_folder(conn, scope.account_id, folder_id)

        if self._sync_db_path is None:
            data = read(self._conn)
        else:
            data = cast(dict[str, object], await self._run_local_read(lambda: self._read_local_snapshot(read)))
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the read.")
        return {"ok": True, **data}

    async def _manage_folder(self, req: dict[str, object]) -> dict[str, object]:
        from pydantic import ValidationError

        from .folders.arguments import FolderCommandArguments

        if self._folder_commands is None:
            return {"ok": False, "error": "daemon_not_ready", "required_action": "Folder commands are not ready."}
        scope = self._verified_directory_scope()
        if scope is None:
            return self._directory_account_unverified("The connected account is not verified.")
        payload = self._directory_command_payload(req)
        try:
            command = FolderCommandArguments.model_validate(payload, strict=True)
        except ValidationError:
            return {
                "ok": False,
                "error": "invalid_arguments",
                "required_action": "Check action-specific folder arguments.",
            }
        result = await self._folder_commands.execute(command.model_dump(exclude_unset=True))
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the command.")
        return result

    async def _manage_contact_note(self, req: dict[str, object]) -> dict[str, object]:
        if self._contact_note_commands is None:
            return {"ok": False, "error": "daemon_not_ready", "required_action": "Contact note commands are not ready."}
        scope = self._verified_directory_scope()
        if scope is None:
            return self._directory_account_unverified("The connected account is not verified.")
        allowed = {
            "method",
            "request_id",
            "operation_id",
            "timezone",
            "dialog_id",
            "action",
            "expected_version",
            "operation_key",
            "text",
            "drop_formatting",
        }
        if set(req) - allowed:
            return {"ok": False, "error": "invalid_arguments", "required_action": "Check contact note arguments."}
        result = await self._contact_note_commands.execute(req)
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the command.")
        if "error" in result:
            return {
                "ok": False,
                "error": result["error"],
                "required_action": _contact_note_error_action(result["error"], req.get("action")),
            }
        return {"ok": True, "account_id": scope.account_id, "operation_key": req.get("operation_key"), **result}

    async def _list_contacts(self, req: dict[str, object]) -> dict[str, object]:
        from pydantic import ValidationError

        from .contacts.arguments import ContactListArguments
        from .contacts.repository import read_contacts

        scope = self._verified_directory_scope()
        if scope is None:
            return self._directory_account_unverified("The connected account is not verified.")
        payload = self._directory_command_payload(req)
        try:
            args = ContactListArguments.model_validate(payload, strict=True)
        except ValidationError:
            return {"ok": False, "error": "invalid_arguments", "required_action": "Check limit and after_entity_id."}
        data = read_contacts(self._conn, scope.account_id, limit=args.limit, after_entity_id=args.after_entity_id)
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the read.")
        return {"ok": True, **data}

    async def _manage_contact(self, req: dict[str, object]) -> dict[str, object]:
        from pydantic import ValidationError

        from .contacts.arguments import ContactCommandArguments

        if self._contact_commands is None:
            return {"ok": False, "error": "daemon_not_ready", "required_action": "Contact commands are not ready."}
        scope = self._verified_directory_scope()
        if scope is None:
            return self._directory_account_unverified("The connected account is not verified.")
        payload = self._directory_command_payload(req)
        try:
            command = ContactCommandArguments.model_validate(payload, strict=True)
        except ValidationError:
            return {
                "ok": False,
                "error": "invalid_arguments",
                "required_action": "Check action-specific contact arguments.",
            }
        result = await self._contact_commands.execute(command.model_dump(exclude_unset=True, exclude={"timezone"}))
        if not self._directory_scope_current(scope):
            return self._directory_account_unverified("The connected account changed during the command.")
        return result

    async def _manage_draft(self, req: dict[str, object]) -> dict[str, object]:
        resolved = await self._draft_request(req)
        if resolved.get("ok") is False:
            return resolved
        if self._draft_commands is None:
            return {"ok": False, "error": "daemon_not_ready", "message": "Draft commands are not ready."}
        return await self._draft_commands.execute(resolved)

    async def _manage_scheduled_message(self, req: dict[str, object]) -> dict[str, object]:
        resolved = await self._draft_request(req)
        if resolved.get("ok") is False:
            return resolved
        if self._scheduled_commands is None:
            return {"ok": False, "error": "daemon_not_ready", "message": "Scheduled commands are not ready."}
        return await self._scheduled_commands.execute(
            {key: value for key, value in resolved.items() if key not in {"method", "request_id", "operation_id"}}
        )

    async def _submit_feedback(self, req: dict) -> dict:
        """Delegate feedback submission to the daemon-wired application service."""
        if self._feedback_service is None:
            return {"ok": False, "error": "internal", "message": "feedback database not initialised"}
        return await self._feedback_service.submit_feedback(req)

    # ------------------------------------------------------------------
    # update_feedback_status
    # ------------------------------------------------------------------

    async def _update_feedback_status(self, req: dict) -> dict:
        """Delegate feedback status changes to the daemon-wired application service."""
        if self._feedback_service is None:
            return {"ok": False, "error": "internal", "message": "feedback database not initialised"}
        return await self._feedback_service.update_feedback_status(req)

    # ------------------------------------------------------------------
    # get_usage_stats
    # ------------------------------------------------------------------

    async def _get_usage_stats(self, req: dict[str, object]) -> dict:
        return await self._get_activity_stats_service().get_usage_stats(req)

    # ------------------------------------------------------------------
    # get_dialog_stats
    # ------------------------------------------------------------------

    async def _get_dialog_stats(self, req: dict[str, object]) -> dict:
        return await self._get_activity_stats_service().get_dialog_stats(req)

    # ------------------------------------------------------------------
    # get_my_recent_activity
    # ------------------------------------------------------------------

    async def _get_my_recent_activity(self, req: dict[str, object]) -> dict:
        return await self._get_activity_stats_service().get_my_recent_activity(req)

    # ------------------------------------------------------------------
    # upsert_entities
    # ------------------------------------------------------------------

    async def _upsert_entities(self, req: dict[str, object]) -> dict:
        """Batch upsert entity rows into sync.db entities table.

        Request: entities (list of {"id": int, "type": str, "name": str,
        "username": str|None}, max 10000).
        Response: {"ok": true, "upserted": int} on success.
        Errors: invalid_input (not a list or >10000), internal.
        """
        entities_obj = req.get("entities", [])
        entities = entities_obj if isinstance(entities_obj, list) else []
        if not isinstance(entities, list) or len(entities) > _UPSERT_ENTITIES_MAX_LEN:
            return {"ok": False, "error": "invalid_input", "message": "entities must be a list (max 10000)"}
        if not entities:
            return {"ok": True, "upserted": 0}
        now = int(time.time())
        try:
            mapped_entities = [cast(Mapping[str, object], e) for e in entities]
            snapshots = [
                EntitySnapshot(
                    entity_id=cast(int, e["id"]),
                    entity_type=cast(str, e["type"]),
                    name=cast(str | None, e.get("name") or None),
                    username=cast(str | None, e.get("username")),
                    name_normalized=latinize(str(e["name"])) if e.get("name") else None,
                    updated_at=now,
                )
                for e in mapped_entities
            ]

            def persist(conn: sqlite3.Connection) -> None:
                with write_transaction(conn):
                    upsert_entity_snapshots(conn, snapshots)

            await self._writer.run(persist)
            return {"ok": True, "upserted": len(entities)}
        except Exception as exc:
            logger.exception("upsert_entities failed: %s", exc)
            return {"ok": False, "error": "internal", "message": "internal error"}

    # ------------------------------------------------------------------
    # resolve_entity
    # ------------------------------------------------------------------

    async def _resolve_entity(self, req: dict[str, object]) -> dict:
        """Fuzzy entity resolution from sync.db entities table.

        Request: query (str — @username or fuzzy name).
        Response data: {"result": "resolved", "entity_id", "display_name"}
        or {"result": "candidates", "matches": [...]}
        or {"result": "not_found", "query"}.
        Errors: missing_query.
        """
        query_obj = req.get("query", "")
        query = query_obj if isinstance(query_obj, str) else ""
        if not query:
            return {"ok": False, "error": "missing_query"}

        result = await self._run_selector_read(
            lambda conn, _account_id: self._resolve_entity_from_conn(query, conn),
        )
        assert isinstance(result, dict)
        return result

    def _resolve_entity_from_conn(self, query: str, conn: sqlite3.Connection) -> dict:

        # t.me URL: extract @username (and optionally message_id) then fall through
        tme = _parse_tme_link(query)
        if tme is not None:
            query = f"@{tme[0]}"

        if query.startswith("@"):
            return self._resolve_entity_username(query, conn)

        display_name_map = dict(
            cast(
                list[tuple[int, str]],
                conn.execute(_ALL_ENTITY_NAMES_SQL).fetchall(),
            )
        )
        normalized = dict(
            cast(
                list[tuple[int, str]],
                conn.execute(_ALL_ENTITY_NAMES_NORMALIZED_SQL).fetchall(),
            )
        )

        result = resolve_entity_sync(
            query,
            display_name_map,
            ResolverEnrichmentPolicy(
                entity_cache=_ResolverEntityCache(conn),
                ttl_seconds=self._policy.resolver_enrichment_ttl_seconds,
            ),
            normalized_name_map=normalized,
        )

        if isinstance(result, Resolved):
            return {
                "ok": True,
                "data": {
                    "result": "resolved",
                    "entity_id": result.entity_id,
                    "display_name": result.display_name,
                },
            }
        if isinstance(result, Candidates):
            return {
                "ok": True,
                "data": {"result": "candidates", "matches": result.matches},
            }
        return {"ok": True, "data": {"result": "not_found", "query": query, **self._entity_miss_coverage(conn)}}

    def _resolve_entity_username(self, query: str, conn: sqlite3.Connection) -> dict:
        username_query = query[1:]
        ids = local_username_candidates(conn, username_query)
        rows = (
            cast(
                list[tuple[int, str | None, str | None, str | None]],
                conn.execute(
                    f"SELECT id, name, username, type FROM entities WHERE id IN ({','.join('?' for _ in ids)}) ORDER BY id",
                    ids,
                ).fetchall(),
            )
            if ids
            else []
        )
        if len(ids) == 1:
            assert len(rows) == 1
            return {
                "ok": True,
                "data": {
                    "result": "resolved",
                    "entity_id": ids[0],
                    "display_name": rows[0][1] or f"@{username_query}",
                },
            }
        if ids:
            matches = []
            for entity_id, name, username, entity_type in rows:
                matches.append(
                    {
                        "entity_id": entity_id,
                        "display_name": name or f"@{username_query}",
                        "username": username,
                        "entity_type": entity_type,
                        "score": 100,
                        "disambiguation_hint": None,
                    }
                )
            return {"ok": True, "data": {"result": "candidates", "matches": matches}}
        return {"ok": True, "data": {"result": "not_found", "query": query, **self._entity_miss_coverage(conn)}}

    def _entity_miss_coverage(self, conn: sqlite3.Connection) -> dict[str, object]:
        coverage = read_dialog_directory_coverage(conn)
        return {"directory_coverage": coverage.to_wire(), "directory_diagnostic": classify_directory_coverage(coverage)}
