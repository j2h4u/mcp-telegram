"""DaemonClient — async context manager for MCP tool calls to the sync daemon.

MCP tools use daemon_connection() to send requests over the Unix socket to
DaemonAPIServer and receive JSON responses.

Protocol: JSON-line requests and bounded framed JSON responses over Unix socket. Each DaemonConnection
opens a fresh socket, supports multiple sequential request() calls within
the same async-with block, then closes the socket on exit.

Error handling:
- FileNotFoundError: daemon is not running (socket file absent)
- ConnectionRefusedError: socket file exists but daemon is not listening
- Both raise DaemonNotRunningError; a genuinely absent daemon retains start guidance.
- A connect timeout means no connection was established; send/response timeouts leave completion unconfirmed.
- EOF on read (daemon closed connection unexpectedly): DaemonNotRunningError.

DaemonConnection provides convenience methods for all fifteen daemon API methods.
list_messages and search_messages accept an optional dialog: str | None
parameter to support name-based resolution by the daemon.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Literal, NotRequired, TypedDict, Unpack, cast

from . import config as _config
from .config import ENTITY_PROFILE_DAEMON_TIMEOUT_SECONDS, load_config
from .correlation import current_operation_id, record_correlation_id, record_daemon_response_cancellation
from .daemon_ipc import REQUEST_LIMIT, get_daemon_socket_path, read_response

logger = logging.getLogger(__name__)
DEFAULT_DAEMON_TIMEOUT_SECONDS = ENTITY_PROFILE_DAEMON_TIMEOUT_SECONDS
DEFAULT_ENTITY_PROFILE_PAGE_LIMIT = 50
ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS = _config.ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS
type DaemonFailureKind = Literal[
    "not_running",
    "connect_timeout",
    "send_timeout",
    "response_timeout",
    "connection_broken",
    "malformed_response",
]


class _ListMessagesKwargs(TypedDict, total=False):
    dialog_id: int
    dialog: str | None
    limit: int
    navigation: str | None
    direction: str | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    unread_after_id: int | None
    unread: bool | None
    context_message_id: int | None
    context_size: int | None
    message_state: str
    read_scope: str
    since_utc: str | None
    until_utc: str | None


class _SearchMessagesKwargs(TypedDict):
    query: str
    dialog_id: NotRequired[int]
    dialog: NotRequired[str | None]
    limit: NotRequired[int]
    offset: NotRequired[int]
    navigation: NotRequired[str | None]
    message_state: NotRequired[str]
    since_utc: NotRequired[str | None]
    until_utc: NotRequired[str | None]


class _TraceAccountMessagesKwargs(TypedDict, total=False):
    view: str
    account: str | None
    exact_account_id: int | None
    group_by: str
    dialog: str | None
    exact_dialog_id: int | None
    exact_topic_id: int | None
    sent_after: str | None
    sent_before: str | None
    limit: int
    navigation: str | None
    coverage_goal: str


def _list_messages_state_payload(kwargs: _ListMessagesKwargs) -> dict[str, object]:
    message_state = kwargs.get("message_state")
    payload: dict[str, object] = {"message_state": message_state} if message_state is not None else {}
    if (read_scope := kwargs.get("read_scope")) is not None:
        payload["read_scope"] = read_scope
    return payload


def _list_messages_selector_payload(kwargs: _ListMessagesKwargs) -> dict[str, object]:
    payload: dict[str, object] = {}
    if (dialog_id := kwargs.get("dialog_id")) is not None:
        payload["dialog_id"] = dialog_id
    if (dialog := kwargs.get("dialog")) is not None:
        payload["dialog"] = dialog
    return payload


def _list_messages_filter_payload(kwargs: _ListMessagesKwargs) -> dict[str, object]:
    payload: dict[str, object] = {}
    if (sender_id := kwargs.get("sender_id")) is not None:
        payload["sender_id"] = sender_id
    if (sender_name := kwargs.get("sender_name")) is not None:
        payload["sender_name"] = sender_name
    if (topic_id := kwargs.get("topic_id")) is not None:
        payload["topic_id"] = topic_id
    if (unread_after_id := kwargs.get("unread_after_id")) is not None:
        payload["unread_after_id"] = unread_after_id
    if (unread := kwargs.get("unread")) is not None:
        payload["unread"] = unread
    return payload


def _list_messages_navigation_payload(kwargs: _ListMessagesKwargs) -> dict[str, object]:
    payload: dict[str, object] = {}
    if (direction := kwargs.get("direction")) is not None:
        payload["direction"] = direction
    if (context_message_id := kwargs.get("context_message_id")) is not None:
        payload["context_message_id"] = context_message_id
    if (context_size := kwargs.get("context_size")) is not None:
        payload["context_size"] = context_size
    return payload


def _add_time_bounds(payload: dict[str, object], kwargs: Mapping[str, object]) -> None:
    """Add optional UTC bounds without emitting null-valued JSON fields."""
    for field in ("since_utc", "until_utc"):
        if (value := kwargs.get(field)) is not None:
            payload[field] = value


_DaemonResponse = TypedDict(  # noqa: UP013
    "_DaemonResponse",
    {
        "ok": bool,
        "request_id": str,
        "message": object,
        "error": object,
        "data": dict[str, object],
    },
    total=False,
)


def _parse_response_line(line: bytes) -> _DaemonResponse:
    response_obj = cast(object, json.loads(line.decode()))
    if not isinstance(response_obj, dict):
        raise DaemonNotRunningError(
            "Daemon returned malformed JSON: response must be a JSON object",
            kind="malformed_response",
        )
    return cast(_DaemonResponse, response_obj)


__all__ = [
    "AccountProtectionError",
    "DaemonConnection",
    "DaemonNotRunningError",
    "daemon_connection",
    "get_daemon_socket_path",
]


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------


class DaemonNotRunningError(Exception):
    """Raised when the sync daemon is not reachable via its Unix socket.

    ``kind`` distinguishes a truly absent daemon from transient IPC stalls so
    MCP tools can return accurate recovery guidance.
    """

    def __init__(self, message: str, *, kind: DaemonFailureKind = "not_running") -> None:
        super().__init__(message)
        self.kind = kind


class AccountProtectionError(Exception):
    """Raised when Telegram acquisition is blocked by account protection."""

    def __init__(self, response: Mapping[str, object]) -> None:
        super().__init__(str(response.get("message", "Telegram acquisition is blocked by account protection.")))
        self.response = dict(response)


# ---------------------------------------------------------------------------
# Connection class
# ---------------------------------------------------------------------------


class DaemonConnection:
    """Wrap an asyncio stream pair for bounded requests and framed responses."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        timeout_seconds: float = DEFAULT_DAEMON_TIMEOUT_SECONDS,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._timeout_seconds = timeout_seconds
        self._config_path_seconds = 0.0
        self._socket_connect_seconds = 0.0
        self._last_method: object = "-"
        self._last_request_id = "-"
        self._last_operation_id: str | None = None

    async def _receive_response(self) -> bytes:
        """Translate transport failures and close an interrupted response stream."""
        try:
            line = await asyncio.wait_for(read_response(self._reader), timeout=self._timeout_seconds)
        except asyncio.CancelledError:
            record_daemon_response_cancellation()
            raise
        except TimeoutError as exc:
            self._writer.close()
            raise DaemonNotRunningError(
                "Sync daemon response timed out; request completion is unconfirmed and may still be owned by the "
                "running service. Inspect service status and wait before retrying a mutation.",
                kind="response_timeout",
            ) from exc
        except (ValueError, asyncio.IncompleteReadError) as exc:
            self._writer.close()
            raise DaemonNotRunningError(
                f"Daemon returned invalid or interrupted response: {exc}", kind="malformed_response"
            ) from exc
        except OSError as exc:
            self._writer.close()
            raise DaemonNotRunningError(
                "Sync daemon closed the connection unexpectedly. Restart it with: mcp-telegram sync",
                kind="connection_broken",
            ) from exc
        if not line:
            self._writer.close()
            raise DaemonNotRunningError(
                "Sync daemon closed the connection unexpectedly. Restart it with: mcp-telegram sync",
                kind="connection_broken",
            )
        return line

    async def request(self, payload: dict) -> dict[str, object]:  # noqa: PLR0912, PLR0915 -- stage timers belong at IPC boundaries
        """Send a bounded JSON line and read one complete JSON response, return dict.

        A request_id (8 hex chars) is added to every outgoing payload for
        cross-process log correlation. The daemon echoes it back in the response.

        Raises DaemonNotRunningError if the daemon closes the connection
        without sending a response (empty read = EOF).
        """
        rid = uuid.uuid4().hex[:8]
        record_correlation_id(rid)
        payload = {**payload, "request_id": rid}
        if (operation_id := current_operation_id()) is not None:
            payload["operation_id"] = operation_id
        method = payload.get("method", "-")
        self._last_method = method
        self._last_request_id = rid
        self._last_operation_id = operation_id
        encoded = json.dumps(payload).encode() + b"\n"
        if len(encoded) > REQUEST_LIMIT:
            raise ValueError("Daemon request exceeds request limit")
        logger.debug("daemon_request method=%s request_id=%s", method, rid)
        stage_seconds = {
            "config_path": self._config_path_seconds,
            "socket_connect": self._socket_connect_seconds,
            "send_drain": 0.0,
            "response_wait": 0.0,
            "response_parse": 0.0,
        }
        try:
            self._writer.write(encoded)
            send_started = time.perf_counter()
            try:
                await asyncio.wait_for(
                    self._writer.drain(),
                    timeout=self._timeout_seconds,
                )
            except TimeoutError as exc:
                self._writer.close()
                raise DaemonNotRunningError(
                    "Sync daemon send timed out; delivery and completion are unconfirmed and the request may still "
                    "be owned by the running service. Inspect service status and wait before retrying a mutation.",
                    kind="send_timeout",
                ) from exc
            finally:
                stage_seconds["send_drain"] = time.perf_counter() - send_started

            response_started = time.perf_counter()
            try:
                line = await self._receive_response()
            finally:
                stage_seconds["response_wait"] = time.perf_counter() - response_started

            parse_started = time.perf_counter()
            try:
                response = _parse_response_line(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._writer.close()
                raise DaemonNotRunningError(
                    f"Daemon returned malformed JSON: {exc}", kind="malformed_response"
                ) from exc
            except DaemonNotRunningError:
                self._writer.close()
                raise
            finally:
                stage_seconds["response_parse"] = time.perf_counter() - parse_started
            logger.debug(
                "daemon_response method=%s request_id=%s ok=%s",
                method,
                response.get("request_id", rid),
                response.get("ok"),
            )
            result = dict(response)
            if result.get("ok") is False and result.get("error") == "flood_wait_kill_switch_open":
                raise AccountProtectionError(result)
            return result
        except asyncio.CancelledError:
            self._writer.close()
            raise
        except OSError as exc:
            self._writer.close()
            raise DaemonNotRunningError(
                "Sync daemon connection failed while sending request", kind="connection_broken"
            ) from exc
        finally:
            _log_request_stage_timing(
                method=method,
                request_id=rid,
                operation_id=operation_id,
                stage_seconds=stage_seconds,
            )
            self._config_path_seconds = 0.0
            self._socket_connect_seconds = 0.0

    # ------------------------------------------------------------------
    # Convenience wrappers for the daemon API methods
    # ------------------------------------------------------------------

    async def list_messages(self, **kwargs: Unpack[_ListMessagesKwargs]) -> dict:
        """Send list_messages request to the daemon.

        Args:
            dialog_id: Numeric dialog id (preferred over dialog name).
            dialog: Natural name resolved from the daemon's canonical local directory;
                explicit usernames may use a targeted exact-peer lookup.
            limit: Max messages to return (daemon clamps to 1..500).
            navigation: Opaque cursor token from a previous next_navigation response.
            direction: Internal page-selection direction; response presentation is chronological.
            sender_id: Filter messages by sender id (sync.db: AND clause, on-demand: from_user=).
            sender_name: Resolve a local sender name or username to an author ID.
            topic_id: Filter by forum topic id.
            unread_after_id: Return only messages with message_id > this value.
            unread: If True, daemon resolves read_inbox_max_id as unread_after_id.
            since_utc: Inclusive RFC3339 UTC lower bound for the selected message timestamp.
            until_utc: Exclusive RFC3339 UTC upper bound for the selected message timestamp.

        Optional params are omitted from the payload when None (backward compat).
        """
        payload: dict = {
            "method": "list_messages",
            "limit": kwargs.get("limit", 50),
            "navigation": kwargs.get("navigation"),
        }
        payload.update(_list_messages_selector_payload(kwargs))
        payload.update(_list_messages_filter_payload(kwargs))
        payload.update(_list_messages_navigation_payload(kwargs))
        _add_time_bounds(payload, kwargs)
        payload.update(_list_messages_state_payload(kwargs))
        return await self.request(payload)

    async def search_messages(self, **kwargs: Unpack[_SearchMessagesKwargs]) -> dict:
        """Send search_messages request with optional UTC bounds.

        Accepts a dialog name or numeric id. ``since_utc`` is inclusive and
        ``until_utc`` is exclusive; both must be RFC3339 timestamps in UTC.
        """
        payload: dict[str, object] = {
            "method": "search_messages",
            "query": kwargs["query"],
            "limit": kwargs.get("limit", 20),
            "offset": kwargs.get("offset", 0),
            "navigation": kwargs.get("navigation"),
            "message_state": kwargs.get("message_state", "sent"),
        }
        if (dialog_id := kwargs.get("dialog_id")) is not None:
            payload["dialog_id"] = dialog_id
        if (dialog := kwargs.get("dialog")) is not None:
            payload["dialog"] = dialog
        _add_time_bounds(payload, kwargs)
        return await self.request(payload)

    async def trace_account_messages(self, **kwargs: Unpack[_TraceAccountMessagesKwargs]) -> dict:
        """Send trace_account_messages request to the daemon."""
        payload: dict = {
            "method": "trace_account_messages",
            "view": kwargs.get("view", "dialogs"),
            "group_by": kwargs.get("group_by", "timeline"),
            "limit": kwargs.get("limit", 50),
            "coverage_goal": kwargs.get("coverage_goal", "observed"),
        }
        if (account := kwargs.get("account")) is not None:
            payload["account"] = account
        if (exact_account_id := kwargs.get("exact_account_id")) is not None:
            payload["exact_account_id"] = exact_account_id
        if (dialog := kwargs.get("dialog")) is not None:
            payload["dialog"] = dialog
        if (exact_dialog_id := kwargs.get("exact_dialog_id")) is not None:
            payload["exact_dialog_id"] = exact_dialog_id
        if (exact_topic_id := kwargs.get("exact_topic_id")) is not None:
            payload["exact_topic_id"] = exact_topic_id
        if (sent_after := kwargs.get("sent_after")) is not None:
            payload["sent_after"] = sent_after
        if (sent_before := kwargs.get("sent_before")) is not None:
            payload["sent_before"] = sent_before
        if (navigation := kwargs.get("navigation")) is not None:
            payload["navigation"] = navigation
        return await self.request(payload)

    async def list_dialogs(  # noqa: PLR0913
        self,
        *,
        exclude_archived: bool = False,
        ignore_pinned: bool = False,
        filter: str | None = None,
        message_state: str = "all",
        scope: str = "all",
        folder_id: int | None = None,
        limit: int | None = None,
        dialog_type: str | None = None,
        exclude_self: bool = False,
        unread_only: bool = False,
        last_message_since_utc: int | None = None,
        last_message_until_utc: int | None = None,
        first_message_since_utc: int | None = None,
        first_message_until_utc: int | None = None,
        last_message_direction: str | None = None,
        navigation: str | None = None,
        order: str | None = None,
    ) -> dict:
        """List dialogs with optional archive/pin/name filtering."""
        payload: dict = {
            "method": "list_dialogs",
            "exclude_archived": exclude_archived,
            "ignore_pinned": ignore_pinned,
        }
        if filter is not None:
            payload["filter"] = filter
        payload["message_state"] = message_state
        payload["scope"] = scope
        if folder_id is not None:
            payload["folder_id"] = folder_id
        if limit is not None:
            payload["limit"] = limit
        payload.update(
            {
                key: value
                for key, value in (
                    ("dialog_type", dialog_type),
                    ("last_message_since_utc", last_message_since_utc),
                    ("last_message_until_utc", last_message_until_utc),
                    ("first_message_since_utc", first_message_since_utc),
                    ("first_message_until_utc", first_message_until_utc),
                    ("last_message_direction", last_message_direction),
                    ("navigation", navigation),
                    ("order", order),
                )
                if value is not None
            }
        )
        if exclude_self:
            payload["exclude_self"] = True
        if unread_only:
            payload["unread_only"] = True
        return await self.request(payload)

    async def list_folders(self) -> dict:
        """List custom Telegram dialog folders from the daemon snapshot."""
        return await self.request({"method": "list_folders"})

    async def list_topics(
        self,
        *,
        dialog_id: int | None = None,
        dialog: str | None = None,
    ) -> dict:
        """List forum topics. Accepts dialog name or numeric id."""
        payload: dict[str, object] = {"method": "list_topics"}
        if dialog_id is not None:
            payload["dialog_id"] = dialog_id
        if dialog is not None:
            payload["dialog"] = dialog
        return await self.request(payload)

    async def get_me(self) -> dict:
        """Return current authenticated user info."""
        return await self.request({"method": "get_me"})

    async def request_message_history(self, **kwargs: object) -> dict:
        """Request a bounded history fragment from the daemon."""
        return await self.request({"method": "request_message_history", **kwargs})

    async def mark_dialog_for_sync(self, *, dialog_id: int, enable: bool = True) -> dict:
        """Mark or unmark a dialog for persistent sync."""
        return await self.request(
            {
                "method": "mark_dialog_for_sync",
                "dialog_id": dialog_id,
                "enable": enable,
            }
        )

    async def verify_channel_deletions(
        self, *, dialog_id: int, message_ids: list[int], control_id: int
    ) -> dict[str, object]:
        """Run one bounded channel deletion verification through the daemon."""
        return await self.request(
            {
                "method": "verify_channel_deletions",
                "dialog_id": dialog_id,
                "message_ids": message_ids,
                "control_id": control_id,
            }
        )

    async def repair_message(self, *, dialog_id: int, message_id: int) -> dict:
        """Request bounded rich-composition recovery for one retained message."""
        return await self.request({"method": "repair_message", "dialog_id": dialog_id, "message_id": message_id})

    async def get_sync_status(self, *, dialog_id: int) -> dict:
        """Return sync status and message stats for a dialog."""
        return await self.request({"method": "get_sync_status", "dialog_id": dialog_id})

    async def get_profile_job_status(self, *, entity_id: int) -> dict:
        """Inspect one profile job through the existing daemon status route."""
        return await self.request({"method": "get_sync_status", "view": "profile_job", "entity_id": entity_id})

    async def recover_dialog_directory(self) -> dict:
        """Ask the daemon writer to replace an explicitly latched invalid attempt."""
        return await self.request({"method": "recover_dialog_directory"})

    async def list_conversation_changes(  # noqa: PLR0913
        self,
        *,
        since_utc: int | None = None,
        until_utc: int | None = None,
        kinds: list[str] | None = None,
        dialog_id: int | None = None,
        page_limit: int | None = None,
        navigation: str | None = None,
    ) -> dict:
        """Return one snapshot-paginated conversation-change page."""
        payload: dict[str, object] = {"method": "list_conversation_changes"}
        if page_limit is not None:
            payload["page_limit"] = page_limit
        if since_utc is not None:
            payload["since_utc"] = since_utc
        if until_utc is not None:
            payload["until_utc"] = until_utc
        if kinds is not None:
            payload["kinds"] = kinds
        if dialog_id is not None:
            payload["dialog_id"] = dialog_id
        if navigation is not None:
            payload["navigation"] = navigation
        return await self.request(payload)

    async def list_mentions(self, **filters: str | int | None) -> dict:
        """Return one page of recorded mentions; omitted filters take the daemon defaults."""
        supplied = {key: value for key, value in filters.items() if value is not None}
        return await self.request({"method": "list_mentions", **supplied})

    async def get_entity_info(
        self,
        *,
        entity_id: int,
        section: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_ENTITY_PROFILE_PAGE_LIMIT,
    ) -> dict:
        """Read retained local entity facts with coverage and acquisition progress.

        This read makes no Telegram request, waits for no acquisition and does
        not enroll the entity. Useful retained data remains available alongside
        its coverage and progress evidence.
        """
        payload: dict[str, object] = {"method": "get_entity_info", "entity_id": entity_id}
        if section is not None:
            payload["section"] = section
        if cursor is not None:
            payload["cursor"] = cursor
        if limit != DEFAULT_ENTITY_PROFILE_PAGE_LIMIT:
            payload["limit"] = limit
        return await self.request(payload)

    async def get_inbox(  # noqa: PLR0913
        self,
        *,
        limit: int = 40,
        preview_chars: int | None = None,
        timezone: str = "UTC",
        response_chars: int = 24000,
        messages_per_dialog: int = 5,
        dialogs_per_page: int = 20,
        page: int = 1,
        group_size_threshold: int = 100,
        since_utc: str | None = None,
        include_dialog_types: list[str] | None = None,
    ) -> dict:
        """Return prioritized unread messages across dialogs."""
        payload: dict[str, object] = {
            "method": "get_inbox",
            "limit": limit,
            "messages_per_dialog": messages_per_dialog,
            "dialogs_per_page": dialogs_per_page,
            "page": page,
            "group_size_threshold": group_size_threshold,
        }
        if preview_chars is not None:
            payload["preview_chars"] = preview_chars
            payload["timezone"] = timezone
            payload["response_chars"] = response_chars
        if since_utc is not None:
            payload["since_utc"] = since_utc
        if include_dialog_types is not None:
            payload["include_dialog_types"] = include_dialog_types
        return await self.request(payload)

    async def get_unread_summary(self, *, limit: int = 50) -> dict:
        """Return the bounded unread overview from persisted dialog facts."""
        return await self.request({"method": "get_unread_summary", "limit": limit})

    async def record_telemetry(self, *, event: dict) -> dict:
        """Write a telemetry event to sync.db."""
        return await self.request({"method": "record_telemetry", "event": event})

    async def get_usage_stats(self, *, since: int | None = None) -> dict:
        """Return usage statistics from sync.db."""
        payload: dict = {"method": "get_usage_stats"}
        if since is not None:
            payload["since"] = since
        return await self.request(payload)

    async def upsert_entities(self, *, entities: list[dict]) -> dict:
        """Batch upsert entities into sync.db."""
        return await self.request({"method": "upsert_entities", "entities": entities})

    async def resolve_entity(self, *, query: str) -> dict:
        """Fuzzy entity resolution from sync.db."""
        return await self.request({"method": "resolve_entity", "query": query})

    async def get_dialog_stats(
        self,
        *,
        dialog_id: int | None = None,
        dialog: str | None = None,
        limit: int = 5,
    ) -> dict:
        """Return aggregated stats (reactions, mentions, hashtags, forwards) for a dialog."""
        payload: dict[str, object] = {"method": "get_dialog_stats", "limit": limit}
        if dialog_id is not None:
            payload["dialog_id"] = dialog_id
        if dialog is not None:
            payload["dialog"] = dialog
        return await self.request(payload)

    async def get_my_recent_activity(  # noqa: PLR0913
        self,
        *,
        since_hours: int | None = 168,
        limit: int = 500,
        dialog_kinds: list[str] | None = None,
        sent_after: str | None = None,
        sent_before: str | None = None,
        text_query: str | None = None,
        context: int | None = None,
        include_replies_outside_window: bool = False,
    ) -> dict:
        """Return recent locally retained activity from the daemon.

        Args:
            since_hours: Look-back window in hours (clamped 1–8760 server-side).
            limit: Maximum comments to return (clamped 1–2000 server-side).
            dialog_kinds: Dialog kinds to include; daemon defaults to group/forum.
        """
        payload = {
            "method": "get_my_recent_activity",
            "limit": int(limit),
        }
        if since_hours is not None:
            payload["since_hours"] = int(since_hours)
        if dialog_kinds is not None:
            payload["dialog_kinds"] = dialog_kinds
        if sent_after is not None:
            payload["sent_after"] = sent_after
        if sent_before is not None:
            payload["sent_before"] = sent_before
        if text_query is not None:
            payload["text_query"] = text_query
        if context is not None:
            payload["context"] = context
        if include_replies_outside_window:
            payload["include_replies_outside_window"] = True
        return await self.request(payload)

    async def submit_feedback(
        self,
        *,
        message: str,
        severity: str | None = None,
        context: str | None = None,
        model: str | None = None,
        harness: str | None = None,
    ) -> dict:
        """Submit feedback to the daemon for storage in feedback.db.

        Optional fields are omitted from the wire payload when None — matches
        the list_messages convention so the daemon-side handler treats absent
        and None identically.
        """
        payload: dict = {"method": "submit_feedback", "message": message}
        if severity is not None:
            payload["severity"] = severity
        if context is not None:
            payload["context"] = context
        if model is not None:
            payload["model"] = model
        if harness is not None:
            payload["harness"] = harness
        return await self.request(payload)

    async def update_feedback_status(
        self,
        *,
        feedback_id: int,
        status: str,
        reason: str | None = None,
    ) -> dict:
        """Update the status of a feedback row via the daemon Unix socket.

        Routes through the daemon — feedback.db is daemon-write-only.
        Returns the daemon response dict; caller inspects `ok` and `error`.
        """
        payload: dict = {
            "method": "update_feedback_status",
            "id": feedback_id,
            "status": status,
        }
        if reason is not None:
            payload["reason"] = reason
        return await self.request(payload)

    async def get_account_protection(self) -> dict:
        """Read the daemon's current account-protection status."""
        return await self.request({"method": "get_account_protection"})

    async def recover_account(self, *, expected_generation: str, acknowledge_unknown_outcome: bool) -> dict:
        """Authorize a bounded account recovery using a generation compare-and-swap."""
        return await self.request(
            {
                "method": "recover_account",
                "expected_generation": expected_generation,
                "acknowledge_unknown_outcome": acknowledge_unknown_outcome,
            }
        )


# ---------------------------------------------------------------------------
# Context manager
# ---------------------------------------------------------------------------


@asynccontextmanager
async def daemon_connection(
    timeout_seconds: float = DEFAULT_DAEMON_TIMEOUT_SECONDS,
) -> AsyncIterator[DaemonConnection]:
    """Open a Unix socket connection to the sync daemon.

    Yields a DaemonConnection ready for request/response exchanges.

    Raises DaemonNotRunningError with an actionable message when:
    - The socket file is absent (daemon not started)
    - The connection is refused (socket exists but daemon crashed)
    """
    config_path_started = time.perf_counter()
    socket_path = get_daemon_socket_path((await asyncio.to_thread(load_config)).state.dir)
    config_path_seconds = time.perf_counter() - config_path_started
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    connect_started = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(socket_path), limit=REQUEST_LIMIT),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        raise DaemonNotRunningError(
            "Sync daemon connection was not established before the IPC timeout. Inspect existing service status "
            "and try connecting again later.",
            kind="connect_timeout",
        ) from exc
    except OSError as exc:
        raise DaemonNotRunningError("Sync daemon is not running. Start it with: mcp-telegram sync") from exc

    if reader is None or writer is None:
        raise DaemonNotRunningError("Sync daemon connection was not established.")

    conn = DaemonConnection(reader, writer, timeout_seconds=timeout_seconds)
    conn._config_path_seconds = config_path_seconds
    conn._socket_connect_seconds = time.perf_counter() - connect_started
    try:
        yield conn
    finally:
        if writer is not None:
            close_started = time.perf_counter()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                logger.debug("daemon_client wait_closed error", exc_info=True)
            finally:
                close_seconds = time.perf_counter() - close_started
                _log_connection_close_timing(conn, close_seconds)


def _log_request_stage_timing(
    *,
    method: object,
    request_id: str,
    operation_id: str | None,
    stage_seconds: dict[str, float],
) -> None:
    durations = {
        "config_path_s": stage_seconds["config_path"],
        "socket_connect_s": stage_seconds["socket_connect"],
        "send_drain_s": stage_seconds["send_drain"],
        "response_wait_s": stage_seconds["response_wait"],
        "response_parse_s": stage_seconds["response_parse"],
    }
    level = logging.WARNING if sum(durations.values()) >= 1.0 else logging.DEBUG
    logger.log(
        level,
        "daemon_client_request_timing timing_scope=client_request method=%s request_id=%s operation_id=%s "
        "config_path_s=%.3f socket_connect_s=%.3f send_drain_s=%.3f "
        "response_wait_s=%.3f response_parse_s=%.3f",
        method,
        request_id,
        operation_id or "-",
        durations["config_path_s"],
        durations["socket_connect_s"],
        durations["send_drain_s"],
        durations["response_wait_s"],
        durations["response_parse_s"],
    )


def _log_connection_close_timing(conn: DaemonConnection, duration_seconds: float) -> None:
    level = logging.WARNING if duration_seconds >= 1.0 else logging.DEBUG
    logger.log(
        level,
        "daemon_client_connection_close method=%s request_id=%s operation_id=%s close_s=%.3f",
        conn._last_method,
        conn._last_request_id,
        conn._last_operation_id or "-",
        duration_seconds,
    )
