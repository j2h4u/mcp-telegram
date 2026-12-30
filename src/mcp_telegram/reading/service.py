"""Application service for durable local reading operations."""

import asyncio
import dataclasses
import hashlib
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict, cast

from rapidfuzz import fuzz as _fuzz

from ..budget import allocate_message_budget_round_robin, unread_chat_tier
from ..daemon_message import (
    cached_reaction_freshness,
    project_cached_message_facts,
    project_cached_message_facts_by_dialog,
)
from ..dialog_directory_coverage import DialogDirectoryCoverage, read_dialog_directory_coverage
from ..dialog_identity import read_dialog_identities
from ..dialog_identity_contracts import DialogIdentity
from ..dialog_selector import DialogSelector, DialogSelectorError, optional_dialog_selector, required_dialog_selector
from ..folders.read_repository import folder_snapshot, folders_by_dialog
from ..fts import stem_query
from ..models import DialogType, DraftReadRecord, ReadMessage, ReadState
from ..own_only import own_only_basis_by_dialog
from ..pagination import (
    DialogDirectoryNavigationToken,
    HistoryDirection,
    NavigationToken,
    ScheduledQueueNavigationToken,
    decode_dialog_directory_navigation,
    decode_navigation_token,
    decode_scheduled_queue_navigation,
    encode_dialog_directory_navigation,
    encode_history_navigation,
    encode_scheduled_queue_navigation,
    encode_search_navigation,
)
from ..reactions.contracts import ReactionFreshness
from ..request_timing import current_timing, timing_phase
from ..resolver import latinize
from ..rich_content import rich_message_text
from ..sync_db import open_sync_db_reader
from ..sync_read_model import (
    LocalHistoryCoverage,
    SyncReadModelContractError,
    build_sync_read_model,
    local_history_coverage,
)
from ..sync_transactions import read_snapshot
from ..temporal import parse_utc_boundary, read_time_bounds
from .draft_projection import (
    DialogDraftSummary,
    draft_message_key,
    read_drafts,
    retained_draft_summaries,
)
from .query_records import read_message_from_row, row_value
from .scheduled_projection import (
    build_scheduled_global_list_query,
    build_scheduled_list_query,
    build_scheduled_search_query,
    scheduled_message_time,
    scheduled_messages_available,
    scheduled_row_to_wire,
    scheduled_summary_by_dialog,
)
from .sender_identity import SenderResolution, resolve_sender, resolve_sender_from_reader
from .sqlite_projection import (
    _COLLECT_UNREAD_DIALOG_CANDIDATES_SQL,
    _COLLECT_UNREAD_DIALOGS_WITH_COUNTS_SQL,
    _COUNT_READ_POSITION_PENDING_SQL,
    _DIALOG_DIRECTORY_FIRST_PAGE_SQL,
    _DIALOG_DIRECTORY_PAGE_SQL,
    _DIALOG_DIRECTORY_UPPER_SQL,
    _FETCH_UNREAD_MESSAGES_SQL,
    _FOLDER_DIALOG_ROWS_SQL,
    _GET_READ_POSITION_SQL,
    _LIST_DIALOG_MESSAGE_AGGREGATES_SQL,
    _LIST_DIALOGS_SQL,
    _LIST_MESSAGES_BASE_SQL,
    _READ_POSITION_PENDING_IDENTITIES_SQL,
    _SELECT_FTS_ALL_CHRONOLOGICAL_SQL,
    _SELECT_FTS_ALL_SQL,
    _SELECT_FTS_CHRONOLOGICAL_SQL,
    _SELECT_FTS_SQL,
    _SELECT_SYNC_STATUS_SQL,
    _UNREAD_SUMMARY_SQL,
    _build_access_metadata,
    _build_list_messages_query,
    _compute_snapshot_age_h,
    _read_state_for_dialog,
    count_dialog_rows,
    directory_time_page_sql,
    message_sent_at,
    read_context_anchor,
    read_daemon_state_int,
    read_daemon_state_value,
    read_states_for_dialogs,
    read_topic_attribution_receipt,
)

# These thresholds are part of reading's local fuzzy dialog projection.  They
# intentionally do not depend on the account-trace orchestration module.
_TRACE_ACRONYM_MIN_LEN = 2
_TRACE_ACRONYM_MAX_LEN = 4
_TRACE_FUZZY_MIN_LEN = 4
_TRACE_FUZZY_SCORE_MIN = 75


class _LocalSearchIndexUnavailableError(Exception):
    """A local sent-message FTS query could not be executed."""


@dataclass(frozen=True)
class _ReadProjectionContext:
    coverage: DialogDirectoryCoverage | None
    dialog_id: int | None = None


@dataclass(frozen=True)
class InboxRequest:
    limit: int
    page: int
    group_size_threshold: int
    include_dialog_types: tuple[DialogType, ...] | None
    since_utc: int | None
    dialogs_per_page: int
    messages_per_dialog: int


@dataclass(frozen=True)
class UnreadSummaryRequest:
    limit: int


@dataclass(frozen=True)
class _UnreadEntry:
    chat_id: int
    display_name: str
    username: str | None
    display_name_source: str
    name_unavailable_reason: str | None
    dialog_type: str
    unread_count: int
    unread_mentions_count: int
    category: DialogType
    date: int | None
    read_inbox_max_id: int | None
    tier: int


@dataclass(frozen=True)
class _UnreadPage:
    entries: tuple[_UnreadEntry, ...]
    counts: tuple[tuple[int, int], ...]
    page_size: int
    total_dialog_count: int
    remaining_dialog_count: int
    next_page: int | None


class _UnreadGroup(TypedDict):
    dialog_id: int
    display_name: str
    username: str | None
    display_name_source: str
    name_unavailable_reason: str | None
    tier: int
    category: DialogType
    unread_count: int
    unread_mentions_count: int
    dialog_type: str
    read_state: ReadState | None
    messages: list[dict[str, object]]
    reaction_freshness: NotRequired[dict[str, object]]


class _InboxData(TypedDict):
    groups: list[_UnreadGroup]
    page: int
    page_size: int
    total_dialog_count: int
    remaining_dialog_count: int
    next_page: int | None
    total_message_count: int
    page_message_count: int
    read_position_pending_count: int
    read_position_pending_entities: list[dict[str, object]]


class _InboxSuccess(TypedDict):
    ok: Literal[True]
    data: _InboxData


class _InboxError(TypedDict):
    ok: Literal[False]
    error: str
    message: str


class _SearchNavigationError(TypedDict):
    ok: Literal[False]
    error: Literal["invalid_navigation"]
    message: str


class _SearchData(TypedDict):
    messages: list[dict[str, object]]
    total: int
    next_navigation: str | None
    offset: int
    dialog_name: NotRequired[str | None]
    dialog_name_source: NotRequired[str | None]
    read_state_per_dialog: NotRequired[dict[int, ReadState]]
    reaction_freshness: NotRequired[dict[str, object]]
    scheduled_coverage: NotRequired[dict[str, object] | None]
    source: NotRequired[str]
    scope: NotRequired[str]
    coverage: NotRequired[str]
    history_sync_state: NotRequired[str]
    sync_coverage_pct: NotRequired[int | None]
    observation_horizon_at: NotRequired[int | None]
    history_depth_complete: NotRequired[bool]
    last_delta_checked_at: NotRequired[int | None]
    access_lost_at: NotRequired[int | None]
    archived_message_count: NotRequired[int]
    dialog_access: NotRequired[str]
    last_synced_at: NotRequired[int | None]
    last_event_at: NotRequired[int | None]


class _SearchSuccess(TypedDict):
    ok: Literal[True]
    data: _SearchData


class _DraftPageData(TypedDict):
    messages: list[dict[str, object]]
    source: str
    next_navigation: str | None
    message_state: str
    scope: str
    draft_coverage: dict[str, object]
    draft_fingerprint: str | None
    truncation: dict[str, object]


class _DraftPageSuccess(TypedDict):
    ok: Literal[True]
    data: _DraftPageData


class _DraftPageError(TypedDict):
    ok: Literal[False]
    error: str
    message: str


class _ScheduledPageData(TypedDict):
    messages: list[dict[str, object]]
    source: str
    next_navigation: str | None
    message_state: str
    scope: str
    account_coverage: dict[str, object]
    scheduled_coverage: dict[str, object]
    dialog_name: str
    dialog_name_source: str


class _ScheduledPageSuccess(TypedDict):
    ok: Literal[True]
    data: _ScheduledPageData


class _SentPageData(TypedDict):
    messages: list[dict[str, object]]
    source: str
    next_navigation: str | None
    reaction_freshness: dict[str, object]


class _SentPageSuccess(TypedDict):
    ok: Literal[True]
    data: _SentPageData


type _InboxResult = _InboxSuccess | _InboxError


class LoggerLike(Protocol):
    def debug(self, msg: str, *args: object, **kwargs: object) -> None: ...

    def info(self, msg: str, *args: object, **kwargs: object) -> None: ...

    def warning(self, msg: str, *args: object, **kwargs: object) -> None: ...

    def error(self, msg: str, *args: object, **kwargs: object) -> None: ...

    def exception(self, msg: str, *args: object, **kwargs: object) -> None: ...


def _set_timing_route(route: str, *, fallback: bool = False) -> None:
    timing = current_timing()
    if timing is None:
        return
    if fallback:
        timing.mark_fallback(route)
    else:
        timing.set_route(route)


def _log_rendered_message_stats(logger: LoggerLike, dialog_id: int, messages: Sequence[ReadMessage]) -> None:
    """Record sender-resolution counters for a rendered message page."""
    null_sender_rows = sum(1 for message in messages if message.sender_id is None)
    unresolved_entity_rows = sum(
        1 for message in messages if message.sender_id is not None and message.sender_first_name is None
    )
    logger.info(
        "list_messages rendered",
        extra={
            "dialog_id": dialog_id,
            "rows": len(messages),
            "null_sender_rows": null_sender_rows,
            "unresolved_entity_rows": unresolved_entity_rows,
        },
    )


def _clamp(value: int, low: int, high: int) -> int:
    """Clamp *value* to the inclusive range [low, high]."""
    return max(low, min(value, high))


class _InvalidReadArgumentError(ValueError):
    pass


def _read_request_error_response(exc: ValueError) -> dict[str, object]:
    if isinstance(exc, DialogSelectorError):
        error = exc.code
    elif isinstance(exc, _InvalidReadArgumentError):
        error = "invalid_arguments"
    else:
        error = "invalid_time_range"
    return {"ok": False, "error": error, "message": str(exc)}


def _read_int_argument(req: Mapping[str, object], field: str, default: int) -> int:
    value = _read_optional_int_argument(req, field)
    return default if value is None else value


def _read_optional_int_argument(req: Mapping[str, object], field: str) -> int | None:
    value = req.get(field)
    if value is not None and not isinstance(value, int):
        raise _InvalidReadArgumentError(f"{field} must be an integer")
    return value


def _read_string_argument(req: Mapping[str, object], field: str, default: str | None = None) -> str | None:
    value = req.get(field, default)
    if value is not None and not isinstance(value, str):
        raise _InvalidReadArgumentError(f"{field} must be a string")
    return value


def _validate_read_arguments(
    req: Mapping[str, object],
    *,
    strings: tuple[str, ...] = (),
    non_null_strings: tuple[str, ...] = (),
) -> None:
    for field in strings:
        _read_string_argument(req, field)
    for field in non_null_strings:
        if field in req and not isinstance(req[field], str):
            raise _InvalidReadArgumentError(f"{field} must be a string")


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(cast(int | str, value))
    except TypeError, ValueError:
        return default


def _parse_request_boundary(req: Mapping[str, object], field: str) -> int | None:
    raw = req.get(field)
    if raw is not None and not isinstance(raw, str):
        raise ValueError(f"{field} must be an RFC3339 UTC timestamp")
    return parse_utc_boundary(cast(str | None, raw), field=field)


def _bound_response_rows[T](
    items: Sequence[T], budget: int, project: Callable[[T], dict[str, object]]
) -> tuple[list[T], bool]:
    selected: list[T] = []
    payload_bytes = 0
    for item in items:
        row = project(item)
        row_bytes = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
        rich = row.get("rich_message")
        if row.get("message_state") == "draft" and isinstance(rich, dict):
            row_bytes += len(json.dumps(rich_message_text(cast(dict[str, object], rich)), ensure_ascii=False).encode())
        if selected and payload_bytes + row_bytes > budget:
            return selected, True
        selected.append(item)
        payload_bytes += row_bytes
    return selected, False


@dataclass(frozen=True)
class ReadingDeps:
    """External collaborators required by the reading application service."""

    conn: sqlite3.Connection
    sync_db_path: Path | None
    self_id: int | None
    resolve_dialog_id: Callable[[DialogSelector], Awaitable[int | dict]]
    logger: LoggerLike
    rid: Callable[[], str]
    deleted_message_visibility_seconds: int
    draft_response_budget_bytes: int


@dataclass(frozen=True)
class _ListMessagesRequest:
    limit: int
    navigation: str | None
    direction: str | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    unread_after_id: int | None
    unread: bool
    context_message_id: int | None
    context_size: int
    message_state: str | None
    read_scope: str | None = "dialog"
    since_utc: int | None = None
    until_utc: int | None = None

    all_dialogs_has_selector: bool = False

    def context_filter_error(self) -> dict[str, object] | None:
        """Reject filters that cannot describe an anchored context window."""
        if self.context_message_id is None:
            return None
        if self.unread or any(
            value is not None for value in (self.sender_id, self.sender_name, self.topic_id, self.unread_after_id)
        ):
            return {
                "ok": False,
                "error": "invalid_context_filters",
                "message": "Context anchors cannot be combined with sender, topic, or unread filters.",
                "required_action": "Remove the filters or the context anchor.",
            }
        return None


@dataclass(frozen=True, slots=True)
class _UnreadPosition:
    """A known inbox read cursor for an unread filter."""

    value: int


@dataclass(frozen=True, slots=True)
class _ReadPositionPending:
    """The daemon has not yet reconciled an inbox read cursor."""

    def response(self) -> dict[str, str | bool]:
        return {
            "ok": False,
            "error": "read_position_pending",
            "message": "The inbox read position is not available for this dialog, so unread results are unknown.",
            "required_action": "Retry shortly while the sync daemon reconciles read positions.",
        }


_UnreadPositionResult = _UnreadPosition | _ReadPositionPending


@dataclass(frozen=True)
class _ListMessagesDbRequest:
    dialog_id: int
    limit: int
    self_id: int | None
    direction: str
    direction_enum: HistoryDirection
    anchor_msg_id: int | None
    anchor_sent_at: int | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    unread_after_id: int | None
    unread: bool = False
    since_utc: int | None = None
    until_utc: int | None = None


@dataclass(frozen=True)
class _AllLocalStateRequest:
    dialog_id: int
    request: _ListMessagesRequest
    direction: str
    status: str | None
    db_request: _ListMessagesDbRequest
    navigation: NavigationToken | None


@dataclass(frozen=True)
class _AllLocalState:
    request: _AllLocalStateRequest
    sent_rows: list[dict[str, object]]
    scheduled_rows: list[dict[str, object]]
    draft_rows: list[dict[str, object]]
    draft_result: _DraftPageSuccess | None
    metadata: tuple[str, ReadState | None, dict[str, object]]
    scheduled_coverage: dict[str, object] | None = None


@dataclass
class _AllNavigationPosition:
    """Independent positions for the three streams in an ``all`` cursor."""

    sent_message_id: int | None = None
    sent_at: int | None = None
    scheduled_message_id: int | None = None
    scheduled_sent_at: int | None = None
    draft_key: str | None = None

    @classmethod
    def from_navigation(cls, navigation: NavigationToken | None) -> _AllNavigationPosition:
        if navigation is None:
            return cls()
        return cls(
            sent_message_id=navigation.value,
            sent_at=navigation.sent_at,
            scheduled_message_id=navigation.scheduled_message_id,
            scheduled_sent_at=navigation.scheduled_sent_at,
            draft_key=navigation.draft_key,
        )

    def advance(self, row: dict[str, object]) -> None:
        state = row.get("message_state")
        if state == "sent":
            self.sent_message_id = _message_id_from_item(row)
            self.sent_at = _object_to_int(row.get("sent_at"))
        elif state in {"scheduled", "unknown_missing"}:
            self.scheduled_message_id = _message_id_from_item(row)
            self.scheduled_sent_at = _object_to_int_or_none(row.get("sent_at"))
        elif state == "draft":
            self.draft_key = str(row["message_key"])


@dataclass(frozen=True, slots=True)
class _HistoryNavigationContext:
    """Immutable request context bound into a history continuation token."""

    dialog_id: int
    direction: str
    message_state: str | None
    topic_id: int | None
    unread: bool = False
    since_utc: int | None = None
    until_utc: int | None = None


def _coerce_history_navigation_context(
    context_or_dialog_id: _HistoryNavigationContext | int,
    legacy: tuple[object, ...],
    context_kwargs: dict[str, object],
) -> _HistoryNavigationContext:
    if isinstance(context_or_dialog_id, _HistoryNavigationContext):
        if legacy or context_kwargs:
            raise TypeError("history navigation context cannot be combined with legacy fields")
        return context_or_dialog_id

    field_names = ("direction", "message_state", "topic_id")
    if len(legacy) > len(field_names):
        raise TypeError("too many legacy history navigation fields")
    fields = list(legacy)
    for field_name in field_names[len(fields) :]:
        if field_name not in context_kwargs:
            raise TypeError(f"missing history navigation field: {field_name}")
        fields.append(context_kwargs.pop(field_name))
    unknown = set(context_kwargs) - {"unread", "since_utc", "until_utc"}
    if unknown:
        raise TypeError(f"unexpected history navigation fields: {', '.join(sorted(unknown))}")
    return _HistoryNavigationContext(
        dialog_id=context_or_dialog_id,
        direction=cast(str, fields[0]),
        message_state=cast(str, fields[1]),
        topic_id=cast(int | None, fields[2]),
        unread=cast(bool, context_kwargs.get("unread", False)),
        since_utc=cast(int | None, context_kwargs.get("since_utc")),
        until_utc=cast(int | None, context_kwargs.get("until_utc")),
    )


@dataclass(frozen=True)
class _SearchMessagesRequest:
    dialog_id: int
    dialog: str | None
    query: str
    limit: int
    offset: int
    navigation: str | None
    message_state: str
    since_utc: int | None = None
    until_utc: int | None = None


_DIRECTORY_PAGE_LIMIT = 500
_TIME_DIRECTORY_ORDERS = (
    "last_message_at_asc",
    "last_message_at_desc",
    "first_message_at_asc",
    "first_message_at_desc",
)
_DIRECTORY_PAGE_KEYS = (
    "navigation",
    "dialog_type",
    "last_message_since_utc",
    "last_message_until_utc",
    "first_message_since_utc",
    "first_message_until_utc",
    "last_message_direction",
    "order",
)


@dataclass(frozen=True)
class _ListDialogsRequest:
    exclude_archived: bool
    ignore_pinned: bool
    filter_raw: str | None
    message_state: str
    scope: str


@dataclass(frozen=True)
class DirectoryReadContext:
    account_id: int | None
    folder_snapshot_stale_after_seconds: int


@dataclass(frozen=True)
class DirectoryInputError:
    code: str
    message: str
    required_action: str | None = None

    def response(self) -> dict[str, object]:
        result: dict[str, object] = {"ok": False, "error": self.code, "message": self.message}
        if self.required_action is not None:
            result["required_action"] = self.required_action
        return result


@dataclass(frozen=True)
class DirectoryRejectedRequest:
    context: DirectoryReadContext
    paged: bool
    error: DirectoryInputError


@dataclass(frozen=True)
class DirectoryRequest:
    selection: _ListDialogsRequest
    context: DirectoryReadContext
    folder_id: int | float | str | None
    limit: int | None
    navigation: str | None
    dialog_type: str | None
    exclude_self: bool
    last_message_since_utc: int | None
    last_message_until_utc: int | None
    first_message_since_utc: int | None
    first_message_until_utc: int | None
    last_message_direction: str | None
    order: str | None
    paged: bool
    unread_only: bool = False


@dataclass(frozen=True)
class _ListDialogsFilter:
    raw: str | None
    normalized: str | None
    raw_lower: str | None


@dataclass(frozen=True, slots=True)
class _DialogMessageAggregate:
    local_message_count: int = 0
    unread_in: int = 0
    unread_out: int = 0


type _SelectedDialog = tuple[Mapping[str, object], tuple[int, int | None, int], tuple[str, ...] | None]


class _DialogPageData(TypedDict):
    dialogs: list[dict[str, object]]
    snapshot_age_h: int | None
    bootstrap_pending: bool
    scope: str
    directory_coverage: dict[str, object]
    scheduled_coverage: dict[str, object]
    folder_snapshot: NotRequired[dict[str, object]]
    folder_membership_unknown_count: NotRequired[int]
    draft_coverage: NotRequired[dict[str, object]]
    navigation: NotRequired[dict[str, object]]


class _DialogPageSuccess(TypedDict):
    ok: Literal[True]
    data: _DialogPageData


@dataclass(frozen=True)
class _NextNavContext:
    messages: Sequence[object]
    limit: int
    dialog_id: int
    direction: str
    direction_enum: HistoryDirection
    logger: LoggerLike
    request_id: Callable[[], str]
    topic_id: int | None = None
    message_state: str = "sent"
    unread: bool = False
    since_utc: int | None = None
    until_utc: int | None = None


def _row_mapping(row: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], row)


def _row_sequence(row: object) -> Sequence[object]:
    return cast(Sequence[object], row)


def _fetchone_row(cursor: sqlite3.Cursor) -> object | None:
    return cast(object | None, cursor.fetchone())


def _fetchall_rows(cursor: sqlite3.Cursor) -> list[object]:
    rows = cast(Sequence[object], cursor.fetchall())
    return [cast(object, row) for row in rows]


def _object_to_int(value: object | None, default: int = 0) -> int:
    if isinstance(value, int):
        return value
    if value is None:
        return default
    return int(cast(int | str, value))


def _object_to_int_or_none(value: object | None) -> int | None:
    if isinstance(value, int):
        return value
    if value is None:
        return None

    return int(cast(int | str, value))


def _object_to_str_or_none(value: object | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _message_id_from_item(item: object) -> int:
    if isinstance(item, ReadMessage):
        return item.message_id
    if isinstance(item, Mapping):
        row = _row_mapping(item)
        return _object_to_int(row["message_id"])
    row_message_id = row_value(item, "message_id")
    if row_message_id is not None:
        return _object_to_int(row_message_id)
    return _object_to_int(getattr(item, "message_id", None))


def _message_sent_at(item: object) -> int | None:
    if isinstance(item, ReadMessage):
        return item.sent_at
    return _object_to_int_or_none(row_value(item, "sent_at"))


def _status_from_row(row: object | None) -> str | None:
    if row is None:
        return None
    values = _row_sequence(row)
    if not values:
        return None
    value = values[0]
    return None if value is None else str(value)


def _topic_selection_state(
    *, topic_id: object, messages: Sequence[object], status: str | None, receipt: Mapping[str, object]
) -> str | None:
    """Classify a topic-filtered page without treating NULL as Telegram absence."""
    if topic_id is None:
        return None
    if messages:
        return "present"
    # Legal General-topic members can retain NULL attribution even after a
    # complete current extraction pass. A local empty filter
    # therefore cannot prove remote topic absence without a separate
    # topic-member receipt, which this release deliberately does not invent.
    del status, receipt
    return "unknown"


def _dialog_filter_matches_acronym(filter_raw: str, name: str) -> bool:
    if not _TRACE_ACRONYM_MIN_LEN <= len(filter_raw) <= _TRACE_ACRONYM_MAX_LEN:
        return False
    initials = "".join(word[0] for word in name.split() if word).lower()
    return filter_raw in initials


def _dialog_filter_matches_fuzzy(filter_normalized: str, name_normalized: str) -> bool:
    if len(filter_normalized) < _TRACE_FUZZY_MIN_LEN or len(name_normalized) < _TRACE_FUZZY_MIN_LEN:
        return False
    return _fuzz.partial_ratio(filter_normalized, name_normalized) >= _TRACE_FUZZY_SCORE_MIN


def _scheduled_acquisition_projection(
    block: object, access_lost: object, repair_due: object, discovery_due: object
) -> dict[str, object]:
    return {
        "acquisition_block": "access_lost" if access_lost else block,
        "acquisition_pending": not access_lost
        and block is None
        and (repair_due is not None or discovery_due is not None),
    }


class ReadingService:
    """Domain service for list/search/list_dialogs and helper operations."""

    def __init__(self, deps: ReadingDeps) -> None:
        self._deps = deps

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._deps.conn

    @property
    def _logger(self) -> LoggerLike:
        return self._deps.logger

    async def _read_off_loop[T](self, read: Callable[[ReadingService], T]) -> T:
        """Run a local read in a worker thread on its own snapshot, so a slow disk cannot stall the event loop.

        In-memory databases have no file to reopen and read on the shared connection.
        """
        db_path = self._deps.sync_db_path
        if db_path is None:
            return read(self)

        def run() -> T:
            with closing(open_sync_db_reader(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                with read_snapshot(conn):
                    return read(ReadingService(dataclasses.replace(self._deps, conn=conn)))

        return await asyncio.to_thread(run)

    @staticmethod
    def _parse_list_messages_request(req: Mapping[str, object]) -> _ListMessagesRequest:
        sender_id = _read_optional_int_argument(req, "sender_id")
        topic_id = _read_optional_int_argument(req, "topic_id")
        unread_after_id = _read_optional_int_argument(req, "unread_after_id")
        context_message_id = _read_optional_int_argument(req, "context_message_id")
        sender_name = _read_string_argument(req, "sender_name")
        navigation = _read_string_argument(req, "navigation")
        direction = _read_string_argument(req, "direction", "newest")
        message_state = _read_string_argument(req, "message_state", "all")
        read_scope = _read_string_argument(req, "read_scope", "dialog")
        since_utc, until_utc = read_time_bounds(
            _read_string_argument(req, "since_utc"), _read_string_argument(req, "until_utc")
        )
        return _ListMessagesRequest(
            limit=_clamp(_read_int_argument(req, "limit", 50), 1, 500),
            navigation=navigation,
            direction=direction,
            sender_id=sender_id,
            sender_name=sender_name,
            topic_id=topic_id,
            unread_after_id=unread_after_id,
            unread=bool(req.get("unread")),
            context_message_id=context_message_id,
            context_size=_clamp(_read_int_argument(req, "context_size", 10), 2, 50),
            message_state=message_state,
            read_scope=read_scope,
            since_utc=since_utc,
            until_utc=until_utc,
            all_dialogs_has_selector=any(
                req.get(field) is not None
                for field in (
                    "dialog_id",
                    "dialog",
                    "topic_id",
                    "topic",
                    "exact_topic_id",
                    "anchor_message_id",
                    "context_message_id",
                )
            ),
        )

    @staticmethod
    def _parse_list_dialogs_request(req: dict) -> _ListDialogsRequest:
        return _ListDialogsRequest(
            exclude_archived=bool(req.get("exclude_archived", False)),
            ignore_pinned=bool(req.get("ignore_pinned", False)),
            filter_raw=req.get("filter"),
            message_state=req.get("message_state", "all"),
            scope=req.get("scope", "all"),
        )

    @staticmethod
    def directory_request(
        req: dict[str, object], *, account_id: int | None, folder_snapshot_stale_after_seconds: int
    ) -> DirectoryRequest | DirectoryRejectedRequest:
        context = DirectoryReadContext(account_id, folder_snapshot_stale_after_seconds)
        paged = ReadingService._is_dialogs_page(req)
        page_error = ReadingService._directory_request_error(req) if paged else None
        if page_error:
            return DirectoryRejectedRequest(
                context,
                True,
                DirectoryInputError(
                    cast(str, page_error["error"]),
                    cast(str, page_error["message"]),
                    cast(str | None, page_error.get("required_action")),
                ),
            )
        try:
            _validate_read_arguments(req, strings=("filter", "message_state", "scope"))
        except _InvalidReadArgumentError as exc:
            return DirectoryRejectedRequest(context, paged, DirectoryInputError("invalid_arguments", str(exc)))
        folder = req.get("folder_id")
        if not isinstance(folder, (int, float, str)) and folder is not None:
            return DirectoryRejectedRequest(
                context, paged, DirectoryInputError("invalid_input", "folder_id must be a scalar.")
            )
        raw_limit = req.get("limit")
        limit = None if raw_limit is None else _coerce_int(raw_limit, 100)
        return DirectoryRequest(
            selection=ReadingService._parse_list_dialogs_request(req),
            context=context,
            folder_id=folder,
            limit=limit,
            navigation=cast(str | None, req.get("navigation")),
            dialog_type=cast(str | None, req.get("dialog_type")),
            exclude_self=cast(bool, req.get("exclude_self", False)),
            last_message_since_utc=cast(int | None, req.get("last_message_since_utc")),
            last_message_until_utc=cast(int | None, req.get("last_message_until_utc")),
            first_message_since_utc=cast(int | None, req.get("first_message_since_utc")),
            first_message_until_utc=cast(int | None, req.get("first_message_until_utc")),
            last_message_direction=cast(str | None, req.get("last_message_direction")),
            order=cast(str | None, req.get("order")),
            paged=paged,
            unread_only=cast(bool, req.get("unread_only", False)),
        )

    @staticmethod
    def _prepare_list_dialogs_filter(filter_raw: str | None) -> _ListDialogsFilter:
        raw_lower: str | None = None
        normalized: str | None = None
        if filter_raw is not None:
            stripped = filter_raw.strip()
            if stripped:
                normalized = latinize(stripped)
                raw_lower = stripped.lower()
        return _ListDialogsFilter(
            raw=filter_raw,
            normalized=normalized,
            raw_lower=raw_lower,
        )

    @staticmethod
    def _maybe_encode_next_nav(
        context: _NextNavContext,
    ) -> str | None:
        """Encode a next-page navigation token if the result set is full."""
        if context.messages and len(context.messages) == context.limit:
            last = context.messages[-1]
            last_msg_id = _message_id_from_item(last)
            context.logger.debug(
                "list_messages_pagination anchor_msg_id=%d dialog_id=%d direction=%s%s",
                last_msg_id,
                context.dialog_id,
                context.direction,
                context.request_id(),
            )
            return encode_history_navigation(
                last_msg_id,
                context.dialog_id,
                topic_id=context.topic_id,
                direction=context.direction_enum,
                sent_at=ReadingService._navigation_sent_at(last),
                message_state=context.message_state,
                unread=context.unread,
                since_utc=context.since_utc,
                until_utc=context.until_utc,
            )
        return None

    @staticmethod
    def encode_next_navigation(  # noqa: PLR0913
        *,
        messages: Sequence[object],
        limit: int,
        dialog_id: int,
        direction: str,
        direction_enum: HistoryDirection,
        logger: LoggerLike,
        request_id: Callable[[], str],
    ) -> str | None:
        """Encode a history continuation for daemon IPC wiring."""
        return ReadingService._maybe_encode_next_nav(
            _NextNavContext(
                messages=messages,
                limit=limit,
                dialog_id=dialog_id,
                direction=direction,
                direction_enum=direction_enum,
                logger=logger,
                request_id=request_id,
            )
        )

    @staticmethod
    def _navigation_sent_at(message: object) -> int | None:
        return _message_sent_at(message)

    @staticmethod
    def _decode_history_navigation(
        navigation: str | None,
        context_or_dialog_id: _HistoryNavigationContext | int,
        *legacy: object,
        **context_kwargs: object,
    ) -> tuple[int | None, str] | dict:
        """Decode a history navigation token into (anchor_msg_id, direction)."""
        context = _coerce_history_navigation_context(context_or_dialog_id, legacy, context_kwargs)
        direction = context.direction
        anchor_msg_id: int | None = None
        if navigation and navigation not in ("newest", "oldest"):
            try:
                nav = decode_navigation_token(navigation)
            except ValueError as exc:
                return {"ok": False, "error": "invalid_navigation", "message": str(exc)}
            error_message = ReadingService._history_navigation_error(
                nav,
                context,
            )
            if error_message is not None:
                return {"ok": False, "error": "invalid_navigation", "message": error_message}
            anchor_msg_id = nav.value
            if nav.direction is not None:
                direction = str(nav.direction)
        elif navigation == "oldest":
            direction = "oldest"
        return anchor_msg_id, direction

    @staticmethod
    def _history_navigation_error(  # noqa: PLR0911
        navigation: NavigationToken,
        context: _HistoryNavigationContext,
    ) -> str | None:
        if navigation.kind != "history":
            return f"Navigation token is for {navigation.kind}, not history"
        if navigation.dialog_id != context.dialog_id:
            return f"Navigation token belongs to dialog {navigation.dialog_id}, not {context.dialog_id}"
        if navigation.message_state != context.message_state:
            return (
                f"Navigation token belongs to message_state {navigation.message_state!r}, not {context.message_state!r}"
            )
        if navigation.unread != context.unread:
            return f"Navigation token belongs to unread={navigation.unread!r}, not {context.unread!r}"
        if navigation.topic_id != context.topic_id:
            return f"Navigation token belongs to topic {navigation.topic_id!r}, not {context.topic_id!r}"
        if navigation.since_utc != context.since_utc or navigation.until_utc != context.until_utc:
            return "Navigation token belongs to a different time range"
        return None

    @staticmethod
    def decode_history_navigation(
        navigation: str | None,
        dialog_id: int,
        direction: str,
        message_state: str,
        topic_id: int | None,
    ) -> tuple[int | None, str] | dict:
        """Decode a history continuation for daemon IPC wiring."""
        return ReadingService._decode_history_navigation(
            navigation,
            _HistoryNavigationContext(
                dialog_id=dialog_id,
                direction=direction,
                message_state=message_state,
                topic_id=topic_id,
            ),
        )

    def _build_read_messages_from_rows(
        self,
        dialog_id: int,
        rows: Sequence[object],
        *,
        log_rendered: bool,
    ) -> tuple[list[ReadMessage], ReactionFreshness]:
        with timing_phase("local_projection"):
            messages = project_cached_message_facts(
                self._conn,
                dialog_id,
                [read_message_from_row(r) for r in rows],
            )
            freshness = cached_reaction_freshness(len(messages))
        if log_rendered:
            with timing_phase("response_shape"):
                _log_rendered_message_stats(self._logger, dialog_id, messages)
        return messages, freshness

    def _enrich_cached_facts(self, messages: Sequence[ReadMessage]) -> list[ReadMessage]:
        """Project cached facts onto a cross-dialog result without Telegram RPCs.

        All reads project persisted facts. Grouping cross-dialog results keeps
        side-table lookups correctly keyed while preserving the result order.
        Missing fact tables/rows are intentionally represented by the helpers'
        nullable/unavailable defaults.
        """
        with timing_phase("local_projection"):
            return project_cached_message_facts_by_dialog(self._conn, messages)

    def _read_state_per_dialog(self, messages: list[ReadMessage]) -> dict[int, ReadState]:
        with timing_phase("local_projection"):
            dialog_ids = {m.dialog_id for m in messages if m.dialog_id}
            identities = read_dialog_identities(self._conn, dialog_ids)
            return read_states_for_dialogs(
                self._conn,
                [dialog_id for dialog_id in dialog_ids if identities[dialog_id].dialog_type is DialogType.USER],
            )

    def _list_messages_context_result(
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
    ) -> dict:
        _set_timing_route("local_context")
        return self._list_messages_context_window(
            dialog_id=dialog_id,
            anchor_message_id=request.context_message_id or 0,
            context_size=request.context_size,
            since_utc=request.since_utc,
            until_utc=request.until_utc,
        )

    def _decode_request_history_navigation(
        self, dialog_id: int, request: _ListMessagesRequest, direction: str
    ) -> tuple[int | None, str] | dict:
        return self._decode_history_navigation(
            request.navigation,
            _HistoryNavigationContext(
                dialog_id=dialog_id,
                direction=direction,
                message_state=request.message_state,
                topic_id=request.topic_id,
                unread=request.unread,
                since_utc=request.since_utc,
                until_utc=request.until_utc,
            ),
        )

    def _list_messages_history_result(
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
        direction: str,
    ) -> dict:
        nav_result = self._decode_request_history_navigation(dialog_id, request, direction)
        if isinstance(nav_result, dict):
            return nav_result
        anchor_msg_id, direction = nav_result

        if request.unread:
            unread_position = self._resolve_unread_position(dialog_id, request.unread_after_id)
            if isinstance(unread_position, _ReadPositionPending):
                return unread_position.response()
            request = dataclasses.replace(request, unread_after_id=unread_position.value)

        with timing_phase("local_projection"):
            row = _fetchone_row(self._conn.execute(_SELECT_SYNC_STATUS_SQL, (dialog_id,)))
            status = _status_from_row(row)
            identity = read_dialog_identities(self._conn, [dialog_id])[dialog_id]
            dialog_type = identity.dialog_type.value
            read_state = _read_state_for_dialog(self._conn, dialog_id, dialog_type)

        _set_timing_route("local_history")
        db_request = _ListMessagesDbRequest(
            dialog_id=dialog_id,
            limit=request.limit,
            self_id=self._deps.self_id,
            direction=direction,
            direction_enum=HistoryDirection.OLDEST if direction == "oldest" else HistoryDirection.NEWEST,
            anchor_msg_id=anchor_msg_id,
            anchor_sent_at=self._local_history_anchor_sent_at(dialog_id, anchor_msg_id, request.navigation),
            sender_id=request.sender_id,
            sender_name=request.sender_name,
            topic_id=request.topic_id,
            unread_after_id=request.unread_after_id,
            unread=request.unread,
            since_utc=request.since_utc,
            until_utc=request.until_utc,
        )
        result = self._bound_history_result(
            cast(dict[str, object], self._list_messages_from_db(db_request)), db_request, "sent"
        )
        with timing_phase("local_projection"):
            access_metadata = _build_access_metadata(self._conn, dialog_id, status)
        result["data"].update(access_metadata)
        result["data"]["interval_coverage"] = local_history_coverage(
            status, access_metadata["last_synced_at"], access_metadata["history_depth_complete"]
        ).interval_coverage(request.until_utc)
        result["data"]["selection_state"] = local_history_coverage(
            status, access_metadata["last_synced_at"], access_metadata["history_depth_complete"]
        ).selection_state(
            present=bool(result["data"]["messages"]),
            attribution_complete=(
                request.topic_id is None and request.sender_name is None and request.sender_id is None
            ),
            since_utc=request.since_utc,
            until_utc=request.until_utc,
            paginated=anchor_msg_id is not None,
        )
        result["data"]["dialog_type"] = dialog_type
        result["data"]["dialog_name"] = identity.display_name
        result["data"]["dialog_name_source"] = identity.display_name_source
        result["data"]["read_state"] = read_state
        with timing_phase("local_projection"):
            receipt = read_topic_attribution_receipt(self._conn, dialog_id)
            result["data"]["topic_attribution"] = receipt
            selection_state = _topic_selection_state(
                topic_id=request.topic_id,
                messages=result["data"]["messages"],
                status=status,
                receipt=receipt,
            )
            if selection_state is not None:
                result["data"]["selection_state"] = selection_state
        return result

    def _fetch_search_rows(self, sql: str, parameters: dict[str, object]) -> list[object]:
        try:
            return _fetchall_rows(self._conn.execute(sql, parameters))
        except sqlite3.Error as exc:
            raise _LocalSearchIndexUnavailableError from exc

    def _search_messages_global_result(
        self,
        request: _SearchMessagesRequest,
        stemmed: str,
    ) -> _SearchSuccess:
        with timing_phase("local_projection"):
            rows = self._fetch_search_rows(
                _SELECT_FTS_ALL_CHRONOLOGICAL_SQL if request.message_state == "all" else _SELECT_FTS_ALL_SQL,
                {
                    "query": stemmed,
                    "limit": request.limit,
                    "offset": request.offset,
                    "self_id": self._deps.self_id,
                    "since_utc": request.since_utc,
                    "until_utc": request.until_utc,
                },
            )
            identities = read_dialog_identities(
                self._conn, {_object_to_int(row_value(row, "dialog_id")) for row in rows}
            )
        messages = [
            dataclasses.replace(
                message,
                dialog_name=identities[message.dialog_id].display_name,
                dialog_name_source=identities[message.dialog_id].display_name_source,
            )
            for message in self._enrich_search_messages(rows)
        ]
        next_nav = self._search_next_navigation(request, messages, global_mode=True)
        return {
            "ok": True,
            "data": {
                "messages": [dataclasses.asdict(m) for m in messages],
                "dialog_name_source": None,
                "total": len(messages),
                "next_navigation": next_nav,
                "offset": request.offset,
                "read_state_per_dialog": self._read_state_per_dialog(messages),
            },
        }

    def _search_messages_scoped_result(
        self,
        request: _SearchMessagesRequest,
        stemmed: str,
    ) -> _SearchSuccess:
        with timing_phase("local_projection"):
            rows = self._fetch_search_rows(
                _SELECT_FTS_CHRONOLOGICAL_SQL if request.message_state == "all" else _SELECT_FTS_SQL,
                {
                    "query": stemmed,
                    "dialog_id": request.dialog_id,
                    "limit": request.limit,
                    "offset": request.offset,
                    "self_id": self._deps.self_id,
                    "since_utc": request.since_utc,
                    "until_utc": request.until_utc,
                },
            )
        messages, freshness = self._build_read_messages_from_rows(request.dialog_id, rows, log_rendered=False)
        messages = self._restore_search_plain_text(rows, messages)
        identity = read_dialog_identities(self._conn, [request.dialog_id])[request.dialog_id]
        messages = [
            dataclasses.replace(
                message,
                dialog_name=identity.display_name,
                dialog_name_source=identity.display_name_source,
            )
            for message in messages
        ]
        next_nav = self._search_next_navigation(request, messages, global_mode=False)
        with timing_phase("local_projection"):
            row = _fetchone_row(self._conn.execute(_SELECT_SYNC_STATUS_SQL, (request.dialog_id,)))
            scoped_status = _status_from_row(row)
            access_meta = _build_access_metadata(self._conn, request.dialog_id, scoped_status or "not_synced")
        return {
            "ok": True,
            "data": {
                "messages": [dataclasses.asdict(m) for m in messages],
                "dialog_name": identity.display_name,
                "dialog_name_source": identity.display_name_source,
                "total": len(messages),
                "next_navigation": next_nav,
                "offset": request.offset,
                "read_state_per_dialog": self._read_state_per_dialog(messages),
                "reaction_freshness": freshness.as_dict(),
                **access_meta,
            },
        }

    def _enrich_search_messages(self, rows: Sequence[object]) -> list[ReadMessage]:
        """Enrich search hits while retaining raw text for plain snippets.

        ``project_cached_message_facts`` remains the sole content projector.  A
        search hit needs the source text that existed before that projection so
        its bounded snippet cannot expose a hidden-link destination.  Keep that
        source value only for this response; list/full-body reads continue to
        return the canonical projected message.
        """
        raw_messages = [read_message_from_row(row) for row in rows]
        projected = self._enrich_cached_facts(raw_messages)
        return self._restore_search_plain_text(rows, projected, raw_messages=raw_messages)

    @staticmethod
    def _restore_search_plain_text(
        rows: Sequence[object],
        messages: Sequence[ReadMessage],
        *,
        raw_messages: Sequence[ReadMessage] | None = None,
    ) -> list[ReadMessage]:
        """Put raw persisted text back on enriched search rows only.

        The row order is the SQL result order, so pairing by position preserves
        all canonical reaction/read/lifecycle facts without another enrichment
        or projection pass.
        """
        raw = list(raw_messages) if raw_messages is not None else [read_message_from_row(row) for row in rows]
        return [dataclasses.replace(message, text=source.text) for message, source in zip(messages, raw, strict=True)]

    def _search_next_navigation(
        self,
        request: _SearchMessagesRequest,
        messages: Sequence[object],
        *,
        global_mode: bool,
    ) -> str | None:
        if messages and len(messages) == request.limit:
            next_offset = request.offset + request.limit
            nav_dialog_id = 0 if global_mode else request.dialog_id
            return encode_search_navigation(
                next_offset,
                nav_dialog_id,
                request.query,
                request.message_state,
                since_utc=request.since_utc,
                until_utc=request.until_utc,
            )
        return None

    def _search_scheduled_messages(self, request: _SearchMessagesRequest) -> _SearchSuccess | dict[str, object]:
        """Search pending scheduled text in its local mirror.

        This is intentionally a separate source from ``messages_fts`` because
        scheduled rows are mutable and must never enter sent-history FTS.
        The returned rows still use the same ReadMessage envelope plus lifecycle
        metadata as ordinary search results.
        """
        account_coverage: dict[str, object] | None = None
        coverage_result = self._scheduled_account_coverage()
        if isinstance(coverage_result, dict):
            return coverage_result
        _, account_coverage = coverage_result
        if account_coverage.get("state") == "unknown" or not scheduled_messages_available(self._conn):
            return {
                "ok": True,
                "data": {
                    "messages": [],
                    "total": 0,
                    "next_navigation": None,
                    "offset": request.offset,
                    "source": "scheduled_messages",
                    "scheduled_coverage": account_coverage,
                },
            }
        with timing_phase("local_projection"):
            own_basis = self._own_only_basis_by_dialog()
            sql, params = build_scheduled_search_query(
                dialog_id=request.dialog_id,
                query=stem_query(request.query),
                limit=request.limit,
                offset=request.offset,
                since_utc=request.since_utc,
                until_utc=request.until_utc,
            )
            raw_rows = _fetchall_rows(self._conn.execute(sql, params))
        with timing_phase("response_shape"):
            dialog_ids = {_object_to_int(row_value(raw_row, "dialog_id")) for raw_row in raw_rows}
            if request.dialog_id:
                dialog_ids.add(request.dialog_id)
            identities = read_dialog_identities(self._conn, dialog_ids)
            rows: list[dict[str, object]] = [
                self._scheduled_row_projection(
                    raw_row, dialog_id, identities[dialog_id], own_basis.get(dialog_id), self._deps.self_id
                )
                for raw_row in raw_rows
                for dialog_id in [_object_to_int(row_value(raw_row, "dialog_id"))]
            ]
            next_nav = self._search_next_navigation(
                request,
                rows,
                global_mode=not request.dialog_id,
            )
        return {
            "ok": True,
            "data": {
                "messages": rows,
                "total": len(rows),
                "next_navigation": next_nav,
                "offset": request.offset,
                "source": "scheduled_messages",
                "scope": "account",
                "scheduled_coverage": account_coverage,
                **(
                    {
                        "dialog_name": identities[request.dialog_id].display_name,
                        "dialog_name_source": identities[request.dialog_id].display_name_source,
                    }
                    if request.dialog_id
                    else {}
                ),
            },
        }

    @staticmethod
    def _merge_search_results(
        sent_result: _SearchSuccess,
        scheduled_result: _SearchSuccess,
        request: _SearchMessagesRequest,
    ) -> _SearchSuccess:
        sent_data = sent_result["data"]
        scheduled_data = scheduled_result["data"]
        rows = [*sent_data["messages"], *scheduled_data["messages"]]
        rows = list(
            {(row["dialog_id"], row.get("message_state", "sent"), row["message_id"]): row for row in rows}.values()
        )
        rows.sort(
            key=lambda row: (
                int(cast(int | str, row.get("sent_at") or 0)),
                int(cast(int | str, row["message_id"])),
                int(cast(int | str, row["dialog_id"])),
                cast(str, row.get("message_state", "sent")),
            )
        )
        page = rows[request.offset : request.offset + request.limit]
        next_navigation = (
            encode_search_navigation(
                request.offset + request.limit,
                request.dialog_id,
                request.query,
                request.message_state,
                since_utc=request.since_utc,
                until_utc=request.until_utc,
            )
            if len(page) == request.limit
            else None
        )
        return {
            "ok": True,
            "data": {
                "messages": page,
                "total": len(page),
                "next_navigation": next_navigation,
                "offset": request.offset,
                "source": "sync_db+scheduled_messages",
                "read_state_per_dialog": sent_data.get("read_state_per_dialog", {}),
                "scope": "all",
                "scheduled_coverage": scheduled_data.get("scheduled_coverage"),
                "dialog_name": sent_data.get("dialog_name", scheduled_data.get("dialog_name")),
                "dialog_name_source": sent_data.get("dialog_name_source", scheduled_data.get("dialog_name_source")),
            },
        }

    def _scheduled_search_for_mixed(self, request: _SearchMessagesRequest) -> _SearchSuccess:
        result = self._search_scheduled_messages(request)
        if result.get("ok"):
            return cast(_SearchSuccess, result)
        return {
            "ok": True,
            "data": {
                "messages": [],
                "total": 0,
                "next_navigation": None,
                "offset": request.offset,
                "source": "scheduled_messages",
                "scheduled_coverage": {"state": "unknown", "reason": result.get("error")},
            },
        }

    def _fetch_list_dialog_rows(
        self,
        conn: sqlite3.Connection,
        request: _ListDialogsRequest,
        dialog_filter: _ListDialogsFilter,
        req: DirectoryRequest,
    ) -> list[Mapping[str, object]]:
        params: dict[str, object] = {
            "archived_filter": 0 if request.exclude_archived else None,
            "pinned_filter": 0 if request.ignore_pinned else None,
        }
        folder_id = req.folder_id
        if folder_id is not None and folder_id != 1:
            params.update(account_id=req.context.account_id, folder_id=folder_id)
            sql = _FOLDER_DIALOG_ROWS_SQL + " ORDER BY d.pinned DESC, d.last_message_at DESC, m.dialog_id ASC"
        else:
            sql = _LIST_DIALOGS_SQL
        rows = _fetchall_rows(conn.execute(sql, params))
        return [cast(Mapping[str, object], row) for row in rows]

    @staticmethod
    def _fetch_list_dialog_aggregates(
        conn: sqlite3.Connection,
        dialog_ids: Sequence[int],
    ) -> dict[int, _DialogMessageAggregate]:
        if not dialog_ids:
            return {}
        unique_ids = list(dict.fromkeys(dialog_ids))
        rows = _fetchall_rows(
            conn.execute(
                _LIST_DIALOG_MESSAGE_AGGREGATES_SQL,
                {"dialog_ids_json": json.dumps(unique_ids, separators=(",", ":"))},
            )
        )
        return {
            _object_to_int(row_value(row, "dialog_id")): _DialogMessageAggregate(
                local_message_count=_object_to_int(row_value(row, "local_message_count")),
                unread_in=_object_to_int(row_value(row, "unread_in")),
                unread_out=_object_to_int(row_value(row, "unread_out")),
            )
            for row in rows
        }

    @staticmethod
    def _fetch_history_enrollment(
        conn: sqlite3.Connection,
        dialog_ids: Sequence[int],
    ) -> dict[int, bool]:
        if not dialog_ids:
            return {}
        unique_ids = list(dict.fromkeys(dialog_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        rows = _fetchall_rows(
            conn.execute(
                f"SELECT dialog_id, enabled FROM full_history_enrollment WHERE dialog_id IN ({placeholders})",
                unique_ids,
            )
        )
        enrollment: dict[int, bool] = {}
        for row in rows:
            raw_enabled = row_value(row, "enabled")
            if isinstance(raw_enabled, bool) or raw_enabled not in (0, 1):
                raise SyncReadModelContractError(
                    f"invalid persisted history enrollment for dialog {row_value(row, 'dialog_id')!r}"
                )
            enrollment[_object_to_int(row_value(row, "dialog_id"))] = raw_enabled == 1
        return enrollment

    def _dialog_row_matches_filter(
        self,
        dialog_filter: _ListDialogsFilter,
        name: str | None,
        username: str | None = None,
    ) -> bool:
        if dialog_filter.normalized is None:
            return True
        filter_raw_lc = dialog_filter.raw_lower or ""
        for raw_name in (name or "", username or ""):
            name_norm = latinize(raw_name)
            if name_norm and (
                dialog_filter.normalized in name_norm
                or _dialog_filter_matches_acronym(filter_raw_lc, raw_name)
                or _dialog_filter_matches_fuzzy(dialog_filter.normalized, name_norm)
            ):
                return True
        return False

    def _list_dialogs_request_error(self, request: _ListDialogsRequest) -> dict | None:
        if request.message_state not in {"sent", "scheduled", "draft", "all"}:
            return {
                "ok": False,
                "error": "invalid_message_state",
                "message": "message_state must be sent, scheduled, draft, or all",
            }
        if request.scope not in {"all", "own_only"}:
            return {
                "ok": False,
                "error": "invalid_scope",
                "message": "scope must be all or own_only",
            }
        return None

    def _select_list_dialog_rows(  # noqa: PLR0913, PLR0917
        self,
        sql_rows: Sequence[Mapping[str, object]],
        request: _ListDialogsRequest,
        dialog_filter: _ListDialogsFilter,
        scheduled_summary: Mapping[int, tuple[int, int | None, int]],
        own_basis: Mapping[int, tuple[str, ...]],
        identities: Mapping[int, DialogIdentity],
        conn: sqlite3.Connection,
        scheduled_coverages: Mapping[int, dict[str, object]] | None = None,
    ) -> list[_SelectedDialog]:
        selected_rows: list[_SelectedDialog] = []
        for row in sql_rows:
            dialog_id = _object_to_int(row["dialog_id"])
            identity = identities[dialog_id]
            if request.message_state != "scheduled" and request.scope == "own_only" and dialog_id not in own_basis:
                continue
            summary = scheduled_summary.get(dialog_id, (0, None, 0))
            if request.message_state == "scheduled" and summary[0] == 0 and summary[2] == 0:
                continue
            if not self._dialog_row_matches_filter(dialog_filter, identity.display_name, identity.username):
                continue
            selected_rows.append(
                (
                    {
                        **row,
                        "name": identity.display_name,
                        "type": identity.dialog_type.value,
                        "display_name_source": identity.display_name_source,
                        "scheduled_coverage": (
                            self._scheduled_dialog_coverage(dialog_id, conn)
                            if scheduled_coverages is None
                            else scheduled_coverages.get(dialog_id)
                        ),
                    },
                    summary,
                    own_basis.get(dialog_id),
                )
            )
        return selected_rows

    def _project_list_dialog_rows(
        self,
        conn: sqlite3.Connection,
        selected_rows: Sequence[_SelectedDialog],
        request: _ListDialogsRequest,
        directory_coverage: dict[str, object],
        scheduled_coverage: dict[str, object],
    ) -> _DialogPageSuccess:
        dialog_ids = [_object_to_int(row["dialog_id"]) for row, _, _ in selected_rows]
        aggregates = self._fetch_list_dialog_aggregates(conn, dialog_ids)
        enrollment_by_dialog = self._fetch_history_enrollment(conn, dialog_ids)
        read_model_now = int(time.time())
        dialogs: list[dict[str, object]] = []
        max_snapshot: int | None = None
        for row, summary, inclusion_basis in selected_rows:
            dialog_id = _object_to_int(row["dialog_id"])
            row_data, snapshot_at = self._shape_dialog_row(
                row,
                aggregates.get(dialog_id, _DialogMessageAggregate()),
                enrollment_by_dialog.get(dialog_id),
                read_model_now,
                summary,
                inclusion_basis,
            )
            if snapshot_at is not None and (max_snapshot is None or snapshot_at > max_snapshot):
                max_snapshot = snapshot_at
            dialogs.append(row_data)
        return {
            "ok": True,
            "data": {
                "dialogs": dialogs,
                "snapshot_age_h": _compute_snapshot_age_h(max_snapshot, read_model_now),
                "bootstrap_pending": False,
                "scope": request.scope,
                "directory_coverage": directory_coverage,
                "scheduled_coverage": scheduled_coverage,
            },
        }

    @staticmethod
    def _empty_list_dialogs_response(
        scope: str,
        directory_coverage: dict[str, object],
        scheduled_coverage: dict[str, object],
        *,
        bootstrap_pending: bool,
    ) -> _DialogPageSuccess:
        return {
            "ok": True,
            "data": {
                "dialogs": [],
                "snapshot_age_h": None,
                "bootstrap_pending": bootstrap_pending,
                "scope": scope,
                "directory_coverage": directory_coverage,
                "scheduled_coverage": scheduled_coverage,
            },
        }

    def _shape_dialog_row(  # noqa: PLR0913, PLR0917
        self,
        row: Mapping[str, object],
        aggregate: _DialogMessageAggregate,
        enrollment_enabled: bool | None,
        read_model_now: int,
        scheduled_summary: tuple[int, int | None, int] = (0, None, 0),
        inclusion_basis: tuple[str, ...] | None = None,
    ) -> tuple[dict[str, object], int | None]:
        d_id = _object_to_int(row["dialog_id"])
        local_count = aggregate.local_message_count
        sync_read_model = build_sync_read_model(
            persisted_status=cast(str | None, row["sync_status"]),
            history_depth_complete=bool(row["history_depth_complete"]),
            enrollment_enabled=enrollment_enabled,
            last_synced_at=_object_to_int_or_none(row["last_synced_at"]),
            last_event_at=_object_to_int_or_none(row["last_event_at"]),
            last_delta_checked_at=_object_to_int_or_none(row["last_delta_checked_at"]),
            saved_message_count=local_count,
            total_messages=_object_to_int_or_none(row["total_messages"]),
            now=read_model_now,
        )

        row_data: dict[str, object] = {
            "id": d_id,
            "name": row["name"],
            "display_name_source": row["display_name_source"],
            "type": row["type"],
            "topic_capability": row["topic_capability"],
            "last_message_at": row["last_message_at"],
            "first_message_at": _object_to_int_or_none(row.get("first_message_at")),
            "last_message_direction": _object_to_str_or_none(row.get("last_message_direction")),
            "archived": None if row["archived"] is None else bool(row["archived"]),
            # Telegram-authoritative dialog fact. NULL means this snapshot has
            # not observed a count; never infer it from local message rows.
            "unread_count": _object_to_int_or_none(row["unread_count"]),
            "members": row["members"],
            "joined_at": row["joined_at"],
            "created_at": row["created_at"],
            **sync_read_model.to_wire(),
            "access_lost_at": row["access_lost_at"],
            "unread_in": None,
            "unread_out": None,
            "unread_mentions_count": _object_to_int_or_none(row["unread_mentions_count"]),
            "unread_reactions_count": _object_to_int_or_none(row["unread_reactions_count"]),
            **ReadingService._dialog_lifecycle_fields(row, scheduled_summary, inclusion_basis),
        }
        if DialogType.parse(_object_to_str_or_none(row["type"])) == DialogType.USER:
            row_data["unread_in"] = aggregate.unread_in
            row_data["unread_out"] = aggregate.unread_out
        return row_data, _object_to_int_or_none(row["snapshot_at"])

    @staticmethod
    def _dialog_lifecycle_fields(
        row: Mapping[str, object],
        scheduled_summary: tuple[int, int | None, int],
        inclusion_basis: tuple[str, ...] | None,
    ) -> dict[str, object]:
        return {
            "scheduled_count": scheduled_summary[0],
            "next_scheduled_at": scheduled_summary[1],
            "unresolved_scheduled_count": scheduled_summary[2],
            "inclusion_basis": list(inclusion_basis) if inclusion_basis is not None else None,
            "scheduled_coverage": row.get("scheduled_coverage"),
        }

    def _resolve_unread_position(
        self,
        dialog_id: int,
        unread_after_id: int | None,
    ) -> _UnreadPositionResult:
        """Resolve unread cutoff from synced_dialogs."""
        if unread_after_id is not None:
            return _UnreadPosition(unread_after_id)
        with timing_phase("local_projection"):
            row = _fetchone_row(self._conn.execute(_GET_READ_POSITION_SQL, (dialog_id,)))
        if row is not None:
            values = _row_sequence(row)
            if values and values[0] is not None:
                return _UnreadPosition(_object_to_int(values[0]))
        return _ReadPositionPending()

    def _local_context_anchor(
        self,
        dialog_id: int,
        anchor_message_id: int,
        since_utc: int | None,
        until_utc: int | None,
    ) -> int | dict[str, object]:
        """Require a retained visible anchor and return its chronological position."""
        with timing_phase("local_projection"):
            anchor = read_context_anchor(self._conn, dialog_id, anchor_message_id)
        unavailable = None
        if anchor is None:
            unavailable = "anchor_missing"
        elif anchor[1]:
            unavailable = "anchor_deleted"
        elif (since_utc is not None and anchor[0] < since_utc) or (until_utc is not None and anchor[0] >= until_utc):
            unavailable = "anchor_outside_time_range"
        if unavailable is not None:
            return {
                "ok": False,
                "error": "local_context_unavailable",
                "message": "The requested anchor is unavailable in the retained local selection.",
                "context_availability": unavailable,
                "required_action": "Choose a retained anchor or call request_message_history with the dialog and anchor_message_id.",
            }
        assert anchor is not None
        return anchor[0]

    def _list_messages_context_window(  # noqa: PLR0914
        self,
        dialog_id: int,
        anchor_message_id: int,
        context_size: int,
        since_utc: int | None = None,
        until_utc: int | None = None,
    ) -> dict:
        """Return messages centred on anchor_message_id from sync.db."""
        anchor_sent_at = self._local_context_anchor(dialog_id, anchor_message_id, since_utc, until_utc)
        if isinstance(anchor_sent_at, dict):
            return anchor_sent_at
        before_count = context_size // 2
        after_count = context_size - before_count - 1
        with timing_phase("local_projection"):
            before_rows = _fetchall_rows(
                self._conn.execute(
                    _LIST_MESSAGES_BASE_SQL
                    + " AND (m.sent_at < :anchor_sent_at OR (m.sent_at = :anchor_sent_at AND m.message_id <= :anchor)) AND (:since_utc IS NULL OR m.sent_at >= :since_utc) AND (:until_utc IS NULL OR m.sent_at < :until_utc) ORDER BY m.sent_at DESC, m.message_id DESC LIMIT :limit",
                    {
                        "dialog_id": dialog_id,
                        "self_id": self._deps.self_id,
                        "anchor": anchor_message_id,
                        "anchor_sent_at": anchor_sent_at,
                        "limit": context_size,
                        "since_utc": since_utc,
                        "until_utc": until_utc,
                    },
                )
            )

            after_rows = _fetchall_rows(
                self._conn.execute(
                    _LIST_MESSAGES_BASE_SQL
                    + " AND (m.sent_at > :anchor_sent_at OR (m.sent_at = :anchor_sent_at AND m.message_id > :anchor)) AND (:since_utc IS NULL OR m.sent_at >= :since_utc) AND (:until_utc IS NULL OR m.sent_at < :until_utc) ORDER BY m.sent_at ASC, m.message_id ASC LIMIT :limit",
                    {
                        "dialog_id": dialog_id,
                        "self_id": self._deps.self_id,
                        "anchor": anchor_message_id,
                        "anchor_sent_at": anchor_sent_at,
                        "limit": context_size,
                        "since_utc": since_utc,
                        "until_utc": until_utc,
                    },
                )
            )

        with timing_phase("response_shape"):
            selected_before = before_rows[: before_count + 1]
            selected_after = after_rows[:after_count]
            remaining = context_size - len(selected_before) - len(selected_after)
            if remaining > 0:
                selected_after.extend(after_rows[after_count : after_count + remaining])
                remaining = context_size - len(selected_before) - len(selected_after)
            if remaining > 0:
                selected_before.extend(before_rows[before_count + 1 : before_count + 1 + remaining])
            rows = list(reversed(selected_before)) + list(selected_after)
        messages, freshness = self._build_read_messages_from_rows(dialog_id, rows, log_rendered=True)
        wire_rows, truncation = self._bound_context_messages(messages, anchor_message_id)
        with timing_phase("local_projection"):
            identity = read_dialog_identities(self._conn, [dialog_id])[dialog_id]
            dialog_type = identity.dialog_type.value
            read_state = _read_state_for_dialog(self._conn, dialog_id, dialog_type)
        with timing_phase("response_shape"):
            return {
                "ok": True,
                "data": {
                    "messages": wire_rows,
                    "truncation": truncation,
                    "source": "sync_db",
                    "anchor_message_id": anchor_message_id,
                    "selection_state": "present",
                    **_build_access_metadata(
                        self._conn,
                        dialog_id,
                        _status_from_row(_fetchone_row(self._conn.execute(_SELECT_SYNC_STATUS_SQL, (dialog_id,))))
                        or "not_synced",
                    ),
                    "next_navigation": None,
                    "dialog_type": dialog_type,
                    "dialog_name": identity.display_name,
                    "dialog_name_source": identity.display_name_source,
                    "read_state": read_state,
                    "reaction_freshness": freshness.as_dict(),
                },
            }

    def _list_messages_from_db(self, req: _ListMessagesDbRequest) -> _SentPageSuccess:
        """Read messages from sync.db using the dynamic query builder."""
        with timing_phase("local_projection"):
            sql, params = _build_list_messages_query(req, query_logger=self._logger)
            rows = _fetchall_rows(self._conn.execute(sql, params))

        messages, freshness = self._build_read_messages_from_rows(req.dialog_id, rows, log_rendered=True)
        with timing_phase("response_shape"):
            next_nav = self._maybe_encode_next_nav(
                _NextNavContext(
                    messages=messages,
                    limit=req.limit,
                    dialog_id=req.dialog_id,
                    direction=req.direction,
                    direction_enum=req.direction_enum,
                    topic_id=req.topic_id,
                    logger=self._logger,
                    request_id=self._deps.rid,
                    message_state="sent",
                    unread=req.unread,
                    since_utc=req.since_utc,
                    until_utc=req.until_utc,
                ),
            )
            return {
                "ok": True,
                "data": {
                    "messages": [dataclasses.asdict(m) for m in messages],
                    "source": "sync_db",
                    "next_navigation": next_nav,
                    "reaction_freshness": freshness.as_dict(),
                },
            }

    def _own_only_basis_by_dialog(self, conn: sqlite3.Connection | None = None) -> dict[int, tuple[str, ...]]:
        """Return the required ownership cache; schema errors fail closed."""
        source = self._conn if conn is None else conn
        return own_only_basis_by_dialog(source)

    @staticmethod
    def _scheduled_directory_coverage(
        conn: sqlite3.Connection, coverage: dict[str, object] | None
    ) -> dict[str, object]:
        return coverage if coverage is not None else read_dialog_directory_coverage(conn).to_wire()

    def _scheduled_account_coverage(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        account_id: int | None = None,
        directory_coverage: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, object]] | dict[str, object]:
        """Read scheduled account and baseline coverage without acquiring or mutating facts."""
        source = self._conn if conn is None else conn
        account_id = self._deps.self_id if account_id is None else account_id
        if type(account_id) is not int or account_id <= 0:
            return {
                "ok": False,
                "error": "scheduled_account_unverified",
                "message": "The local scheduled queue is not bound to a verified Telegram account.",
            }
        try:
            account = _fetchone_row(
                source.execute(
                    "SELECT account_id,directory_generation,next_retry_at,last_snapshot_at,last_error "
                    "FROM scheduled_sync_state WHERE key='account'"
                )
            )
            if account is None or row_value(account, "account_id") is None:
                return account_id, {"state": "unknown", "reason": "scheduled_account_unbound"}
            if row_value(account, "account_id") != account_id:
                return {
                    "ok": False,
                    "error": "scheduled_account_mismatch",
                    "message": "The local scheduled queue account does not match the verified Telegram account.",
                }
            directory = self._scheduled_directory_coverage(source, directory_coverage)
            state_count_rows = cast(
                list[tuple[object, object]],
                source.execute(
                    "SELECT coverage_state,COUNT(*) FROM scheduled_reconciliation_state GROUP BY coverage_state"
                ).fetchall(),
            )
            state_counts = {cast(str, row[0]): _object_to_int(row[1]) for row in state_count_rows}
            baseline_missing_count = _object_to_int(
                cast(
                    tuple[object],
                    source.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT dialog_id FROM dialogs UNION "
                        "SELECT dialog_id FROM scheduled_messages WHERE message_state IN ('scheduled','unknown_missing') UNION "
                        "SELECT ?"
                        ") AS candidates LEFT JOIN scheduled_reconciliation_state s USING(dialog_id) "
                        "WHERE s.dialog_id IS NULL",
                        (account_id,),
                    ).fetchone(),
                )[0]
            )
            acquisition_due = _object_to_int(
                cast(
                    tuple[object],
                    source.execute(
                        "SELECT COUNT(*) FROM scheduled_reconciliation_state "
                        "WHERE acquisition_block IS NULL AND (repair_due_at IS NOT NULL OR discovery_due_at IS NOT NULL) "
                        "AND NOT EXISTS (SELECT 1 FROM synced_dialogs d WHERE d.dialog_id=scheduled_reconciliation_state.dialog_id AND d.status='access_lost')"
                    ).fetchone(),
                )[0]
            )
        except sqlite3.Error, TypeError, IndexError, KeyError:
            return {
                "ok": False,
                "error": "scheduled_coverage_unavailable",
                "message": "Scheduled queue account coverage could not be read safely.",
            }
        data = self._scheduled_account_coverage_data(
            account_id=account_id,
            account=account,
            directory=directory,
            state_counts=state_counts,
            baseline_missing_count=baseline_missing_count,
            acquisition_due=acquisition_due,
        )
        data["acquisition_blocked_dialog_count"] = source.execute(
            "SELECT COUNT(*) FROM scheduled_reconciliation_state s WHERE s.acquisition_block IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM synced_dialogs d WHERE d.dialog_id=s.dialog_id AND d.status='access_lost')"
        ).fetchone()[0]
        return account_id, data

    @staticmethod
    def _scheduled_account_coverage_data(  # noqa: PLR0913
        *,
        account_id: int,
        account: object,
        directory: dict[str, object],
        state_counts: dict[str, int],
        baseline_missing_count: int,
        acquisition_due: int,
    ) -> dict[str, object]:
        directory_generation = directory.get("publication_generation")
        enumerated_generation = _object_to_int_or_none(row_value(account, "directory_generation"))
        generation_matches = enumerated_generation is not None and enumerated_generation == directory_generation
        incomplete_count = sum(state_counts.get(state, 0) for state in ("unknown", "inaccessible"))
        coverage_state = (
            "complete" if generation_matches and incomplete_count == 0 and baseline_missing_count == 0 else "partial"
        )
        return {
            "state": coverage_state,
            "account_id": account_id,
            "directory_generation": directory_generation,
            "enumerated_generation": enumerated_generation,
            "generation_matches": generation_matches,
            "directory_coverage": directory,
            "baseline_counts": {
                "complete": state_counts.get("complete", 0),
                "unknown": state_counts.get("unknown", 0),
                "inaccessible": state_counts.get("inaccessible", 0),
                "unsupported": state_counts.get("unsupported", 0),
                "missing": baseline_missing_count,
            },
            "acquisition_due_dialog_count": acquisition_due,
            "next_retry_at": _object_to_int_or_none(row_value(account, "next_retry_at")),
            "last_snapshot_at": _object_to_int_or_none(row_value(account, "last_snapshot_at")),
            "last_error": _object_to_str_or_none(row_value(account, "last_error")),
        }

    def _scheduled_dialog_coverage(self, dialog_id: int, conn: sqlite3.Connection | None = None) -> dict[str, object]:
        source = self._conn if conn is None else conn
        try:
            account = _fetchone_row(source.execute("SELECT account_id FROM scheduled_sync_state WHERE key='account'"))
            if (
                type(self._deps.self_id) is not int
                or account is None
                or row_value(account, "account_id") != self._deps.self_id
            ):
                return {"state": "unknown", "reason": "scheduled_account_not_bound"}
            row = _fetchone_row(
                source.execute(
                    "SELECT coverage_state,coverage_reason,baseline_observed_at,directory_generation,"
                    "repair_due_at,discovery_due_at,acquisition_block, "
                    "EXISTS (SELECT 1 FROM synced_dialogs d WHERE d.dialog_id=scheduled_reconciliation_state.dialog_id AND d.status='access_lost') AS access_lost "
                    "FROM scheduled_reconciliation_state WHERE dialog_id=?",
                    (dialog_id,),
                )
            )
        except sqlite3.Error:
            row = None
        if row is None:
            return {
                "state": "unknown",
                "reason": "baseline_missing",
                "baseline_observed_at": None,
                "directory_generation": None,
                "acquisition_pending": False,
            }
        return {
            "state": row_value(row, "coverage_state"),
            "reason": row_value(row, "coverage_reason"),
            "baseline_observed_at": _object_to_int_or_none(row_value(row, "baseline_observed_at")),
            "directory_generation": _object_to_int_or_none(row_value(row, "directory_generation")),
            **_scheduled_acquisition_projection(
                row_value(row, "acquisition_block"),
                row_value(row, "access_lost"),
                row_value(row, "repair_due_at"),
                row_value(row, "discovery_due_at"),
            ),
        }

    @staticmethod
    def _scheduled_filter_fingerprint(
        *,
        sender_id: int | None,
        sender_name: str | None,
        topic_id: int | None,
        since_utc: int | None,
        until_utc: int | None,
    ) -> str:
        payload = json.dumps(
            [sender_id, sender_name, topic_id, since_utc, until_utc],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        return hashlib.sha256(payload).hexdigest()[:24]

    def _list_scheduled_queue(  # noqa: PLR0914
        self,
        request: _ListMessagesRequest,
        *,
        dialog_id: int | None,
        read_scope: str,
        direction: str,
    ) -> dict:
        """Read pending scheduled facts with a local, account-bound keyset."""
        _set_timing_route("local_non_sent_state")
        with timing_phase("local_projection"):
            account_result = self._scheduled_account_coverage()
        if isinstance(account_result, dict):
            return account_result
        account_id, coverage = account_result
        with timing_phase("resolution"):
            fingerprint = self._scheduled_filter_fingerprint(
                sender_id=request.sender_id,
                sender_name=request.sender_name,
                topic_id=request.topic_id,
                since_utc=request.since_utc,
                until_utc=request.until_utc,
            )
            navigation = self._bind_scheduled_queue_navigation(
                request,
                account_id=account_id,
                fingerprint=fingerprint,
                dialog_id=dialog_id,
                read_scope=read_scope,
                direction=direction,
            )
        if isinstance(navigation, dict):
            return navigation
        anchor, direction = navigation
        raw_rows = self._read_scheduled_queue_rows(request, dialog_id, direction, anchor, coverage)
        with timing_phase("response_shape"):
            has_more = len(raw_rows) > request.limit
            selected = raw_rows[: request.limit]
            selected_count = len(selected)
            rows, identities = self._project_scheduled_queue_rows(selected, dialog_id, account_id)
            bounded_rows, budget_truncated = self._bound_scheduled_queue_rows(rows)
            if budget_truncated:
                selected = selected[: len(bounded_rows)]
                has_more = True
            rows = bounded_rows if direction == "oldest" else list(reversed(bounded_rows))
            next_navigation = None
            if has_more and selected:
                next_navigation = self._scheduled_queue_next_navigation(
                    selected[-1],
                    account_id=account_id,
                    read_scope=read_scope,
                    dialog_id=dialog_id,
                    direction=direction,
                    fingerprint=fingerprint,
                )
            data: dict[str, object] = {
                "messages": rows,
                "source": "scheduled_messages",
                "next_navigation": next_navigation,
                "message_state": "scheduled",
                "read_scope": read_scope,
                "navigation_direction": direction,
                "scope": "all",
                "scheduled_coverage": coverage,
                "has_more": has_more,
                "truncation": {
                    "is_truncated": budget_truncated,
                    "shown_count": len(rows),
                    "hidden_count": selected_count - len(rows) if budget_truncated else 0,
                    "reason": "response_budget" if budget_truncated else None,
                },
            }
            if dialog_id is not None:
                identity = identities[dialog_id]
                data.update(
                    dialog_id=dialog_id,
                    dialog_name=identity.display_name,
                    dialog_name_source=identity.display_name_source,
                    dialog_type=identity.dialog_type.value,
                    dialog_scheduled_coverage=self._scheduled_dialog_coverage(dialog_id),
                )
            return {"ok": True, "data": data}

    @staticmethod
    def _bind_scheduled_queue_navigation(  # noqa: PLR0913
        request: _ListMessagesRequest,
        *,
        account_id: int,
        fingerprint: str,
        dialog_id: int | None,
        read_scope: str,
        direction: str,
    ) -> tuple[ScheduledQueueNavigationToken | None, str] | dict:
        anchor: ScheduledQueueNavigationToken | None = None
        if request.navigation not in (None, "latest", "start", "newest", "oldest"):
            try:
                anchor = decode_scheduled_queue_navigation(request.navigation)
            except ValueError as exc:
                return {"ok": False, "error": "invalid_navigation", "message": str(exc)}
            # The opaque cursor owns its traversal direction. MCP's direction
            # defaults to newest on continuation, including after start/oldest.
            direction = anchor.direction.value
            if (
                anchor.account_id != account_id
                or anchor.read_scope != read_scope
                or anchor.dialog_id != dialog_id
                or anchor.filter_fingerprint != fingerprint
            ):
                return {
                    "ok": False,
                    "error": "invalid_navigation",
                    "message": "Navigation token belongs to a different account, scope, direction, or filter.",
                }
        elif request.navigation in {"oldest", "start"}:
            direction = "oldest"
        return anchor, direction

    def _read_scheduled_queue_rows(
        self,
        request: _ListMessagesRequest,
        dialog_id: int | None,
        direction: str,
        anchor: ScheduledQueueNavigationToken | None,
        coverage: dict[str, object],
    ) -> list[object]:
        if coverage.get("state") == "unknown" or not scheduled_messages_available(self._conn):
            raw_rows: list[object] = []
        else:
            with timing_phase("local_projection"):
                sql, params = build_scheduled_global_list_query(
                    dialog_id=dialog_id,
                    limit=request.limit + 1,
                    direction=direction,
                    anchor_bucket=anchor.time_bucket if anchor is not None else None,
                    anchor_scheduled_at=anchor.scheduled_at if anchor is not None else None,
                    anchor_dialog_id=anchor.anchor_dialog_id if anchor is not None else None,
                    anchor_message_id=anchor.message_id if anchor is not None else None,
                    sender_id=request.sender_id,
                    topic_id=request.topic_id,
                    since_utc=request.since_utc,
                    until_utc=request.until_utc,
                )
                raw_rows = _fetchall_rows(self._conn.execute(sql, params))
        return raw_rows

    def _project_scheduled_queue_rows(
        self,
        selected: list[object],
        dialog_id: int | None,
        account_id: int,
    ) -> tuple[list[dict], dict[int, DialogIdentity]]:
        identities = read_dialog_identities(
            self._conn,
            {_object_to_int(row_value(row, "dialog_id")) for row in selected}
            | ({dialog_id} if dialog_id is not None else set()),
        )
        own_basis = self._own_only_basis_by_dialog()
        rows: list[dict] = []
        for raw_row in selected:
            row_dialog_id = _object_to_int(row_value(raw_row, "dialog_id"))
            rows.append(
                self._scheduled_row_projection(
                    raw_row, row_dialog_id, identities[row_dialog_id], own_basis.get(row_dialog_id), account_id
                )
            )
        return rows, identities

    def _scheduled_row_projection(
        self,
        raw_row: object,
        dialog_id: int,
        identity: DialogIdentity,
        inclusion_basis: tuple[str, ...] | None,
        account_id: int | None,
    ) -> dict[str, object]:
        return {
            **scheduled_row_to_wire(raw_row, inclusion_basis=inclusion_basis, account_id=account_id),
            "dialog_name": identity.display_name,
            "dialog_name_source": identity.display_name_source,
            "dialog_type": identity.dialog_type.value,
            "scheduled_coverage": self._scheduled_dialog_coverage(dialog_id),
        }

    def _bound_scheduled_queue_rows(self, rows: list[dict[str, object]]) -> tuple[list[dict[str, object]], bool]:
        return _bound_response_rows(rows, self._deps.draft_response_budget_bytes, lambda row: row)

    def _bound_history_result(self, result: dict, req: _ListMessagesDbRequest, state: str) -> dict:
        rows = result["data"]["messages"]
        bounded, truncated = self._bound_scheduled_queue_rows(rows)
        if not truncated:
            return result
        result["data"]["messages"] = bounded
        result["data"]["next_navigation"] = self._maybe_encode_next_nav(
            _NextNavContext(
                messages=bounded,
                limit=len(bounded),
                dialog_id=req.dialog_id,
                direction=req.direction,
                direction_enum=req.direction_enum,
                topic_id=req.topic_id,
                logger=self._logger,
                request_id=self._deps.rid,
                message_state=state,
                unread=req.unread,
                since_utc=req.since_utc,
                until_utc=req.until_utc,
            )
        )
        result["data"]["truncation"] = {
            "is_truncated": True,
            "shown_count": len(bounded),
            "hidden_count": len(rows) - len(bounded),
            "reason": "response_budget",
        }
        return result

    def _bound_context_messages(self, messages: list[ReadMessage], anchor: int) -> tuple[list[dict], dict]:
        rows = [dataclasses.asdict(message) for message in messages]
        ranked = sorted(rows, key=lambda row: abs(cast(int, row["message_id"]) - anchor))
        bounded, truncated = self._bound_scheduled_queue_rows(ranked)
        included = {row["message_id"] for row in bounded}
        page = [row for row in rows if row["message_id"] in included]
        return page, {
            "is_truncated": truncated,
            "shown_count": len(page),
            "hidden_count": len(rows) - len(page),
            "reason": "response_budget" if truncated else None,
        }

    @staticmethod
    def _scheduled_queue_next_navigation(  # noqa: PLR0913
        last: object,
        *,
        account_id: int,
        read_scope: str,
        dialog_id: int | None,
        direction: str,
        fingerprint: str,
    ) -> str:
        last_dialog_id = _object_to_int(row_value(last, "dialog_id"))
        scheduled_at = _object_to_int_or_none(row_value(last, "scheduled_at"))
        return encode_scheduled_queue_navigation(
            ScheduledQueueNavigationToken(
                account_id=account_id,
                read_scope=cast("Literal['dialog', 'all_dialogs']", read_scope),
                dialog_id=dialog_id,
                direction=HistoryDirection.OLDEST if direction == "oldest" else HistoryDirection.NEWEST,
                filter_fingerprint=fingerprint,
                time_bucket=0 if scheduled_at is None else 1,
                scheduled_at=scheduled_at,
                anchor_dialog_id=last_dialog_id,
                message_id=_object_to_int(row_value(last, "message_id")),
            )
        )

    def _list_scheduled_messages_from_db(
        self, req: _ListMessagesDbRequest
    ) -> _ScheduledPageSuccess | dict[str, object]:
        """Read pending scheduled messages from the separate local mirror.

        Scheduled messages deliberately do not use ``messages`` or any of its
        derived tables.  This path is local-only: it never falls back to a
        Telegram request when the mirror is empty or unavailable.
        When ``own_only_dialogs`` exists, its ownership cache is authoritative.
        """
        coverage_result = self._scheduled_account_coverage()
        if isinstance(coverage_result, dict):
            return coverage_result
        account_id, account_coverage = coverage_result
        with timing_phase("local_projection"):
            own_basis: dict[int, tuple[str, ...]] = {}
            if account_coverage.get("state") != "unknown" and scheduled_messages_available(self._conn):
                own_basis = self._own_only_basis_by_dialog()
                anchor_sent_at = req.anchor_sent_at
                if req.anchor_msg_id is not None and anchor_sent_at is None:
                    anchor_sent_at = scheduled_message_time(self._conn, req.dialog_id, req.anchor_msg_id)
                sql, params = build_scheduled_list_query(
                    req,
                    anchor_sent_at=anchor_sent_at,
                )
                raw_rows = _fetchall_rows(self._conn.execute(sql, params))
            else:
                raw_rows = []

        with timing_phase("response_shape"):
            identity_ids = {req.dialog_id}
            identity_ids.update(_object_to_int(row_value(raw_row, "dialog_id")) for raw_row in raw_rows)
            identities = read_dialog_identities(self._conn, identity_ids)
            rows: list[dict[str, object]] = [
                self._scheduled_row_projection(
                    raw_row, dialog_id, identities[dialog_id], own_basis.get(dialog_id, ()), account_id
                )
                for raw_row in raw_rows
                for dialog_id in [_object_to_int(row_value(raw_row, "dialog_id"))]
            ]
            next_nav = self._maybe_encode_next_nav(
                _NextNavContext(
                    messages=rows,
                    limit=req.limit,
                    dialog_id=req.dialog_id,
                    direction=req.direction,
                    direction_enum=req.direction_enum,
                    topic_id=req.topic_id,
                    logger=self._logger,
                    request_id=self._deps.rid,
                    message_state="scheduled",
                    since_utc=req.since_utc,
                    until_utc=req.until_utc,
                )
            )
            return {
                "ok": True,
                "data": {
                    "messages": rows,
                    "source": "scheduled_messages",
                    "next_navigation": next_nav,
                    "message_state": "scheduled",
                    "scope": "all",
                    "account_coverage": account_coverage,
                    "scheduled_coverage": self._scheduled_dialog_coverage(req.dialog_id),
                    "dialog_name": identities[req.dialog_id].display_name,
                    "dialog_name_source": identities[req.dialog_id].display_name_source,
                },
            }

    def _list_draft_messages_from_db(
        self, req: _ListMessagesDbRequest, *, navigation: str | None = None
    ) -> _DraftPageSuccess | _DraftPageError:
        """Read mutable author-only composition from the dedicated local projection.

        This path has no gateway dependency.  Empty local rows and unavailable
        receipts remain visible through ``draft_coverage`` instead of being
        misrepresented as an empty sent-history page.
        """
        with timing_phase("local_projection"):
            records, coverage = read_drafts(
                self._conn,
                account_id=self._deps.self_id,
                dialog_id=req.dialog_id,
                topic_id=req.topic_id,
                sender_id=req.sender_id,
                since_utc=req.since_utc,
                until_utc=req.until_utc,
            )
        visible = self._visible_drafts(records, req.direction)
        start = self._draft_cursor_start(navigation, req, coverage.projection_fingerprint, visible)
        if isinstance(start, dict):
            return start
        candidates = visible[start : start + req.limit]
        with timing_phase("response_shape"):
            page, budget_truncated = self._bounded_draft_page(candidates)
            rows = [self._draft_wire_row(record) for record in page]
        next_navigation = self._draft_next_navigation(req, coverage.projection_fingerprint, visible, page, start)
        response: _DraftPageSuccess = {
            "ok": True,
            "data": {
                "messages": rows,
                "source": "draft_current",
                "next_navigation": next_navigation,
                "message_state": "draft",
                "scope": "own_only",
                "draft_coverage": coverage.to_wire(),
                "draft_fingerprint": coverage.projection_fingerprint,
                "truncation": {
                    "is_truncated": budget_truncated,
                    "shown_count": len(page),
                    "hidden_count": len(visible) - start - len(page) if budget_truncated else 0,
                    "reason": "response_budget" if budget_truncated else None,
                },
            },
        }
        self._attach_dialog_identity(cast(dict[str, object], response), req.dialog_id)
        return response

    def _attach_dialog_identity(self, response: dict, dialog_id: int) -> dict:
        """Attach the canonical owner bundle to a successful scoped response."""
        identity = read_dialog_identities(self._conn, [dialog_id])[dialog_id]
        data = response.get("data")
        if isinstance(data, dict):
            data.update(
                {
                    "dialog_type": identity.dialog_type.value,
                    "dialog_name": identity.display_name,
                    "dialog_name_source": identity.display_name_source,
                }
            )
        return response

    @staticmethod
    def _visible_drafts(records: list[DraftReadRecord], direction: str) -> list[DraftReadRecord]:
        visible = [record for record in records if record.state == "present"]
        visible.sort(
            key=lambda record: (record.observation_completed_at, draft_message_key(record)),
            reverse=direction != "oldest",
        )
        return visible

    @staticmethod
    def _draft_cursor_start(
        navigation: str | None,
        req: _ListMessagesDbRequest,
        fingerprint: str | None,
        visible: list[DraftReadRecord],
    ) -> int | _DraftPageError:
        if navigation in (None, "newest", "oldest"):
            return 0
        try:
            cursor = decode_navigation_token(navigation)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_navigation", "message": str(exc)}
        error = ReadingService._draft_cursor_error(cursor, req, fingerprint)
        if error is not None:
            return error
        if cursor.message_state == "all" and cursor.draft_key is None:
            return 0
        assert cursor.draft_key is not None
        positions = {draft_message_key(record): index for index, record in enumerate(visible)}
        if cursor.draft_key not in positions:
            return ReadingService._draft_projection_changed("Draft scope changed since this page.")
        return positions[cursor.draft_key] + 1

    @staticmethod
    def _draft_cursor_error(
        cursor: NavigationToken, req: _ListMessagesDbRequest, fingerprint: str | None
    ) -> _DraftPageError | None:
        if cursor.kind != "history" or cursor.message_state not in {"draft", "all"}:
            return {"ok": False, "error": "invalid_navigation", "message": "Navigation token is not a draft cursor."}
        if cursor.dialog_id != req.dialog_id or cursor.topic_id != req.topic_id:
            return {
                "ok": False,
                "error": "invalid_navigation",
                "message": "Navigation token belongs to a different draft scope.",
            }
        if cursor.since_utc != req.since_utc or cursor.until_utc != req.until_utc:
            return {
                "ok": False,
                "error": "invalid_navigation",
                "message": "Navigation token belongs to a different time range.",
            }
        # all+unread never reaches draft validation: the history token binds
        # unread before this path, and that mode selects published rows only.
        if cursor.draft_fingerprint != fingerprint:
            return ReadingService._draft_projection_changed("Draft composition changed since this page.")
        if cursor.message_state == "draft" and cursor.draft_key is None:
            return {"ok": False, "error": "invalid_navigation", "message": "Draft cursor is missing its scope key."}
        return None

    @staticmethod
    def _draft_projection_changed(detail: str) -> _DraftPageError:
        return {
            "ok": False,
            "error": "draft_projection_changed",
            "message": f"{detail} Action: restart the draft read from the beginning.",
        }

    @staticmethod
    def _draft_next_navigation(
        req: _ListMessagesDbRequest,
        fingerprint: str | None,
        visible: list[DraftReadRecord],
        page: list[DraftReadRecord],
        start: int,
    ) -> str | None:
        if len(visible) <= start + len(page) or not page:
            return None
        return encode_history_navigation(
            None,
            req.dialog_id,
            topic_id=req.topic_id,
            direction=req.direction_enum,
            message_state="draft",
            since_utc=req.since_utc,
            until_utc=req.until_utc,
            draft_key=draft_message_key(page[-1]),
            draft_fingerprint=fingerprint,
        )

    def _bounded_draft_page(self, candidates: list[DraftReadRecord]) -> tuple[list[DraftReadRecord], bool]:
        """Keep complete draft rows within the structured response byte budget."""
        return _bound_response_rows(candidates, self._deps.draft_response_budget_bytes, self._draft_wire_row)

    @staticmethod
    def _draft_wire_row(record: DraftReadRecord) -> dict[str, object]:
        return {
            "message_state": "draft",
            "message_key": draft_message_key(record),
            "dialog_id": record.dialog_id,
            "draft_scope": {
                "dialog_id": record.dialog_id,
                "topic_id": record.topic_id,
                "subdialog_peer_id": record.subdialog_peer_id,
            },
            "draft_status": record.state,
            "text": record.text,
            "entities": list(record.entities),
            "reply_to": record.reply_to,
            "media": record.media,
            "suggested_post": record.suggested_post,
            "rich_message": record.rich_message,
            "effect_id": record.effect_id,
            "no_webpage": record.no_webpage,
            "invert_media": record.invert_media,
            "composition_complete": record.composition_complete,
            "observation_source": record.source_kind,
            "observed_at": record.source_observed_at,
            "draft_updated_at": record.observation_completed_at,
            "projection_revision": record.projection_revision,
            "normalization_version": record.normalization_version,
            "visibility": "author_only",
            "unpublished": True,
            "published": False,
            "unseen": True,
        }

    def _list_messages_local_state_result(  # noqa: PLR0913, PLR0917
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
        direction: str,
        status: str | None,
        anchor_msg_id: int | None = None,
        anchor_sent_at: int | None = None,
        all_navigation: NavigationToken | None = None,
    ) -> dict:
        db_request = self._local_state_db_request(dialog_id, request, direction, anchor_msg_id, anchor_sent_at)
        if request.message_state == "draft":
            return cast(dict[str, object], self._list_draft_messages_from_db(db_request, navigation=request.navigation))
        if request.message_state == "scheduled":
            result = self._list_scheduled_messages_from_db(db_request)
            return self._scheduled_local_state_result(
                dialog_id, self._bound_history_result(cast(dict[str, object], result), db_request, "scheduled")
            )
        all_request = _AllLocalStateRequest(
            dialog_id,
            request,
            direction,
            status,
            db_request,
            all_navigation,
        )
        return self._all_local_state_result(all_request)

    def _local_state_db_request(
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
        direction: str,
        anchor_msg_id: int | None,
        anchor_sent_at: int | None,
    ) -> _ListMessagesDbRequest:
        return _ListMessagesDbRequest(
            dialog_id=dialog_id,
            limit=request.limit + 1 if request.message_state == "all" else request.limit,
            self_id=self._deps.self_id,
            direction=direction,
            direction_enum=HistoryDirection.OLDEST if direction == "oldest" else HistoryDirection.NEWEST,
            anchor_msg_id=anchor_msg_id,
            anchor_sent_at=anchor_sent_at,
            sender_id=request.sender_id,
            sender_name=request.sender_name,
            topic_id=request.topic_id,
            unread_after_id=request.unread_after_id if request.message_state == "all" else None,
            since_utc=request.since_utc,
            until_utc=request.until_utc,
        )

    def _scheduled_local_state_result(self, dialog_id: int, scheduled_result: dict) -> dict:
        with timing_phase("local_projection"):
            result = self._attach_dialog_identity(scheduled_result, dialog_id)
        with timing_phase("response_shape"):
            result["data"]["read_state"] = None
        return result

    def _all_local_state_result(self, all_request: _AllLocalStateRequest) -> dict:
        navigation = all_request.navigation
        sent_request = dataclasses.replace(
            all_request.db_request,
            anchor_msg_id=navigation.value if navigation is not None else None,
            anchor_sent_at=navigation.sent_at if navigation is not None else None,
        )
        sent_rows = self._all_sent_rows(sent_request)
        # Telegram read cursors only describe published incoming history.
        # Scheduled and draft projections are author-only state and cannot be
        # truthfully classified as unread, so do not query or validate either
        # mutable projection for this sent-only page.
        if all_request.request.unread:
            state = _AllLocalState(
                all_request,
                sent_rows,
                [],
                [],
                None,
                self._all_local_metadata(all_request.dialog_id, all_request.status),
            )
            return self._all_local_response(state)

        scheduled_request = dataclasses.replace(
            all_request.db_request,
            anchor_msg_id=navigation.scheduled_message_id if navigation is not None else None,
            anchor_sent_at=navigation.scheduled_sent_at if navigation is not None else None,
            unread_after_id=None,
        )
        draft_result = self._list_draft_messages_from_db(
            all_request.db_request, navigation=all_request.request.navigation
        )
        if draft_result["ok"] is False:
            return cast(dict[str, object], draft_result)
        scheduled_result = self._list_scheduled_messages_from_db(scheduled_request)
        if scheduled_result.get("ok"):
            scheduled_data = cast(_ScheduledPageSuccess, scheduled_result)["data"]
            scheduled_rows = scheduled_data["messages"]
            scheduled_coverage = scheduled_data["account_coverage"]
        else:
            scheduled_rows = []
            scheduled_coverage = {"state": "unknown", "reason": scheduled_result.get("error")}
        draft_rows = draft_result["data"]["messages"]
        state = _AllLocalState(
            all_request,
            sent_rows,
            scheduled_rows,
            draft_rows,
            draft_result,
            self._all_local_metadata(all_request.dialog_id, all_request.status),
            scheduled_coverage,
        )
        return self._all_local_response(state)

    def _all_sent_rows(self, db_request: _ListMessagesDbRequest) -> list[dict[str, object]]:
        sent_result = self._list_messages_from_db(db_request)
        return [{**row, "message_state": "sent"} for row in sent_result["data"]["messages"]]

    def _all_local_metadata(
        self, dialog_id: int, status: str | None
    ) -> tuple[str, ReadState | None, dict[str, object]]:
        with timing_phase("local_projection"):
            identity = read_dialog_identities(self._conn, [dialog_id])[dialog_id]
            dialog_type = identity.dialog_type.value
            read_state = _read_state_for_dialog(self._conn, dialog_id, dialog_type)
            access_metadata: dict[str, object] = dict(
                _build_access_metadata(self._conn, dialog_id, status or "not_synced")
            )
            access_metadata["dialog_name"] = identity.display_name
            access_metadata["dialog_name_source"] = identity.display_name_source
        return dialog_type, read_state, access_metadata

    def _all_projection_absence_known(self, state: _AllLocalState) -> bool:
        scheduled = self._scheduled_dialog_coverage(state.request.dialog_id)
        draft = state.draft_result["data"]["draft_coverage"] if state.draft_result is not None else {}
        return (
            isinstance(state.scheduled_coverage, dict)
            and state.scheduled_coverage.get("state") in {"complete", "partial"}
            and scheduled.get("state") == "complete"
            and scheduled.get("baseline_observed_at") is not None
            and draft.get("presence") == "absent"
            and draft.get("freshness") == "current"
        )

    def _all_selection_state(
        self, state: _AllLocalState, page: list[dict[str, object]], coverage: LocalHistoryCoverage
    ) -> str:
        request = state.request.request
        selection = coverage.selection_state(
            present=bool(page),
            attribution_complete=request.topic_id is None and request.sender_name is None and request.sender_id is None,
            since_utc=request.since_utc,
            until_utc=request.until_utc,
            paginated=state.request.navigation is not None,
        )
        if selection == "known_empty" and not request.unread and not self._all_projection_absence_known(state):
            return "unknown"
        return selection

    def _all_local_response(self, state: _AllLocalState) -> dict:
        dialog_type, read_state, access_metadata = state.metadata
        request = state.request.request
        with timing_phase("response_shape"):
            combined = self._combined_local_rows(
                state.sent_rows, state.scheduled_rows, state.draft_rows, state.request.direction
            )
            draft_result = state.draft_result
            has_more = len(combined) > request.limit or (
                draft_result is not None and draft_result["data"]["next_navigation"] is not None
            )
            page = combined[: request.limit]
            page, budget_truncated = self._bound_scheduled_queue_rows(page)
            has_more = has_more or budget_truncated
            history_coverage = local_history_coverage(
                state.request.status,
                cast(int | None, access_metadata.get("last_synced_at")),
                bool(access_metadata["history_depth_complete"]),
            )
            selection_state = self._all_selection_state(state, page, history_coverage)
            next_nav = self._all_next_navigation(
                page,
                has_more,
                state.request,
                draft_result["data"]["draft_fingerprint"] if draft_result is not None else None,
            )
            topic_metadata: dict[str, object] = {}
            if request.topic_id is not None:
                with timing_phase("local_projection"):
                    receipt = read_topic_attribution_receipt(self._conn, state.request.dialog_id)
                topic_metadata = {
                    "topic_attribution": receipt,
                    "selection_state": _topic_selection_state(
                        topic_id=request.topic_id,
                        messages=page,
                        status=state.request.status,
                        receipt=receipt,
                    ),
                }
            projection_metadata: dict[str, object] = {}
            if draft_result is not None:
                projection_metadata = {
                    "draft_coverage": draft_result["data"]["draft_coverage"],
                    "truncation": draft_result["data"]["truncation"],
                }
            if budget_truncated:
                projection_metadata["truncation"] = {
                    "is_truncated": True,
                    "shown_count": len(page),
                    "hidden_count": min(len(combined), request.limit) - len(page),
                    "reason": "response_budget",
                }
            return {
                "ok": True,
                "data": {
                    "messages": page,
                    "source": "sync_db" if request.unread else "sync_db+scheduled_messages+draft_current",
                    "next_navigation": next_nav,
                    "message_state": "all",
                    "selection_state": selection_state,
                    "interval_coverage": history_coverage.interval_coverage(request.until_utc),
                    "dialog_type": dialog_type,
                    "read_state": read_state,
                    **projection_metadata,
                    "scheduled_coverage": state.scheduled_coverage,
                    "dialog_scheduled_coverage": self._scheduled_dialog_coverage(state.request.dialog_id),
                    **topic_metadata,
                    **access_metadata,
                },
            }

    @staticmethod
    def _combined_local_rows(
        sent_rows: list[dict[str, object]],
        scheduled_rows: list[dict[str, object]],
        draft_rows: list[dict[str, object]],
        direction: str,
    ) -> list[dict[str, object]]:
        combined = [*sent_rows, *scheduled_rows, *draft_rows]
        combined.sort(
            key=ReadingService._all_row_sort_key,
            reverse=direction != "oldest",
        )
        return combined

    @staticmethod
    def _all_row_sort_key(row: dict[str, object]) -> tuple[int, int, int, int | str, int]:
        state = str(row.get("message_state"))
        state_order = {"sent": 0, "scheduled": 1, "unknown_missing": 1, "draft": 2}
        timestamp_value = row.get("sent_at")
        if state == "draft":
            timestamp_value = row.get("draft_updated_at")
        has_time = 0 if timestamp_value is None else 1
        timestamp = _object_to_int(timestamp_value or 0)
        if state == "draft":
            return (has_time, timestamp, 1, str(row.get("message_key") or ""), state_order["draft"])
        return (
            has_time,
            timestamp,
            0,
            _object_to_int(row.get("message_id")),
            state_order.get(state, 3),
        )

    @staticmethod
    def _all_next_navigation(
        page: list[dict[str, object]],
        has_more: bool,
        all_request: _AllLocalStateRequest,
        draft_fingerprint: str | None,
    ) -> str | None:
        if not has_more or not page:
            return None
        position = _AllNavigationPosition.from_navigation(all_request.navigation)
        for row in page:
            position.advance(row)
        return encode_history_navigation(
            position.sent_message_id,
            all_request.dialog_id,
            topic_id=all_request.request.topic_id,
            direction=(HistoryDirection.OLDEST if all_request.direction == "oldest" else HistoryDirection.NEWEST),
            sent_at=position.sent_at,
            message_state="all",
            unread=all_request.request.unread,
            since_utc=all_request.request.since_utc,
            until_utc=all_request.request.until_utc,
            draft_key=position.draft_key,
            draft_fingerprint=draft_fingerprint,
            scheduled_message_id=position.scheduled_message_id,
            scheduled_sent_at=position.scheduled_sent_at,
        )

    @staticmethod
    def _history_navigation_sent_at(navigation: str | None) -> int | None:
        if navigation in (None, "newest", "oldest"):
            return None
        return decode_navigation_token(navigation).sent_at

    def _local_history_anchor_sent_at(
        self,
        dialog_id: int,
        anchor_msg_id: int | None,
        navigation: str | None,
    ) -> int | None:
        sent_at = self._history_navigation_sent_at(navigation)
        if sent_at is not None or anchor_msg_id is None:
            return sent_at
        return message_sent_at(self._conn, dialog_id, anchor_msg_id)

    def _list_messages_non_sent(
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
        direction: str,
    ) -> dict:
        _set_timing_route("local_non_sent_state")
        if request.message_state == "scheduled":
            return self._scheduled_local_state_result(
                dialog_id,
                cast(
                    dict[str, object],
                    self._list_scheduled_messages_from_db(
                        self._local_state_db_request(dialog_id, request, direction, None, None)
                    ),
                ),
            )
        with timing_phase("local_projection"):
            row = _fetchone_row(self._conn.execute(_SELECT_SYNC_STATUS_SQL, (dialog_id,)))
        status = _status_from_row(row)
        if request.context_message_id is not None:
            return {
                "ok": False,
                "error": f"{request.message_state}_context_unsupported",
                "message": (
                    f'message_state="{request.message_state}" does not support sent-history context windows. '
                    'Action: retry with message_state="sent".'
                ),
            }
        nav_result = self._decode_request_history_navigation(dialog_id, request, direction)
        if isinstance(nav_result, dict):
            return nav_result
        anchor_msg_id, direction = nav_result
        all_navigation = self._decode_all_history_navigation(request)
        if isinstance(all_navigation, dict):
            return all_navigation
        anchor_sent_at = None if all_navigation is None else all_navigation.sent_at
        if request.message_state == "all" and request.unread:
            unread_position = self._resolve_unread_position(dialog_id, request.unread_after_id)
            if isinstance(unread_position, _ReadPositionPending):
                return unread_position.response()
            request = dataclasses.replace(request, unread_after_id=unread_position.value)
        return self._list_messages_local_state_result(
            dialog_id,
            request,
            direction,
            status,
            anchor_msg_id,
            anchor_sent_at,
            all_navigation,
        )

    @staticmethod
    def _decode_all_history_navigation(request: _ListMessagesRequest) -> NavigationToken | dict | None:
        all_navigation: NavigationToken | None = None
        if request.message_state == "all" and request.navigation not in (None, "newest", "oldest"):
            navigation = request.navigation
            assert navigation is not None
            try:
                all_navigation = decode_navigation_token(navigation)
            except ValueError as exc:
                return {"ok": False, "error": "invalid_navigation", "message": str(exc)}
        return all_navigation

    def _list_messages_for_state(
        self,
        dialog_id: int,
        request: _ListMessagesRequest,
        direction: str,
    ) -> dict:
        if request.message_state not in {"sent", "scheduled", "draft", "all"}:
            return {
                "ok": False,
                "error": "invalid_message_state",
                "message": "message_state must be sent, scheduled, draft, or all",
            }
        if request.unread and request.message_state in {"scheduled", "draft"}:
            return {
                "ok": False,
                "error": "unread_state_unsupported",
                "message": (
                    f'message_state="{request.message_state}" has no unread semantics. '
                    'Action: retry with message_state="sent" or message_state="all".'
                ),
            }
        if request.message_state != "sent":
            return self._list_messages_non_sent(dialog_id, request, direction)

        if request.context_message_id is not None:
            return self._list_messages_context_result(dialog_id, request)
        return self._list_messages_history_result(dialog_id, request, direction)

    @staticmethod
    def decode_list_messages(req: dict[str, object]) -> tuple[_ListMessagesRequest, DialogSelector | None] | dict:
        try:
            request = ReadingService._parse_list_messages_request(req)
            selector = (
                None
                if request.read_scope == "all_dialogs"
                else required_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog"))
            )
        except ValueError as exc:
            return _read_request_error_response(exc)
        return request, selector

    async def _resolve_sender(self, name: str) -> SenderResolution:
        path = self._deps.sync_db_path
        if path is not None:
            return await asyncio.to_thread(resolve_sender_from_reader, path, self._deps.self_id, name)
        return resolve_sender(self._conn, self._deps.self_id, name)

    def _list_messages_validation_error(self, request: _ListMessagesRequest) -> dict | None:
        if request.read_scope not in {"dialog", "all_dialogs"}:
            return {"ok": False, "error": "invalid_read_scope", "message": "read_scope must be dialog or all_dialogs"}
        if request.read_scope == "all_dialogs":
            if request.message_state != "scheduled" or request.all_dialogs_has_selector or request.unread:
                return self._list_all_dialogs_scheduled(request)
            return None
        return self._scheduled_list_filter_error(request) or request.context_filter_error()

    async def _list_messages(self, request: _ListMessagesRequest, selector: DialogSelector | None) -> dict:
        """Return retained messages from sync.db without acquiring Telegram facts."""
        validation_error = self._list_messages_validation_error(request)
        if validation_error is not None:
            return validation_error
        if request.sender_name is not None and request.sender_id is None:
            sender = await self._resolve_sender(request.sender_name)
            if sender.sender_id is None:
                return {
                    "ok": False,
                    "error": "ambiguous_sender" if sender.candidate_ids else "sender_not_found",
                    "message": "Sender is ambiguous in the local directory."
                    if sender.candidate_ids
                    else "Sender is not in the local directory.",
                    "candidate_ids": list(sender.candidate_ids),
                    "required_action": "Retry with a numeric sender ID.",
                }
            request = dataclasses.replace(request, sender_id=sender.sender_id, sender_name=None)
        if request.read_scope == "all_dialogs":
            return await self._read_off_loop(lambda service: service._list_all_dialogs_scheduled(request))
        assert selector is not None
        with timing_phase("resolution"):
            resolved = await self._deps.resolve_dialog_id(selector)
        if isinstance(resolved, dict):
            return resolved
        return await self._read_off_loop(lambda service: service._list_messages_resolved(request, resolved))

    def _list_all_dialogs_scheduled(self, request: _ListMessagesRequest) -> dict:
        if request.message_state != "scheduled":
            return {
                "ok": False,
                "error": "invalid_read_scope",
                "message": 'read_scope="all_dialogs" is available only with message_state="scheduled".',
            }
        if request.all_dialogs_has_selector or request.unread:
            return {
                "ok": False,
                "error": "invalid_read_scope",
                "message": "All-dialog scheduled reads cannot include a dialog selector, topic, anchor, or unread filter.",
            }
        direction = request.direction if request.direction in {"newest", "oldest"} else "newest"
        return self._list_scheduled_queue(
            request,
            dialog_id=None,
            read_scope="all_dialogs",
            direction=direction,
        )

    @staticmethod
    def _scheduled_list_filter_error(request: _ListMessagesRequest) -> dict | None:
        if request.message_state == "scheduled" and request.unread:
            return {
                "ok": False,
                "error": "unread_state_unsupported",
                "message": 'message_state="scheduled" has no unread semantics. Action: retry with message_state="sent" or message_state="all".',
            }
        if request.message_state == "scheduled" and request.context_message_id is not None:
            return {
                "ok": False,
                "error": "scheduled_context_unsupported",
                "message": 'message_state="scheduled" does not support sent-history context windows. Action: retry with message_state="sent".',
            }
        return None

    def _list_messages_resolved(self, request: _ListMessagesRequest, dialog_id: int) -> dict:
        direction = request.direction
        if direction not in ("newest", "oldest"):
            direction = "newest"

        if not dialog_id:
            return {
                "ok": False,
                "error": "missing_dialog",
                "message": "Either dialog_id or dialog name is required",
            }
        if request.message_state == "scheduled":
            result = self._list_scheduled_queue(
                request,
                dialog_id=dialog_id,
                read_scope="dialog",
                direction=direction,
            )
        else:
            result = self._list_messages_for_state(dialog_id, request, direction)
        with timing_phase("response_shape"):
            return self._project_read_result(
                result, _ReadProjectionContext(getattr(dialog_id, "coverage", None), dialog_id)
            )

    def _search_messages_scoped_for_state(
        self,
        request: _SearchMessagesRequest,
        stemmed: str,
        resolved: int,
    ) -> dict:
        directory_coverage = getattr(resolved, "coverage", None)
        request = dataclasses.replace(request, dialog_id=resolved)
        navigation_result = self._bind_search_navigation(request, resolved)
        if isinstance(navigation_result, dict):
            return dict(navigation_result)
        request = navigation_result
        if request.message_state == "scheduled":
            return self._project_read_result(
                cast(dict[str, object], self._search_scheduled_messages(request)),
                _ReadProjectionContext(directory_coverage),
            )
        if request.message_state == "all":
            sent_result = self._search_messages_scoped_result(
                dataclasses.replace(request, offset=0, limit=request.offset + request.limit),
                stemmed,
            )
            return self._project_read_result(
                cast(
                    dict[str, object],
                    self._merge_search_results(
                        sent_result,
                        self._scheduled_search_for_mixed(
                            dataclasses.replace(request, offset=0, limit=request.offset + request.limit)
                        ),
                        request,
                    ),
                ),
                _ReadProjectionContext(directory_coverage),
            )
        return self._project_read_result(
            cast(dict[str, object], self._search_messages_scoped_result(request, stemmed)),
            _ReadProjectionContext(directory_coverage),
        )

    @staticmethod
    def _project_read_result(
        result: dict,
        context: _ReadProjectionContext,
    ) -> dict:
        """Carry selector coverage alongside successful local read results."""
        if not result.get("ok"):
            return result
        data = result.get("data")
        if isinstance(data, dict) and context.dialog_id is not None:
            data["dialog_id"] = context.dialog_id
        if context.coverage is not None:
            if isinstance(data, dict):
                data["directory_coverage"] = context.coverage.to_wire()
            else:
                result["directory_coverage"] = context.coverage.to_wire()
        return result

    def _search_messages_for_state(
        self,
        request: _SearchMessagesRequest,
        stemmed: str,
        resolved: int | None,
    ) -> dict:
        global_mode = resolved is None
        if global_mode:
            navigation_result = self._bind_search_navigation(request, 0)
            if isinstance(navigation_result, dict):
                return dict(navigation_result)
            request = navigation_result
        if global_mode and request.message_state == "scheduled":
            return cast(dict[str, object], self._search_scheduled_messages(request))
        if global_mode and request.message_state == "all":
            return cast(
                dict[str, object],
                self._merge_search_results(
                    self._search_messages_global_result(
                        dataclasses.replace(request, offset=0, limit=request.offset + request.limit),
                        stemmed,
                    ),
                    self._scheduled_search_for_mixed(
                        dataclasses.replace(request, offset=0, limit=request.offset + request.limit)
                    ),
                    request,
                ),
            )
        if not global_mode:
            assert resolved is not None
            return self._search_messages_scoped_for_state(request, stemmed, resolved)
        return cast(dict[str, object], self._search_messages_global_result(request, stemmed))

    @staticmethod
    def _bind_search_navigation(
        request: _SearchMessagesRequest,
        dialog_id: int,
    ) -> _SearchMessagesRequest | _SearchNavigationError:
        """Validate a search cursor after its dialog scope has been resolved."""
        if request.navigation is None:
            return request
        try:
            navigation = decode_navigation_token(request.navigation)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_navigation", "message": str(exc)}

        error_message = ReadingService._search_navigation_context_error(navigation, request, dialog_id)
        if error_message is not None:
            return {"ok": False, "error": "invalid_navigation", "message": error_message}
        offset = navigation.value
        if offset is None:
            return {
                "ok": False,
                "error": "invalid_navigation",
                "message": "Search navigation token is missing its offset.",
            }
        return dataclasses.replace(request, offset=offset)

    @staticmethod
    def _search_navigation_context_error(
        navigation: NavigationToken,
        request: _SearchMessagesRequest,
        dialog_id: int,
    ) -> str | None:
        if navigation.kind != "search":
            return f"Navigation token is for {navigation.kind}, not search"
        if navigation.query != request.query:
            return "Navigation token belongs to a different search query"
        if navigation.message_state != request.message_state:
            return (
                f"Navigation token belongs to message_state {navigation.message_state!r}, not {request.message_state!r}"
            )
        if navigation.dialog_id != dialog_id:
            return f"Navigation token belongs to dialog {navigation.dialog_id}, not {dialog_id}"
        if navigation.since_utc != request.since_utc or navigation.until_utc != request.until_utc:
            return "Navigation token belongs to a different time range"
        return None

    @staticmethod
    def decode_search_messages(req: dict[str, object]) -> tuple[_SearchMessagesRequest, DialogSelector | None] | dict:
        try:
            navigation = _read_string_argument(req, "navigation")
            message_state = _read_string_argument(req, "message_state", "sent")
            query = req.get("query", "")
            if not isinstance(query, str):
                raise _InvalidReadArgumentError("query must be a string")
            selector = optional_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog"))
            since_utc, until_utc = read_time_bounds(
                _read_string_argument(req, "since_utc"), _read_string_argument(req, "until_utc")
            )
            request = _SearchMessagesRequest(
                dialog_id=_read_optional_int_argument(req, "dialog_id") or 0,
                dialog=_read_string_argument(req, "dialog"),
                query=query,
                limit=_clamp(_read_int_argument(req, "limit", 20), 1, 200),
                offset=max(0, _read_int_argument(req, "offset", 0)),
                navigation=navigation,
                message_state=message_state if message_state is not None else "",
                since_utc=since_utc,
                until_utc=until_utc,
            )
        except ValueError as exc:
            return _read_request_error_response(exc)
        return request, selector

    async def _search_messages(self, request: _SearchMessagesRequest, selector: DialogSelector | None) -> dict:
        """FTS5 stemmed full-text search against messages_fts."""
        stemmed = stem_query(request.query)
        if not stemmed:
            return {
                "ok": False,
                "error": "invalid_query",
                "message": (
                    "query must contain at least one Cyrillic or Latin letter or ASCII digit. "
                    "Action: pass a searchable query, or use list_messages."
                ),
            }
        if request.message_state not in {"sent", "scheduled", "all"}:
            return {
                "ok": False,
                "error": "invalid_message_state",
                "message": "message_state must be sent, scheduled, or all",
            }
        resolved = None if selector is None else await self._deps.resolve_dialog_id(selector)
        if isinstance(resolved, dict):
            return resolved
        return await self._read_off_loop(lambda service: service._search_resolved_messages(request, stemmed, resolved))

    def _search_resolved_messages(self, request: _SearchMessagesRequest, stemmed: str, resolved: int | None) -> dict:
        try:
            result = self._search_messages_for_state(request, stemmed, resolved)
        except _LocalSearchIndexUnavailableError:
            return {
                "ok": False,
                "error": "local_search_index_unavailable",
                "message": "The local message search index could not be queried.",
                "required_action": "Use list_messages to read retained local messages.",
            }
        if resolved is None:
            result = self._project_read_result(
                result, _ReadProjectionContext(read_dialog_directory_coverage(self._conn))
            )
        return result

    @staticmethod
    def decode_inbox(req: dict[str, object]) -> InboxRequest | _InboxError:
        if "scope" in req:
            return {
                "ok": False,
                "error": "invalid_input",
                "message": "scope is not supported by get_inbox; use get_unread_summary for an overview",
            }
        try:
            include_dialog_types = ReadingService._parse_dialog_type_allowlist(req.get("include_dialog_types"))
            since_utc = _parse_request_boundary(req, "since_utc")
        except ValueError as exc:
            return {"ok": False, "error": "invalid_input", "message": str(exc)}
        return InboxRequest(
            limit=_clamp(_coerce_int(req.get("limit", 40), 40), 1, 100),
            page=_clamp(_coerce_int(req.get("page", 1), 1), 1, 2_147_483_647),
            group_size_threshold=_coerce_int(req.get("group_size_threshold", 100), 100),
            include_dialog_types=include_dialog_types,
            since_utc=since_utc,
            dialogs_per_page=_clamp(_coerce_int(req.get("dialogs_per_page", 20), 20), 1, 20),
            messages_per_dialog=_clamp(_coerce_int(req.get("messages_per_dialog", 5), 5), 1, 20),
        )

    @staticmethod
    def decode_unread_summary(req: dict[str, object]) -> UnreadSummaryRequest | dict[str, object]:
        raw_limit = req.get("limit", 50)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            return {"ok": False, "error": "invalid_input", "message": "limit must be an integer"}
        return UnreadSummaryRequest(limit=_clamp(raw_limit, 1, 200))

    async def list_unread_messages(self, req: InboxRequest) -> _InboxResult:
        """Return prioritized unread messages across dialogs from sync.db."""
        timing = current_timing()
        if timing is not None:
            timing.set_route("local_inbox")
        with timing_phase("local_projection"):
            db_path = self._deps.sync_db_path
            if db_path is not None:
                return await asyncio.to_thread(self._list_unread_messages_from_reader, db_path, req, time.monotonic())
            return self._list_unread_messages_sync(self._conn, req)

    def _list_unread_messages_from_reader(self, db_path: Path, req: InboxRequest, submitted_at: float) -> _InboxResult:
        timing = current_timing()
        if timing is not None:
            timing.add_nested_phase("local_projection", "executor_queue", (time.monotonic() - submitted_at) * 1000)
        with timing.nested_phase("local_projection", "reader_open") if timing is not None else nullcontext():
            conn = open_sync_db_reader(db_path)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            return self._list_unread_messages_sync(conn, req)
        finally:
            conn.close()

    def _list_unread_messages_sync(self, conn: sqlite3.Connection, req: InboxRequest) -> _InboxResult:
        limit = req.limit
        page = req.page
        group_size_threshold = req.group_size_threshold
        include_dialog_types = req.include_dialog_types
        since_utc = req.since_utc
        with timing_phase("dialog_selection", parent="local_projection"):
            entries, counts = self._collect_unread_dialogs(
                group_size_threshold, since_utc, include_dialog_types, conn=conn
            )
            self._rank_unread_entries(entries)
            page_data = self._paginate_unread_entries(entries, counts, page, req.dialogs_per_page)
        with timing_phase("message_projection", parent="local_projection"):
            groups = self._fetch_unread_groups(
                conn,
                page_data.entries,
                allocate_message_budget_round_robin(
                    dict(page_data.counts),
                    limit,
                    tiers={entry.chat_id: entry.tier for entry in page_data.entries},
                    max_per_chat=req.messages_per_dialog,
                ),
                since_utc,
            )
        with timing_phase("pending_read_positions", parent="local_projection"):
            pending_row = cast(tuple[object] | None, conn.execute(_COUNT_READ_POSITION_PENDING_SQL).fetchone())
            pending_count = int(cast(int | str, pending_row[0])) if pending_row else 0
            pending_ids = [
                int(cast(int | str, row[0]))
                for row in cast(list[tuple[object]], conn.execute(_READ_POSITION_PENDING_IDENTITIES_SQL).fetchall())
            ]
            pending_identities = read_dialog_identities(conn, pending_ids)
            pending_entities: list[dict[str, object]] = [
                {
                    "dialog_id": dialog_id,
                    "display_name": pending_identities[dialog_id].display_name,
                    "username": pending_identities[dialog_id].username,
                    "display_name_source": pending_identities[dialog_id].display_name_source,
                    "name_unavailable_reason": pending_identities[dialog_id].name_unavailable_reason,
                }
                for dialog_id in pending_ids
            ]
        return {
            "ok": True,
            "data": {
                "groups": groups,
                "page": page,
                "page_size": page_data.page_size,
                "total_dialog_count": page_data.total_dialog_count,
                "remaining_dialog_count": page_data.remaining_dialog_count,
                "next_page": page_data.next_page,
                "total_message_count": sum(counts.values()),
                "page_message_count": sum(count for _, count in page_data.counts),
                "read_position_pending_count": pending_count,
                "read_position_pending_entities": pending_entities,
            },
        }

    @staticmethod
    def _paginate_unread_entries(
        entries: list[_UnreadEntry], counts: dict[int, int], page: int, page_size: int
    ) -> _UnreadPage:
        total_dialog_count = len(entries)
        page_start = (page - 1) * page_size
        page_entries = entries[page_start : page_start + page_size]
        page_counts = {int(entry.chat_id): counts[int(entry.chat_id)] for entry in page_entries}
        shown_dialog_count = len(page_entries)
        return _UnreadPage(
            entries=tuple(page_entries),
            counts=tuple(page_counts.items()),
            page_size=page_size,
            total_dialog_count=total_dialog_count,
            remaining_dialog_count=max(0, total_dialog_count - page_start - shown_dialog_count),
            next_page=page + 1 if page_start + shown_dialog_count < total_dialog_count else None,
        )

    @staticmethod
    def _parse_dialog_type_allowlist(raw: object) -> tuple[DialogType, ...] | None:
        if raw is None:
            return None
        if not isinstance(raw, list) or not raw:
            raise ValueError("include_dialog_types must be a non-empty list of canonical dialog types")
        parsed: list[DialogType] = []
        for value in raw:
            if isinstance(value, DialogType):
                dialog_type = value
            elif isinstance(value, str):
                try:
                    dialog_type = DialogType(value)
                except ValueError as exc:
                    raise ValueError(
                        f"include_dialog_types contains unsupported dialog type {value!r}; "
                        f"expected one of {[item.value for item in DialogType]}"
                    ) from exc
            else:
                raise ValueError("include_dialog_types must contain only canonical dialog type strings")
            if dialog_type not in parsed:
                parsed.append(dialog_type)
        return tuple(parsed)

    @staticmethod
    def _should_include_unread_dialog(
        category: str,
        participants_count: int | None,
        group_size_threshold: int,
        *,
        allow_channel: bool = False,
    ) -> bool:
        dialog_type = DialogType.parse(category)
        if dialog_type == DialogType.CHANNEL and not allow_channel:
            return False
        return not (
            dialog_type in (DialogType.SUPERGROUP, DialogType.GROUP, DialogType.FORUM)
            and participants_count is not None
            and participants_count > group_size_threshold
        )

    @staticmethod
    def _eligible_unread_dialogs(
        conn: sqlite3.Connection,
        group_size_threshold: int,
        include_dialog_types: tuple[DialogType, ...] | None,
    ) -> dict[int, DialogIdentity]:
        candidates = cast(
            list[tuple[int, int | None]],
            conn.execute(_COLLECT_UNREAD_DIALOG_CANDIDATES_SQL).fetchall(),
        )
        identities = read_dialog_identities(conn, [row[0] for row in candidates])
        return {
            dialog_id: identities[dialog_id]
            for dialog_id, participants_count in candidates
            if (include_dialog_types is None or identities[dialog_id].dialog_type in include_dialog_types)
            and ReadingService._should_include_unread_dialog(
                identities[dialog_id].dialog_type,
                participants_count,
                group_size_threshold,
                allow_channel=include_dialog_types is not None and DialogType.CHANNEL in include_dialog_types,
            )
        }

    def _collect_unread_dialogs(
        self,
        group_size_threshold: int,
        since_utc: int | None = None,
        include_dialog_types: tuple[DialogType, ...] | None = None,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[list[_UnreadEntry], dict[int, int]]:
        if conn is None:
            conn = self._conn
        identities = ReadingService._eligible_unread_dialogs(conn, group_size_threshold, include_dialog_types)
        if not identities:
            return [], {}
        rows = cast(
            list[tuple[int, int | None, int | None, object, int]],
            conn.execute(
                _COLLECT_UNREAD_DIALOGS_WITH_COUNTS_SQL,
                {
                    "dialog_ids": json.dumps(list(identities)),
                    "since_utc": since_utc,
                    "deleted_since_utc": int(time.time()) - self._deps.deleted_message_visibility_seconds,
                },
            ).fetchall(),
        )
        mention_counts = ReadingService._unread_mention_counts(conn, rows)
        entries: list[_UnreadEntry] = []
        counts: dict[int, int] = {}
        for row in rows:
            dialog_id_i = int(row[0])
            identity = identities[dialog_id_i]
            unread_count_i = int(row[4])
            if unread_count_i == 0:
                continue
            category = identity.dialog_type
            mention_count = mention_counts.get(dialog_id_i, 0)
            entries.append(
                _UnreadEntry(
                    chat_id=dialog_id_i,
                    display_name=identity.display_name,
                    username=identity.username,
                    display_name_source=identity.display_name_source,
                    name_unavailable_reason=identity.name_unavailable_reason,
                    dialog_type=category.value,
                    unread_count=unread_count_i,
                    unread_mentions_count=mention_count,
                    category=category,
                    date=row[2],
                    read_inbox_max_id=row[1],
                    tier=unread_chat_tier({"unread_mentions_count": mention_count, "category": category}),
                )
            )
            counts[dialog_id_i] = unread_count_i
        return entries, counts

    @staticmethod
    def _unread_mention_counts(conn: sqlite3.Connection, rows: Sequence[tuple[object, ...]]) -> dict[int, int]:
        if not rows:
            return {}
        dialog_ids = [int(cast(int | str, row[0])) for row in rows]
        placeholders = ",".join("?" for _ in dialog_ids)
        mention_rows = cast(
            list[tuple[object, object]],
            conn.execute(
                f"SELECT dialog_id, unread_mentions_count FROM dialogs WHERE dialog_id IN ({placeholders})",
                dialog_ids,
            ).fetchall(),
        )
        return {int(cast(int | str, dialog_id)): int(cast(int | str, count or 0)) for dialog_id, count in mention_rows}

    @staticmethod
    def _rank_unread_entries(entries: list[_UnreadEntry]) -> None:
        entries.sort(key=lambda entry: (entry.tier, -(entry.date or 0), entry.chat_id))

    def _fetch_unread_groups(
        self,
        conn: sqlite3.Connection,
        entries: tuple[_UnreadEntry, ...],
        allocation: dict[int, int],
        since_utc: int | None = None,
    ) -> list[_UnreadGroup]:
        groups: list[_UnreadGroup] = []
        for entry in entries:
            chat_id = int(entry.chat_id)
            budget = allocation.get(chat_id, 0)
            dialog_type = entry.dialog_type
            group: _UnreadGroup = {
                "dialog_id": chat_id,
                "display_name": entry.display_name,
                "username": entry.username,
                "display_name_source": entry.display_name_source,
                "name_unavailable_reason": entry.name_unavailable_reason,
                "tier": entry.tier,
                "category": entry.category,
                "unread_count": entry.unread_count,
                "unread_mentions_count": entry.unread_mentions_count,
                "dialog_type": dialog_type,
                "read_state": _read_state_for_dialog(conn, chat_id, dialog_type),
                "messages": [],
            }
            if budget:
                rows = cast(
                    list[Mapping[str, object]],
                    conn.execute(
                        _FETCH_UNREAD_MESSAGES_SQL,
                        {
                            "dialog_id": chat_id,
                            "after_msg_id": entry.read_inbox_max_id,
                            "limit": budget,
                            "self_id": self._deps.self_id,
                            "since_utc": since_utc,
                            "deleted_since_utc": int(time.time()) - self._deps.deleted_message_visibility_seconds,
                        },
                    ).fetchall(),
                )
                messages, freshness = self._enrich_unread_rows(conn, chat_id, rows)
                group["messages"] = [dataclasses.asdict(message) for message in reversed(messages)]
                if freshness is not None:
                    group["reaction_freshness"] = freshness.as_dict()
            groups.append(group)
        return groups

    @staticmethod
    def _enrich_unread_rows(
        conn: sqlite3.Connection, dialog_id: int, rows: list[Mapping[str, object]]
    ) -> tuple[list[ReadMessage], ReactionFreshness | None]:
        messages = [read_message_from_row(row) for row in rows]
        if not messages:
            return messages, None
        enriched = project_cached_message_facts(conn, dialog_id, messages)
        return enriched, cached_reaction_freshness(len(enriched))

    # Public facade methods keep daemon_api free of reading request types and internals.
    async def list_messages(self, request: _ListMessagesRequest, selector: DialogSelector | None) -> dict:
        return await self._list_messages(request, selector)

    async def search_messages(self, request: _SearchMessagesRequest, selector: DialogSelector | None) -> dict:
        return await self._search_messages(request, selector)

    async def list_dialogs(self, req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        with timing_phase("local_projection"):
            return await self._list_dialogs(req)

    async def get_unread_summary(self, req: UnreadSummaryRequest) -> dict:
        return await self._get_unread_summary(req)

    async def list_messages_context_window(self, *, dialog_id: int, anchor_message_id: int, context_size: int) -> dict:
        return await self._read_off_loop(
            lambda service: service._list_messages_context_window(
                dialog_id=dialog_id, anchor_message_id=anchor_message_id, context_size=context_size
            )
        )

    async def resolve_unread_position(self, dialog_id: int, unread_after_id: int | None) -> int | dict[str, str | bool]:
        """Expose the legacy daemon response shape for read-position lookup."""
        result = await self._read_off_loop(lambda service: service._resolve_unread_position(dialog_id, unread_after_id))
        if isinstance(result, _ReadPositionPending):
            return result.response()
        return result.value

    async def _list_dialogs(self, req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        """Return dialog list from the local dialogs snapshot.

        Production file-backed databases use a dedicated read-only connection in
        a worker thread. This keeps the combined ``mcp-telegram serve`` event
        loop responsive while the query performs SQLite aggregation. In-memory
        tests keep the direct connection path because there is no file to reopen.
        """
        db_path = self._deps.sync_db_path
        if db_path is not None:
            started = time.monotonic()
            timing = current_timing()
            if timing is not None:
                # Zero marks a started phase if cancellation precedes its completion.
                timing.add_nested_phase("local_projection", "executor_queue", 0)

            def read() -> dict:
                timing = current_timing()
                if timing is not None:
                    timing.add_nested_phase("local_projection", "executor_queue", (time.monotonic() - started) * 1000)
                return self._list_dialogs_from_reader(db_path, req)

            try:
                return await asyncio.to_thread(read)
            finally:
                elapsed_ms = (time.monotonic() - started) * 1000
                self._logger.debug("list_dialogs_sql_reader completed in %.3fms%s", elapsed_ms, self._deps.rid())
        return self._list_dialogs_sync(self._conn, req)

    async def _get_unread_summary(self, req: UnreadSummaryRequest) -> dict:
        """Return the bounded unread overview from the Dialog projection.

        This path deliberately does not inspect messages, read cursors, or
        Telegram. The persisted ``dialogs`` row is the source of truth for
        this overview, including unsynced and own-only rows; the lifecycle
        join only excludes access-lost rows.
        """
        db_path = self._deps.sync_db_path
        if db_path is not None:
            started = time.monotonic()
            try:
                return await asyncio.to_thread(self._get_unread_summary_from_reader, db_path, req)
            finally:
                elapsed_ms = (time.monotonic() - started) * 1000
                self._logger.info("get_unread_summary_sql_reader completed in %.3fms%s", elapsed_ms, self._deps.rid())
        return self._get_unread_summary_sync(self._conn, req)

    def _get_unread_summary_from_reader(self, db_path: Path, req: UnreadSummaryRequest) -> dict:
        conn = open_sync_db_reader(db_path)
        try:
            conn.row_factory = sqlite3.Row
            return self._get_unread_summary_sync(conn, req)
        finally:
            conn.close()

    @staticmethod
    def _get_unread_summary_sync(conn: sqlite3.Connection, req: UnreadSummaryRequest) -> dict:
        limit = req.limit
        began_transaction = not conn.in_transaction
        if began_transaction:
            conn.execute("BEGIN")
        try:
            rows = _fetchall_rows(conn.execute(_UNREAD_SUMMARY_SQL, {"limit": limit}))
            total_matching = _object_to_int(row_value(rows[0], "total_matching")) if rows else 0
            identities = read_dialog_identities(conn, [_object_to_int(row_value(row, "dialog_id")) for row in rows])

            dialogs: list[dict[str, object]] = []
            for row in rows:
                dialog_id = _object_to_int(row_value(row, "dialog_id"))
                identity = identities[dialog_id]
                unread_mark_raw = row_value(row, "unread_mark")
                dialogs.append(
                    {
                        "dialog_id": dialog_id,
                        "name": identity.display_name,
                        "username": identity.username,
                        "dialog_type": identity.dialog_type.value,
                        "display_name_source": identity.display_name_source,
                        "name_unavailable_reason": identity.name_unavailable_reason,
                        "unread_count": _object_to_int_or_none(row_value(row, "unread_count")),
                        "unread_mark": (None if unread_mark_raw is None else bool(_object_to_int(unread_mark_raw, 0))),
                        "unread_mentions_count": _object_to_int(row_value(row, "unread_mentions_count"), 0),
                        "unread_reactions_count": _object_to_int(row_value(row, "unread_reactions_count"), 0),
                        "archived": bool(_object_to_int(row_value(row, "archived"), 0)),
                        "last_message_at": _object_to_int_or_none(row_value(row, "last_message_at")),
                    }
                )

            def state_value(key: str) -> str | None:
                return read_daemon_state_value(conn, key)

            def state_int(key: str) -> int | None:
                return read_daemon_state_int(conn, key)

            observation = {
                "status": state_value("dialog_unread_sweep_status"),
                "completed_at": state_int("dialog_unread_sweep_completed_at"),
                "observed_count": state_int("dialog_unread_sweep_observed_count"),
                "visible_count": state_int("dialog_unread_sweep_last_visible_count"),
            }
            return {
                "ok": True,
                "data": {
                    "dialogs": dialogs,
                    "count": len(dialogs),
                    "total_matching": total_matching,
                    "truncated": total_matching > len(dialogs),
                    "source_observation": observation,
                },
            }
        finally:
            if began_transaction:
                conn.rollback()

    def _list_dialogs_from_reader(self, db_path: Path, req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        timing = current_timing()
        if timing is not None:
            timing.add_nested_phase("local_projection", "reader_open", 0)
        with timing_phase("reader_open", parent="local_projection"):
            conn = open_sync_db_reader(db_path)
        try:
            conn.row_factory = sqlite3.Row
            return self._list_dialogs_sync(conn, req)
        finally:
            conn.close()

    def _list_dialogs_page_transaction(
        self, conn: sqlite3.Connection, req: DirectoryRequest | DirectoryRejectedRequest
    ) -> dict:
        with read_snapshot(conn):
            return cast(dict[str, object], self._list_dialogs_page(conn, req))

    def _list_dialogs_page(
        self, conn: sqlite3.Connection, req: DirectoryRequest | DirectoryRejectedRequest
    ) -> _DialogPageSuccess | dict:
        account = req.context.account_id
        if type(account) is not int or account <= 0:
            return {
                "ok": False,
                "error": "account_unverified",
                "message": "Verified account unavailable.",
                "required_action": "Retry after account verification.",
            }
        owner = cast(
            tuple[object] | None,
            conn.execute("SELECT account_id FROM dialog_directory_state WHERE singleton=1").fetchone(),
        )
        if owner is None or owner[0] != account:
            return {
                "ok": False,
                "error": "account_unverified",
                "message": "Local account ownership is unavailable or changed.",
                "required_action": "Verify the account.",
            }
        if isinstance(req, DirectoryRejectedRequest):
            return req.error.response()
        request = req.selection
        error = self._list_dialogs_request_error(request)
        if error is not None:
            return error
        try:
            return self._build_dialogs_page(conn, req, request, account)
        except ValueError as exc:
            return {
                "ok": False,
                "error": "invalid_navigation",
                "message": str(exc),
                "required_action": "Restart navigation.",
            }

    @staticmethod
    def _directory_request_error(req: dict) -> dict | None:
        return (
            ReadingService._directory_selector_error(req)
            or ReadingService._directory_order_error(req)
            or ReadingService._directory_bounds_error(req)
            or ReadingService._directory_navigation_error(req)
            or ReadingService._directory_argument_error(req)
        )

    @staticmethod
    def _directory_argument_error(req: dict[str, object]) -> dict[str, object] | None:
        try:
            _validate_read_arguments(req, strings=("message_state", "scope"))
        except _InvalidReadArgumentError as exc:
            return {"ok": False, "error": "invalid_arguments", "message": str(exc)}
        return None

    @staticmethod
    def _directory_selector_error(req: dict) -> dict | None:
        valid = {item.value for item in DialogType}
        if req.get("dialog_type") is not None and (
            not isinstance(req["dialog_type"], str) or req["dialog_type"] not in valid
        ):
            return {"ok": False, "error": "invalid_input", "message": "Unknown dialog type."}
        for key in ("exclude_self", "exclude_archived", "ignore_pinned", "unread_only"):
            if key in req and type(req[key]) is not bool:
                return {"ok": False, "error": "invalid_input", "message": f"{key} must be a boolean."}
        if req.get("filter") is not None and not isinstance(req["filter"], str):
            return {"ok": False, "error": "invalid_input", "message": "filter must be a string."}
        return None

    @staticmethod
    def _directory_order_error(req: dict) -> dict | None:
        if req.get("order") is not None and req["order"] not in _TIME_DIRECTORY_ORDERS:
            return {"ok": False, "error": "invalid_input", "message": "Unknown directory order."}
        if req.get("last_message_direction") not in (None, "incoming", "outgoing"):
            return {
                "ok": False,
                "error": "invalid_input",
                "message": "last_message_direction must be incoming or outgoing.",
            }
        return None

    @staticmethod
    def _directory_bounds_error(req: dict) -> dict | None:
        error = ReadingService._directory_integer_error(req)
        if error is not None:
            return error
        if req.get("limit") is not None and not 1 <= req["limit"] <= _DIRECTORY_PAGE_LIMIT:
            return {"ok": False, "error": "invalid_input", "message": "limit must be between 1 and 500."}
        if any(ReadingService._directory_bounds_reversed(req, prefix) for prefix in ("last_message", "first_message")):
            return {"ok": False, "error": "invalid_input", "message": "Time bounds must not be reversed."}
        if req.get("folder_id") is not None and req["folder_id"] < 0:
            return {"ok": False, "error": "invalid_input", "message": "folder_id must be nonnegative."}
        return None

    @staticmethod
    def _directory_bounds_reversed(req: dict, prefix: str) -> bool:
        lower, upper = req.get(f"{prefix}_since_utc"), req.get(f"{prefix}_until_utc")
        return lower is not None and upper is not None and lower > upper

    @staticmethod
    def _directory_integer_error(req: dict) -> dict | None:
        for key in (
            "folder_id",
            "last_message_since_utc",
            "last_message_until_utc",
            "first_message_since_utc",
            "first_message_until_utc",
            "limit",
        ):
            if req.get(key) is not None and type(req[key]) is not int:
                return {"ok": False, "error": "invalid_input", "message": f"{key} must be an integer."}
        return None

    @staticmethod
    def _directory_navigation_error(req: dict) -> dict | None:
        navigation = req.get("navigation")
        if navigation is not None and (not isinstance(navigation, str) or not navigation):
            return {
                "ok": False,
                "error": "invalid_navigation",
                "message": "Invalid navigation.",
                "required_action": "Restart navigation.",
            }
        return None

    def _build_dialogs_page(
        self, conn: sqlite3.Connection, req: DirectoryRequest, request: _ListDialogsRequest, account: int
    ) -> _DialogPageSuccess:
        dialog_filter = self._prepare_list_dialogs_filter(request.filter_raw)
        fingerprint = self._directory_fingerprint(req, request, dialog_filter)
        rows, upper = self._directory_candidate_rows(conn, req, request, account, fingerprint)
        candidates = [cast(Mapping[str, object], row) for row in rows[:500]]
        directory_coverage = read_dialog_directory_coverage(conn).to_wire()
        scheduled_coverage = self._directory_account_coverage(conn, account, directory_coverage)
        selected, examined = self._directory_select_candidates(
            conn, req, request, account, dialog_filter, candidates, scheduled_coverage
        )
        has_more = examined is not None and (
            len(rows) > len(candidates) or examined[0] != _object_to_int(candidates[-1]["dialog_id"])
        )
        return self._finish_dialogs_page(
            conn,
            req,
            request,
            account,
            fingerprint,
            upper,
            examined,
            has_more,
            selected,
            scheduled_coverage,
            directory_coverage,
        )

    @staticmethod
    def _directory_fingerprint(
        req: DirectoryRequest, request: _ListDialogsRequest, dialog_filter: _ListDialogsFilter
    ) -> str:
        payload = [
            request.exclude_archived,
            request.ignore_pinned,
            dialog_filter.normalized,
            dialog_filter.raw_lower,
            request.message_state,
            request.scope,
            req.folder_id,
            req.dialog_type,
            req.exclude_self,
            req.last_message_since_utc,
            req.last_message_until_utc,
            req.first_message_since_utc,
            req.first_message_until_utc,
            req.last_message_direction,
            req.unread_only,
            ReadingService._directory_order(req),
        ]
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _directory_candidate_rows(
        conn: sqlite3.Connection, req: DirectoryRequest, request: _ListDialogsRequest, account: int, fingerprint: str
    ) -> tuple[list[object], int | None]:
        params: dict[str, object] = {
            "archived_filter": 0 if request.exclude_archived else None,
            "pinned_filter": 0 if request.ignore_pinned else None,
        }
        folder_id = req.folder_id
        folder_query = folder_id is not None and folder_id != 1
        if folder_query:
            params.update(account_id=account, folder_id=folder_id)
        upper, after = ReadingService._directory_page_bounds(conn, req, params, folder_query, (account, fingerprint))
        if upper is None:
            return [], None
        order = ReadingService._directory_order(req)
        after_id = after.last_dialog_id if after else None
        if order != "dialog_id_asc":
            page_sql = directory_time_page_sql(folder=folder_query, order=order, continuation=after is not None)
            return _fetchall_rows(
                conn.execute(
                    page_sql,
                    {
                        **params,
                        "after_id": after_id,
                        "after_time": after.last_message_at if after else None,
                        "upper_id": upper,
                    },
                )
            ), upper
        page_sql = _DIALOG_DIRECTORY_FIRST_PAGE_SQL if after is None else _DIALOG_DIRECTORY_PAGE_SQL
        return _fetchall_rows(
            conn.execute(
                page_sql,
                {**params, "after_id": after_id, "upper_id": upper},
            )
        ), upper

    @staticmethod
    def _directory_page_bounds(
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        params: dict,
        folder_query: bool,
        navigation_scope: tuple[int, str],
    ) -> tuple[int | None, DialogDirectoryNavigationToken | None]:
        account, fingerprint = navigation_scope
        navigation = req.navigation
        if navigation not in (None, "start"):
            cursor = decode_dialog_directory_navigation(navigation)
            if (
                cursor.account_id != account
                or cursor.fingerprint != fingerprint
                or cursor.order != ReadingService._directory_order(req)
            ):
                raise ValueError("Navigation token belongs to a different account or selection")
            return cursor.upper_dialog_id, cursor
        upper_sql = (
            "SELECT MAX(dialog_id) FROM (" + _FOLDER_DIALOG_ROWS_SQL + ")"
            if folder_query
            else _DIALOG_DIRECTORY_UPPER_SQL
        )
        result = cast(tuple[int | None], conn.execute(upper_sql, params).fetchone())
        return result[0], None

    @staticmethod
    def _directory_order(req: DirectoryRequest) -> str:
        return req.order or ("last_message_at_desc" if req.folder_id is not None else "dialog_id_asc")

    @staticmethod
    def _directory_order_column(req: DirectoryRequest) -> str:
        return (
            "first_message_at"
            if ReadingService._directory_order(req).startswith("first_message_at_")
            else "last_message_at"
        )

    def _directory_account_coverage(self, conn: sqlite3.Connection, account: int, directory: dict) -> dict[str, object]:
        result = self._scheduled_account_coverage(conn, account_id=account, directory_coverage=directory)
        if not isinstance(result, dict):
            return result[1]
        return {
            "state": "unknown",
            "account_id": account,
            "directory_generation": directory.get("publication_generation"),
            "reason": result.get("error"),
            "directory_coverage": directory,
        }

    def _directory_select_candidates(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        request: _ListDialogsRequest,
        account: int,
        dialog_filter: _ListDialogsFilter,
        candidates: list[Mapping[str, object]],
        scheduled_coverage: dict[str, object],
    ) -> tuple[list[_SelectedDialog], tuple[int, int | None] | None]:
        ids = [_object_to_int(row["dialog_id"]) for row in candidates]
        identities = read_dialog_identities(conn, ids)
        summaries = (
            scheduled_summary_by_dialog(conn, scheduled_now=int(time.time()), dialog_ids=ids)
            if request.message_state == "scheduled" and scheduled_coverage.get("state") != "unknown"
            else {}
        )
        draft_summaries = self._directory_draft_summaries(conn, account, ids, request.message_state)
        own = own_only_basis_by_dialog(conn, ids) if request.scope == "own_only" else {}
        folders = folders_by_dialog(conn, ids, account_id=account) if req.folder_id not in (None, 1) else {}
        archived = self._directory_archived_facts(conn, ids) if req.folder_id == 1 else {}
        selectable = self._select_list_dialog_rows(
            candidates, request, dialog_filter, summaries, own, identities, conn, {}
        )
        selected_by_id = {_object_to_int(item[0]["dialog_id"]): item for item in selectable}
        return self._directory_take_candidates(
            req, candidates, identities, folders, archived, account, selected_by_id, draft_summaries
        )

    @staticmethod
    def _directory_draft_summaries(
        conn: sqlite3.Connection, account: int | None, ids: Sequence[int], message_state: str
    ) -> Mapping[int, DialogDraftSummary]:
        """Select message_state="draft" by retained drafts; an unobserved account selects nothing."""
        if message_state != "draft":
            return {}
        return retained_draft_summaries(conn, account, ids)[1]

    @staticmethod
    def _directory_take_candidates(  # noqa: PLR0913, PLR0917
        req: DirectoryRequest,
        candidates: list[Mapping[str, object]],
        identities: Mapping[int, DialogIdentity],
        folders: Mapping[int, list[dict[str, object]]],
        archived: Mapping[int, bool | None],
        account: int,
        selected_by_id: dict[int, _SelectedDialog],
        draft_summaries: Mapping[int, DialogDraftSummary],
    ) -> tuple[list[_SelectedDialog], tuple[int, int | None] | None]:
        limit = req.limit or 100
        if type(limit) is not int or not 1 <= limit <= _DIRECTORY_PAGE_LIMIT:
            raise ValueError("Invalid page limit")
        selected: list[_SelectedDialog] = []
        examined = None
        for row in candidates:
            dialog_id = _object_to_int(row["dialog_id"])
            examined = (dialog_id, _object_to_int_or_none(row[ReadingService._directory_order_column(req)]))
            item = selected_by_id.get(dialog_id)
            if item is None or not ReadingService._directory_page_matches(
                req, row, identities[dialog_id], folders, archived, account, draft_summaries
            ):
                continue
            selected.append(item)
            if len(selected) == limit:
                break
        return selected, examined

    @staticmethod
    def _directory_archived_facts(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, bool | None]:
        if not ids:
            return {}
        rows = cast(
            list[tuple[int, object]],
            conn.execute(
                "SELECT d.dialog_id, COALESCE(f.archived,d.archived) FROM dialogs d LEFT JOIN dialog_directory_facts f USING(dialog_id) WHERE d.dialog_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))",
                (json.dumps(ids),),
            ).fetchall(),
        )
        return {int(row[0]): None if row[1] is None else bool(row[1]) for row in rows}

    @staticmethod
    def _directory_page_matches(  # noqa: PLR0913, PLR0917
        req: DirectoryRequest,
        row: Mapping[str, object],
        identity: DialogIdentity,
        folders: Mapping[int, list[dict[str, object]]],
        archived: Mapping[int, bool | None],
        account: int,
        draft_summaries: Mapping[int, DialogDraftSummary],
    ) -> bool:
        dialog_id = _object_to_int(row["dialog_id"])
        if req.dialog_type is not None and identity.dialog_type.value != req.dialog_type:
            return False
        if req.exclude_self and dialog_id == account:
            return False
        if not ReadingService._directory_time_matches(req, row):
            return False
        if not ReadingService._directory_state_matches(req, row, dialog_id, draft_summaries):
            return False
        return ReadingService._directory_folder_matches(req.folder_id, dialog_id, folders, archived)

    @staticmethod
    def _directory_state_matches(
        req: DirectoryRequest,
        row: Mapping[str, object],
        dialog_id: int,
        draft_summaries: Mapping[int, DialogDraftSummary],
    ) -> bool:
        if req.last_message_direction is not None and row["last_message_direction"] != req.last_message_direction:
            return False
        if req.selection.message_state == "draft" and dialog_id not in draft_summaries:
            return False
        # ``telegram_unread`` is ``unread_rule.has_unread_activity_sql("d")`` evaluated over this candidate row.
        return not req.unread_only or row["telegram_unread"] == 1

    @staticmethod
    def _directory_time_matches(req: DirectoryRequest, row: Mapping[str, object]) -> bool:
        return ReadingService._within_bounds(
            row["last_message_at"], req.last_message_since_utc, req.last_message_until_utc
        ) and ReadingService._within_bounds(
            row["first_message_at"], req.first_message_since_utc, req.first_message_until_utc
        )

    @staticmethod
    def _within_bounds(raw_value: object, lower: int | None, upper: int | None) -> bool:
        value = _object_to_int_or_none(raw_value)
        return not (
            (lower is not None and (value is None or value < lower))
            or (upper is not None and (value is None or value >= upper))
        )

    @staticmethod
    def _directory_folder_matches(
        folder_id: object,
        dialog_id: int,
        folders: Mapping[int, list[dict[str, object]]],
        archived: Mapping[int, bool | None],
    ) -> bool:
        if folder_id == 1:
            return archived.get(dialog_id) is True
        if folder_id is not None:
            return any(item["id"] == folder_id for item in folders.get(dialog_id, []))
        return True

    def _finish_dialogs_page(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        request: _ListDialogsRequest,
        account: int,
        fingerprint: str,
        upper: int | None,
        examined: tuple[int, int | None] | None,
        has_more: bool,
        selected: list[_SelectedDialog],
        scheduled_coverage: dict[str, object],
        directory_coverage: dict[str, object],
    ) -> _DialogPageSuccess:
        ids = [_object_to_int(item[0]["dialog_id"]) for item in selected]
        summaries = (
            scheduled_summary_by_dialog(conn, scheduled_now=int(time.time()), dialog_ids=ids)
            if scheduled_coverage.get("state") != "unknown"
            else {}
        )
        own = own_only_basis_by_dialog(conn, ids)
        coverage = self._directory_scheduled_coverages(conn, ids, account)
        selected = [
            (
                {**row, "scheduled_coverage": coverage[dialog_id]},
                summaries.get(dialog_id, (0, None, 0)),
                own.get(dialog_id),
            )
            for row, _, _ in selected
            for dialog_id in [_object_to_int(row["dialog_id"])]
        ]
        result = self._project_list_dialog_rows(conn, selected, request, directory_coverage, scheduled_coverage)
        data = result["data"]
        self._directory_add_page_metadata(conn, req, account, fingerprint, upper, examined, has_more, ids, data)
        return result

    def _directory_add_page_metadata(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        account: int,
        fingerprint: str,
        upper: int | None,
        examined: tuple[int, int | None] | None,
        has_more: bool,
        ids: list[int],
        data: _DialogPageData,
    ) -> None:
        self._decorate_dialog_facts(conn, req, account, account, data)
        data["navigation"] = {
            "has_more": has_more,
            "order": self._directory_order(req),
            "consistency": "live",
            "next_navigation": encode_dialog_directory_navigation(
                DialogDirectoryNavigationToken(
                    account, fingerprint, examined[0], upper, self._directory_order(req), examined[1]
                )
            )
            if has_more and examined is not None and upper is not None
            else None,
        }
        if not ids and upper is None:
            data["bootstrap_pending"] = count_dialog_rows(conn) == 0

    @staticmethod
    def _directory_folder_unknown_count(conn: sqlite3.Connection, folder_id: int | None, account_id: int | None) -> int:
        if folder_id is None:
            return 0
        if folder_id == 1:
            return cast(
                tuple[int],
                conn.execute(
                    "SELECT COUNT(*) FROM dialogs d LEFT JOIN dialog_directory_facts f USING(dialog_id) WHERE COALESCE(f.archived,d.archived) IS NULL"
                ).fetchone(),
            )[0]
        owner = cast(
            tuple[int | None] | None,
            conn.execute("SELECT account_id FROM telegram_folder_projection_state WHERE singleton=1").fetchone(),
        )
        if account_id is None or owner is None or owner[0] != account_id:
            return cast(tuple[int], conn.execute("SELECT COUNT(*) FROM dialogs").fetchone())[0]
        namespace = "default" if folder_id == 0 else "filter"
        return cast(
            tuple[int],
            conn.execute(
                "SELECT COUNT(*) FROM telegram_folder_local_members WHERE namespace=? AND folder_id=? AND state='unknown'",
                (namespace, folder_id),
            ).fetchone(),
        )[0]

    @staticmethod
    def _directory_scheduled_coverages(
        conn: sqlite3.Connection, ids: Sequence[int], account: int
    ) -> dict[int, dict[str, object]]:
        if not ids:
            return {}
        try:
            bound = cast(
                tuple[object] | None,
                conn.execute("SELECT account_id FROM scheduled_sync_state WHERE key='account'").fetchone(),
            )
            if bound is None or bound[0] != account:
                return {dialog_id: {"state": "unknown", "reason": "scheduled_account_not_bound"} for dialog_id in ids}
            rows = cast(
                list[tuple[int, object, object, object, object, object, object, object, object]],
                conn.execute(
                    "SELECT dialog_id,coverage_state,coverage_reason,baseline_observed_at,directory_generation,repair_due_at,discovery_due_at,acquisition_block,EXISTS (SELECT 1 FROM synced_dialogs d WHERE d.dialog_id=scheduled_reconciliation_state.dialog_id AND d.status='access_lost') FROM scheduled_reconciliation_state WHERE dialog_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))",
                    (json.dumps(ids),),
                ).fetchall(),
            )
        except sqlite3.Error:
            rows = []
        result: dict[int, dict[str, object]] = {
            dialog_id: {
                "state": "unknown",
                "reason": "baseline_missing",
                "baseline_observed_at": None,
                "directory_generation": None,
                "acquisition_pending": False,
            }
            for dialog_id in ids
        }
        for row in rows:
            result[int(row[0])] = {
                "state": row[1],
                "reason": row[2],
                "baseline_observed_at": row[3],
                "directory_generation": row[4],
                **_scheduled_acquisition_projection(row[7], row[8], row[5], row[6]),
            }
        return result

    @staticmethod
    def _is_dialogs_page(req: dict) -> bool:
        return (
            any(req.get(key) is not None for key in _DIRECTORY_PAGE_KEYS)
            or req.get("exclude_self", False) is not False
            or req.get("unread_only", False) is not False
            or req.get("message_state") == "draft"
        )

    def _list_dialogs_sync(self, conn: sqlite3.Connection, req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        """Return dialog list from the local dialogs snapshot (pure SQL)."""
        if req.paged:
            return self._list_dialogs_page_transaction(conn, req)
        if isinstance(req, DirectoryRejectedRequest):
            return req.error.response()
        with read_snapshot(conn):
            result = self._list_legacy_dialogs(conn, req)
            if result.get("ok"):
                self._decorate_legacy_dialogs(conn, req, result["data"])
            return cast(dict[str, object], result)

    def _list_legacy_dialogs(self, conn: sqlite3.Connection, req: DirectoryRequest) -> _DialogPageSuccess | dict:
        timing = current_timing()
        if timing is not None:
            timing.add_nested_phase("local_projection", "dialog_selection", 0)
        with timing_phase("dialog_selection", parent="local_projection"):
            directory_coverage = read_dialog_directory_coverage(conn).to_wire()
            request = req.selection
            request_error = self._list_dialogs_request_error(request)
            if request_error is not None:
                return request_error
            dialog_filter = self._prepare_list_dialogs_filter(request.filter_raw)
            scheduled_summary, scheduled_coverage = self._legacy_scheduled_coverage(conn, directory_coverage)
            own_basis: dict[int, tuple[str, ...]] = self._own_only_basis_by_dialog(conn)
            sql_rows = self._fetch_list_dialog_rows(conn, request, dialog_filter, req)
            if not sql_rows:
                count_total = count_dialog_rows(conn)
                return self._empty_list_dialogs_response(
                    request.scope,
                    directory_coverage,
                    scheduled_coverage,
                    bootstrap_pending=count_total == 0,
                )
            identities = read_dialog_identities(conn, [_object_to_int(row_value(row, "dialog_id")) for row in sql_rows])
            selected_rows = self._select_list_dialog_rows(
                sql_rows,
                request,
                dialog_filter,
                scheduled_summary,
                own_basis,
                identities,
                conn,
                {},
            )
            if not selected_rows:
                return self._empty_list_dialogs_response(
                    request.scope,
                    directory_coverage,
                    scheduled_coverage,
                    bootstrap_pending=False,
                )
        if timing is not None:
            timing.add_nested_phase("local_projection", "message_projection", 0)
        with timing_phase("message_projection", parent="local_projection"):
            return self._project_legacy_dialog_page(
                conn, req, request, selected_rows, directory_coverage, scheduled_coverage
            )

    def _legacy_scheduled_coverage(
        self, conn: sqlite3.Connection, directory_coverage: dict[str, object]
    ) -> tuple[dict[int, tuple[int, int | None, int]], dict[str, object]]:
        coverage_result = self._scheduled_account_coverage(conn, directory_coverage=directory_coverage)
        if isinstance(coverage_result, dict):
            return {}, {
                "state": "unknown",
                "account_id": self._deps.self_id,
                "directory_generation": directory_coverage.get("publication_generation"),
                "reason": coverage_result.get("error"),
                "directory_coverage": directory_coverage,
            }
        _, scheduled_coverage = coverage_result
        summary = (
            {}
            if scheduled_coverage.get("state") == "unknown"
            else scheduled_summary_by_dialog(conn, scheduled_now=int(time.time()))
        )
        return summary, scheduled_coverage

    def _project_legacy_dialog_page(  # noqa: PLR0913, PLR0917 - explicit read-model inputs
        self,
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        request: _ListDialogsRequest,
        selected_rows: list[_SelectedDialog],
        directory_coverage: dict[str, object],
        scheduled_coverage: dict[str, object],
    ) -> _DialogPageSuccess:
        snapshot_times = [
            value
            for row, _, _ in selected_rows
            if (value := _object_to_int_or_none(row.get("snapshot_at"))) is not None
        ]
        selected_rows = self._select_legacy_folder_page(conn, req, selected_rows)
        ids = [_object_to_int(row["dialog_id"]) for row, _, _ in selected_rows]
        account = self._deps.self_id
        coverages = self._directory_scheduled_coverages(conn, ids, account if type(account) is int else 0)
        selected_rows = [
            ({**row, "scheduled_coverage": coverages[dialog_id]}, summary, basis)
            for row, summary, basis in selected_rows
            for dialog_id in [_object_to_int(row["dialog_id"])]
        ]
        result = self._project_list_dialog_rows(conn, selected_rows, request, directory_coverage, scheduled_coverage)
        result["data"]["snapshot_age_h"] = _compute_snapshot_age_h(
            max(snapshot_times) if snapshot_times else None, int(time.time())
        )
        return result

    def _select_legacy_folder_page(
        self, conn: sqlite3.Connection, req: DirectoryRequest, selected: list[_SelectedDialog]
    ) -> list[_SelectedDialog]:
        folder = req.folder_id
        folder_id = None if folder is None else int(cast(int | float | str, folder))
        ids = [_object_to_int(row["dialog_id"]) for row, _, _ in selected]
        verified = req.context.account_id
        account = verified if type(verified) is int and verified > 0 else None
        folders = folders_by_dialog(conn, ids, account_id=account) if folder_id not in (None, 1) else {}
        archived = self._directory_archived_facts(conn, ids) if folder_id == 1 else {}
        selected = [
            item
            for item in selected
            if self._directory_folder_matches(folder_id, _object_to_int(item[0]["dialog_id"]), folders, archived)
        ]
        return selected if req.limit is None else selected[: _clamp(req.limit, 1, 500)]

    def _decorate_legacy_dialogs(self, conn: sqlite3.Connection, req: DirectoryRequest, data: _DialogPageData) -> None:
        verified = req.context.account_id
        account = verified if type(verified) is int and verified > 0 else None
        self._decorate_dialog_facts(conn, req, account, self._deps.self_id, data)

    def _decorate_dialog_facts(
        self,
        conn: sqlite3.Connection,
        req: DirectoryRequest,
        account: int | None,
        self_id: int | None,
        data: _DialogPageData,
    ) -> None:
        from ..dialog_availability import read_dialog_availabilities

        folder = req.folder_id
        folder_id = None if folder is None else int(cast(int | float | str, folder))
        ids = [_object_to_int(dialog["id"]) for dialog in data["dialogs"]]
        folders = folders_by_dialog(conn, ids, account_id=account) if folder_id != 1 else {}
        availability = read_dialog_availabilities(conn, account, ids) if account is not None else {}
        for dialog, dialog_id in zip(data["dialogs"], ids, strict=True):
            placements = [{"id": 1, "title": "Archived"}] if folder_id == 1 else folders.get(dialog_id, [])
            dialog.update(
                folder_ids=[item["id"] for item in placements], folders=placements, is_self=dialog_id == self_id
            )
            if dialog_id in availability:
                dialog["availability"] = availability[dialog_id]
        self._decorate_draft_facts(conn, account, data)
        data["folder_snapshot"] = folder_snapshot(
            conn, stale_after_seconds=req.context.folder_snapshot_stale_after_seconds, account_id=account
        )
        data["folder_membership_unknown_count"] = self._directory_folder_unknown_count(conn, folder_id, account)

    @staticmethod
    def _decorate_draft_facts(conn: sqlite3.Connection, account: int | None, data: _DialogPageData) -> None:
        """Attach the account's draft coverage and each listed dialog's retained-draft summary."""
        coverage, summaries = retained_draft_summaries(
            conn, account, [_object_to_int(dialog["id"]) for dialog in data["dialogs"]]
        )
        for dialog in data["dialogs"]:
            ReadingService._apply_dialog_draft_summary(dialog, coverage, summaries.get(_object_to_int(dialog["id"])))
        data["draft_coverage"] = coverage

    @staticmethod
    def _apply_dialog_draft_summary(
        dialog: dict[str, object],
        draft_coverage: Mapping[str, object],
        summary: DialogDraftSummary | None,
    ) -> None:
        """Report retained drafts, and assert their absence only under complete coverage."""
        state = draft_coverage.get("state")
        if state == "unknown":
            return
        if summary is not None:
            dialog["has_draft"] = True
            dialog["draft_count"] = summary.count
            dialog["draft_updated_at"] = summary.content_observed_at
        elif state == "complete":
            dialog["has_draft"] = False
            dialog["draft_count"] = 0
