"""Tests for DaemonAPIServer — Unix socket request handlers (Plan 29-01, Task 2).

Uses in-memory SQLite for DB connections, MagicMock/AsyncMock for the
Telegram client.  No real Telegram API calls are made.
"""
# pyright: reportAny=false

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Final, Protocol, TypedDict, Unpack, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.types import PeerUser, UpdateReadHistoryInbox

from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.config import RuntimeObservationConfig
from mcp_telegram.daemon_api import (
    DaemonAPIServer,
    DaemonClientLike,
    _normalize_telemetry_outcome,
    _ResolverEntityCache,
)
from mcp_telegram.daemon_ipc import get_daemon_socket_path
from mcp_telegram.daemon_message import _MessageLike, fetch_reaction_counts, message_to_dict
from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
from mcp_telegram.dialog_directory_coverage import read_dialog_directory_coverage
from mcp_telegram.dialog_selector import required_dialog_selector
from mcp_telegram.event_handlers import EventHandlerManager, _InboxReadUpdateLike
from mcp_telegram.feedback_db import SQLiteFeedbackStore
from mcp_telegram.feedback_service import FeedbackApplicationService
from mcp_telegram.flood import FloodWaitKillSwitchStatus, TelegramRpcThrottled
from mcp_telegram.fts import MESSAGES_FTS_DDL, stem_text
from mcp_telegram.models import DialogType
from mcp_telegram.reading.service import DirectoryRejectedRequest, DirectoryRequest
from mcp_telegram.reading.sqlite_projection import (
    _build_list_messages_query,
    _ListMessagesDbRequest,
)
from mcp_telegram.runtime_observations import RuntimeObservationSink, record_runtime_observation
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import (
    _DIALOG_FACT_OBSERVATIONS_DDL,
    _DRAFT_CURRENT_DDL,
    _DRAFT_SYNC_STATE_DDL,
    _RUNTIME_OBSERVATIONS_V54_DDL,
    _apply_migration_84,
    _apply_migrations,
    ensure_sync_schema,
)
from mcp_telegram.sync_read_model import compute_sync_coverage as _compute_sync_coverage
from mcp_telegram.sync_read_model import history_sync_state
from mcp_telegram.sync_transactions import enable_runtime_writes
from mcp_telegram.telegram_rpc_consumers import DemandKind
from mcp_telegram.telegram_rpc_scheduler import (
    RpcAdmissionSaturatedError,
    TelegramRpcAdmissionDeferred,
    TelegramRpcSource,
    current_rpc_scope,
    rpc_scope,
)
from mcp_telegram.telethon_dialog import classify_dialog_type
from mcp_telegram.topics.catalog import TopicCatalogRepository
from mcp_telegram.topics.contracts import TopicPage
from tests.daemon_api_policy import make_daemon_api_policy
from tests.dialog_directory_coverage_fixtures import install_dialog_directory_coverage_schema
from tests.folder_fixtures import seed_folder_snapshot
from tests.helpers import (
    LoudChannelProfilePort,
    LoudChatAvatarHistoryPort,
    LoudGroupProfilePort,
    LoudUserAvatarHistoryPort,
    LoudUserProfilePort,
)
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.sqlite_writer_helpers import inline_writer
from tests.test_telegram_rpc_wire_integration import _WireHarness
from tests.test_telegram_update_fairness import wire as wire

# Track sqlite connections created by module helpers and close them after each test.
_TRACKED_SQLITE_CONN_CLEANUP: Final[list[sqlite3.Connection]] = []


def _register_sqlite_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    _TRACKED_SQLITE_CONN_CLEANUP.append(conn)
    return conn


async def _empty_dialogs() -> AsyncIterator[object]:
    if False:
        yield None


@pytest.fixture(autouse=True)
def _close_tracked_sqlite_connections() -> Iterator[None]:
    try:
        yield
    finally:
        while _TRACKED_SQLITE_CONN_CLEANUP:
            conn = _TRACKED_SQLITE_CONN_CLEANUP.pop()
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best-effort fixture cleanup to preserve test teardown behavior
                pass


# ---------------------------------------------------------------------------
# Module-wide patch: telethon_utils.get_peer_id returns entity.id for mocks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _patch_get_peer_id():
    """All tests use MagicMock entities — real get_peer_id can't handle them."""
    with patch(
        "mcp_telegram.daemon_api.telethon_utils.get_peer_id",
        side_effect=lambda entity: int(getattr(entity, "id", 0)),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _InsertSyncedDialogKwargs(TypedDict, total=False):
    status: str
    enrollment_enabled: bool
    last_synced_at: int | None
    last_event_at: int | None
    sync_progress: int | None
    total_messages: int | None
    access_lost_at: int | None


class _SeedDialogRowKwargs(TypedDict, total=False):
    name: str | None
    type_: str
    archived: int
    pinned: int
    members: int | None
    created: int | None
    last_message_at: int | None
    snapshot_at: int | None
    needs_refresh: int
    unread_mentions_count: int
    unread_reactions_count: int


class _InsertMessageVersionKwargs(TypedDict, total=False):
    old_text: str
    edit_date: int


class _InsertMessageKwargs(TypedDict, total=False):
    text: str
    sent_at: int
    sender_first_name: str
    sender_id: int | None
    forum_topic_id: int | None


class _MakeDialogMockKwargs(TypedDict, total=False):
    is_user: bool
    is_group: bool
    is_channel: bool
    is_bot: bool
    participants_count: int | None
    unread_mentions_count: int
    read_inbox_max_id: int
    timestamp: float


class _SeedUnreadStateKwargs(TypedDict, total=False):
    entity_type: str
    entity_name: str
    last_event_at: int | None
    status: str


class _SeedMessageKwargs(TypedDict, total=False):
    text: str
    sender_id: int
    sender_first_name: str
    sent_at: int | None
    is_deleted: int
    deleted_at: int | None


class _InsertEntityKwargs(TypedDict, total=False):
    entity_type: str
    name: str
    username: str | None
    name_normalized: str | None
    updated_at: int | None


class _InsertTelemetryKwargs(TypedDict, total=False):
    tool_name: str
    timestamp: float | None
    duration_ms: float
    result_count: int
    has_cursor: bool
    page_depth: int
    has_filter: bool
    error_type: str | None


class _SeedMessageP39Kwargs(TypedDict, total=False):
    text: str
    out: int
    is_service: int


class _TestClient(MagicMock):
    iter_messages: object
    get_entity: object
    iter_dialogs: object
    get_me: object
    get_input_entity: object
    get_messages: object
    send_message: object


class _RenderedListMessagesLogRecord(Protocol):
    dialog_id: int
    rows: int
    null_sender_rows: int
    unresolved_entity_rows: int


class _BuildListMessagesQueryReq(TypedDict, total=False):
    dialog_id: int
    limit: int
    self_id: int | None
    direction: str
    anchor_msg_id: int | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    unread_after_id: int | None


@dataclass(frozen=True, slots=True)
class _ListMessagesQueryReq:
    dialog_id: int
    limit: int
    self_id: int | None
    direction: str
    anchor_msg_id: int | None
    sender_id: int | None
    sender_name: str | None
    topic_id: int | None
    unread_after_id: int | None


_SqlRow = tuple[object, ...]


def _build_list_messages_query_req(**overrides: object) -> _ListMessagesDbRequest:
    data: dict[str, object] = {
        "dialog_id": 1,
        "limit": 10,
        "self_id": None,
        "direction": "newest",
        "anchor_msg_id": None,
        "sender_id": None,
        "sender_name": None,
        "topic_id": None,
        "unread_after_id": None,
    }
    data.update(cast(dict[str, object], overrides))
    return cast(
        _ListMessagesDbRequest,
        _ListMessagesQueryReq(
            dialog_id=int(cast(int | str, data["dialog_id"])),
            limit=int(cast(int | str, data["limit"])),
            self_id=None if data["self_id"] is None else int(cast(int | str, data["self_id"])),
            direction=str(data["direction"]),
            anchor_msg_id=None if data["anchor_msg_id"] is None else int(cast(int | str, data["anchor_msg_id"])),
            sender_id=None if data["sender_id"] is None else int(cast(int | str, data["sender_id"])),
            sender_name=None if data["sender_name"] is None else str(data["sender_name"]),
            topic_id=None if data["topic_id"] is None else int(cast(int | str, data["topic_id"])),
            unread_after_id=None if data["unread_after_id"] is None else int(cast(int | str, data["unread_after_id"])),
        ),
    )


def _assert_not_called(mock: object) -> None:
    cast(MagicMock, mock).assert_not_called()


def _assert_called_once(mock: object) -> None:
    cast(MagicMock, mock).assert_called_once()


def _assert_called_once_with(mock: object, *args: object, **kwargs: object) -> None:
    cast(MagicMock, mock).assert_called_once_with(*args, **kwargs)


def _call_args_kwargs(mock: object) -> dict[str, object]:
    call_args = cast(AsyncMock, mock).call_args
    assert call_args is not None
    return cast(dict[str, object], call_args.kwargs)


def _call_count(mock: MagicMock | AsyncMock) -> int:
    return cast(int, mock.call_count)


def _response_data(result: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], result["data"])


def _response_groups(result: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], _response_data(result)["groups"])


def _response_messages(result: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], _response_data(result)["messages"])


def _group_messages(group: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], group["messages"])


def _fetchone_row(conn: sqlite3.Connection, sql: str, parameters: tuple[object, ...] = ()) -> _SqlRow | None:
    return cast(_SqlRow | None, conn.execute(sql, parameters).fetchone())


def _fetchall_rows(conn: sqlite3.Connection, sql: str, parameters: tuple[object, ...] = ()) -> list[_SqlRow]:
    return cast(list[_SqlRow], conn.execute(sql, parameters).fetchall())


def _fetchone_int(conn: sqlite3.Connection, sql: str, parameters: tuple[object, ...] = ()) -> int:
    row = _fetchone_row(conn, sql, parameters)
    assert row is not None
    return int(cast(int, row[0]))


def _activity_data(resp: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], resp["data"])


class _TestDaemonAPIServer(DaemonAPIServer):
    _shutdown_event: asyncio.Event


def make_server(
    conn: sqlite3.Connection | None = None,
    client: object | None = None,
    feedback_conn: sqlite3.Connection | None = None,
    hydration_requester: Callable[[sqlite3.Connection, int, int], None] | None = None,
    writer: SQLiteWriter | None = None,
) -> _TestDaemonAPIServer:
    """Return a DaemonAPIServer wired to in-memory DB and mock client."""
    if conn is None:
        conn = _make_db()
    if client is None:
        client = _TestClient()
    if feedback_conn is None:
        # In-memory feedback.db with the canonical schema applied.
        feedback_conn = _register_sqlite_connection(sqlite3.connect(":memory:"))
        feedback_conn.execute(
            "CREATE TABLE feedback ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, submitted_at INTEGER NOT NULL, "
            "message TEXT NOT NULL, severity TEXT, context TEXT, model TEXT, harness TEXT)"
        )
    shutdown_event = asyncio.Event()
    server = _TestDaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: shutdown_event.set(),
        FeedbackApplicationService(SQLiteFeedbackStore(feedback_conn)),
        writer=writer if writer is not None else inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        hydration_requester=hydration_requester,
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )
    server._shutdown_event = shutdown_event
    server._ready = True

    sink = MagicMock()
    sink.record.side_effect = lambda **fields: record_runtime_observation(conn, **fields)
    server.bind_runtime_observation_sink(cast(RuntimeObservationSink, sink))
    return server


def test_profile_demand_sink_is_bound_when_service_is_created_lazily() -> None:
    server = make_server()
    sink = MagicMock()
    assert server._profile_owner._service is None
    server.bind_demand_sink(sink)
    assert server._profile_owner._service is None
    service = server._get_entity_info_service()
    assert service._demand_sink is sink


@pytest.mark.asyncio
async def test_profile_owner_preserves_first_identity_and_live_authorization() -> None:
    server = make_server()
    owner = server._profile_owner
    await owner.shutdown()
    assert owner._service is None
    server.self_id = 42
    server.self_profile = {"id": 42}
    first_scope = TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99)
    await server._publish_auth_scope(first_scope)
    service = owner.get()
    server.self_id = 43
    server.self_profile = {"id": 43}
    second_scope = TelegramAuthScope(AUTH_SCOPE_VERSION, 43, 2, 100)
    await server._publish_auth_scope(second_scope)
    assert owner.get() is service
    assert service._deps.self_id == 42
    assert service._deps.self_profile == {"id": 42}
    assert service._deps.full_user_auth_scope is not None
    assert service._deps.full_user_auth_scope() == second_scope
    sink = MagicMock()
    server.bind_demand_sink(sink)
    assert service._demand_sink is sink
    await owner.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protected", "stored_owner", "expected_error"),
    [(False, None, None), (True, None, None), (True, 7, "entity_profile_account_unavailable")],
    ids=["inactive-missing-owner", "active-missing-owner", "active-wrong-owner"],
)
async def test_entity_profile_pending_projects_protection_only_when_active(
    tmp_path: Path,
    protected: bool,
    stored_owner: int | None,
    expected_error: str | None,
) -> None:
    """Known local entity stubs retain domain ownership checks before API projection."""
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("owned cache must not acquire Telegram"))
    server = make_server(conn, client)
    server._policy = replace(
        server._policy,
        entity_profile=replace(server._policy.entity_profile, foreground_refresh_wait_seconds=0.01),
    )
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    server.bind_demand_sink(MagicMock(offer=MagicMock(return_value=True)))
    service = server._get_entity_info_service()
    service._profiles.save_core({"id": 42, "type": "user", "name": "Local stub"}, now=100)  # type: ignore[attr-defined]
    service._profiles.mark_pending(42, now=100)  # type: ignore[attr-defined]
    if stored_owner is not None:
        conn.execute(
            "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id,"
            "profile_observation_scope_json) VALUES (42,?,100,?,'{}')",
            ('{"schema":1,"about":"private"}', stored_owner),
        )
        conn.commit()
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=protected,
        reason="test" if protected else None,
        opened_at=1 if protected else None,
        events_in_window=1 if protected else 0,
        wait_s_in_window=1 if protected else 0,
        window_seconds=1,
        source="test" if protected else None,
    )
    try:
        result, _, _ = await server._handle_client_line(b'{"method":"get_entity_info","entity_id":42}', "", None)
    finally:
        await server.shutdown()
        conn.close()

    client.get_entity.assert_not_called()
    if expected_error is not None:
        assert result["ok"] is False
        assert result["error"] == expected_error
    else:
        assert result["ok"] is True
        assert result["data"]["completeness"] == "partial"


@pytest.mark.asyncio
async def test_recover_dialog_directory_uses_daemon_writer_and_preserves_publication(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE dialog_directory_state SET generation=4,status='invalid',ordinary_status='invalid',"
            "reason='ordinary:unexpected_response',retry_at=NULL"
        )
        conn.execute(
            "UPDATE dialog_directory_publication SET generation=3,observation_started_at=10,observation_completed_at=20"
        )
        conn.commit()
        result = await make_server(conn)._dispatch({"method": "recover_dialog_directory"})
        assert result["ok"] is True
        data = cast(dict[str, object], result["data"])
        assert data["previous"] == {"generation": 4, "status": "invalid", "reason": "ordinary:unexpected_response"}
        assert data["current"] == {"generation": 5, "status": "in_progress", "reason": None}
        publication = conn.execute("SELECT generation FROM dialog_directory_publication WHERE singleton=1").fetchone()
        assert publication is not None and publication[0] == 3
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_recover_dialog_directory_rejects_non_invalid_state(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE dialog_directory_state SET generation=4,status='incomplete',reason='ordinary:TimeoutError'"
        )
        conn.commit()
        result = await make_server(conn)._dispatch({"method": "recover_dialog_directory"})
        assert result == {
            "ok": False,
            "error": "dialog_directory_not_invalid",
            "data": {"state": {"generation": 4, "status": "incomplete", "reason": "ordinary:TimeoutError"}},
        }
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_entity_info_folder_title_uses_current_folder_rules(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO telegram_folders(folder_id,title) VALUES (2,'Legacy title')")
        conn.execute(
            "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json) "
            "VALUES (1,'filter',2,'Renamed folder','filter',0,'{}')"
        )
        conn.execute("UPDATE telegram_folder_projection_state SET account_id=1 WHERE singleton=1")
        service = make_server(conn)._get_entity_info_service()
        assert await service._resolve_folder_name(2, account_id=1) == "Renamed folder"
        conn.execute("UPDATE telegram_folder_rules SET title='Newest title' WHERE namespace='filter' AND folder_id=2")
        assert await service._resolve_folder_name(2, account_id=1) == "Newest title"
        conn.execute(
            "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json) "
            "VALUES (1,'default',0,'All chats','default',0,'{}')"
        )
        assert await service._resolve_folder_name(0, account_id=1) == "All chats"
        assert await service._resolve_folder_name(2, account_id=2) is None
        assert await service._resolve_folder_name(2, account_id=None) is None
    finally:
        conn.close()


def test_daemon_api_server_uses_explicit_sync_db_path(tmp_path: Path) -> None:
    conn = _make_db()
    sync_db_path = tmp_path / "sync.db"
    client = _TestClient()

    server = DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: asyncio.Event().set(),
        sync_db_path=sync_db_path,
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )

    assert server._sync_db_path == sync_db_path


@pytest.mark.asyncio
async def test_get_entity_info_uses_startup_snapshot_for_self_id(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = _register_sqlite_connection(sqlite3.connect(path))
    client = _TestClient()
    client.get_me = AsyncMock()
    client.get_entity = AsyncMock(side_effect=AssertionError("self id must not use get_entity"))
    server = make_server(conn, client)
    server.self_id = 591994976
    server.self_profile = {"id": 591994976, "first_name": "Self", "last_name": None, "username": "self"}

    result = await server._get_entity_info({"entity_id": 591994976})

    assert result["ok"] is True
    cast(AsyncMock, client.get_me).assert_not_awaited()
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_entity_info_dispatch_logs_separate_stage_durations(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = make_server()
    clock = iter([10.0, 10.3, 10.7])
    monkeypatch.setattr("mcp_telegram.daemon_api.time.perf_counter", lambda: next(clock))
    service = MagicMock()
    service.get_entity_info = AsyncMock(return_value={"ok": True, "data": {"id": 42}})
    monkeypatch.setattr(server, "_get_entity_info_service", lambda: service)
    monkeypatch.setattr(
        server, "_reproject_due_folder_memberships", AsyncMock(side_effect=AssertionError("profile read wrote folders"))
    )
    monkeypatch.setattr(
        "mcp_telegram.profile_service_owner.dialog_placement", lambda _conn, _entity_id, *, account_id: {}
    )
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        result = await server._get_entity_info({"entity_id": 42})
    assert result["ok"] is True
    message = next(record.message for record in caplog.records if "entity_info_dispatch_timing" in record.message)
    assert "service_s=0.300" in message


@pytest.mark.asyncio
async def test_entity_profile_request_duration_is_measured(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = make_server()._get_entity_info_service()
    clock = iter([10.0, 10.6])
    monkeypatch.setattr("mcp_telegram.daemon_entity_info.time.perf_counter", lambda: next(clock))
    monkeypatch.setattr(service, "_get_entity_info", MagicMock(return_value={"ok": True}))
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        result = await service.get_entity_info({"entity_id": 42})
    assert result["ok"] is True
    assert any("entity_profile.request duration_s=0.600" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_daemon_api_logs_request_completion_for_errors(caplog: pytest.LogCaptureFixture) -> None:
    server = make_server()
    line = json.dumps({"method": "unknown_method", "request_id": "abcdef12"}).encode()

    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        response, method, request_id = await server._handle_client_line(line, "", None)

    assert response["ok"] is False
    assert method == "unknown_method"
    assert request_id == "abcdef12"
    records = [r for r in caplog.records if r.message.startswith("daemon_api_request_complete")]
    assert len(records) == 1
    assert "method=unknown_method" in records[0].message
    assert "ok=False" in records[0].message
    assert "error=unknown_method" in records[0].message


@pytest.mark.asyncio
async def test_daemon_api_projects_recoverable_rpc_admission_without_internal_names() -> None:
    server = make_server()

    async def reject(_req: dict[str, object]) -> dict[str, object]:
        with rpc_scope(TelegramRpcSource.MCP_INTERACTIVE):
            raise RpcAdmissionSaturatedError(current_rpc_scope(), "internal queue detail")

    server._dispatch = reject  # type: ignore[method-assign]
    response, _method, _request_id = await server._handle_client_line(
        json.dumps({"method": "list_messages"}).encode(),
        "",
        None,
    )

    assert response == {
        "ok": False,
        "error": "telegram_rpc_busy",
        "message": "Telegram request capacity is currently busy; retry shortly or narrow the request.",
        "retryable": True,
        "required_action": "Retry shortly, or narrow the request scope.",
    }


@pytest.mark.asyncio
async def test_daemon_api_hides_scheduler_failure_details_from_not_ready_response() -> None:
    server = make_server()
    server._ready = False
    server.startup_detail = "Telegram service is temporarily unavailable; daemon is shutting down"

    response, _method, _request_id = await server._handle_client_line(
        json.dumps({"method": "list_messages"}).encode(),
        "",
        None,
    )

    assert response == {
        "ok": False,
        "error": "daemon_not_ready",
        "detail": "Telegram service is temporarily unavailable; daemon is shutting down",
    }
    assert all(term not in str(response).lower() for term in ("scheduler", "limiter", "queue"))


@pytest.mark.asyncio
async def test_daemon_api_projects_gate_admission_deferral_without_internal_names() -> None:
    """Translate the gate's public saturation outcome at the daemon boundary."""
    server = make_server()

    async def defer(_req: dict[str, object]) -> dict[str, object]:
        raise TelegramRpcAdmissionDeferred(
            retry_after_seconds=1,
            detail="interactive queue class admission saturation; retry in 1s",
        )

    server._dispatch = defer  # type: ignore[method-assign]
    response, _method, _request_id = await server._handle_client_line(
        json.dumps({"method": "list_messages"}).encode(),
        "",
        None,
    )

    assert response == {
        "ok": False,
        "error": "telegram_rpc_busy",
        "message": "Telegram request capacity is currently busy; retry shortly or narrow the request.",
        "retryable": True,
        "required_action": "Retry shortly, or narrow the request scope.",
    }


def _install_message_observation_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE nonchannel_message_deletions(message_id INTEGER PRIMARY KEY,deleted_at INTEGER NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS daemon_state(key TEXT PRIMARY KEY,value TEXT)")
    conn.execute(
        "CREATE TABLE message_observations(dialog_id INTEGER,message_id INTEGER,observation_order INTEGER NOT NULL,is_deleted INTEGER NOT NULL DEFAULT 0,source_rank INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID"
    )
    conn.execute(
        "CREATE TABLE message_fts_keys(id INTEGER PRIMARY KEY,dialog_id INTEGER,message_id INTEGER,UNIQUE(dialog_id,message_id))"
    )
    conn.execute(
        "CREATE TRIGGER message_fts_key_insert AFTER INSERT ON messages BEGIN INSERT INTO message_fts_keys(dialog_id,message_id) VALUES(NEW.dialog_id,NEW.message_id) ON CONFLICT(dialog_id,message_id) DO NOTHING; END"
    )


def _make_db(*, with_fts: bool = False, with_entities: bool = False, db_path: Path | None = None) -> sqlite3.Connection:
    """Return an in-memory SQLite connection with the required schema."""
    conn = _register_sqlite_connection(sqlite3.connect(":memory:" if db_path is None else db_path))
    conn.execute("CREATE TABLE daemon_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE recent_history_windows (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, oldest_at INTEGER, "
        "complete INTEGER NOT NULL, head INTEGER, PRIMARY KEY(account_id,dialog_id)) WITHOUT ROWID"
    )
    conn.execute(
        "CREATE TABLE retained_peer_identity (owner_account_id INTEGER, entity_id INTEGER, field TEXT, value TEXT)"
    )
    conn.execute(
        """
        CREATE TABLE synced_dialogs (
            dialog_id           INTEGER PRIMARY KEY,
            status              TEXT NOT NULL DEFAULT 'not_synced',
            history_depth_complete INTEGER NOT NULL DEFAULT 0,
            last_synced_at      INTEGER,
            last_event_at       INTEGER,
            last_delta_checked_at INTEGER,
            delta_refresh_requested_at INTEGER,
            delta_refresh_generation INTEGER NOT NULL DEFAULT 0,
            sync_progress       INTEGER DEFAULT 0,
            total_messages      INTEGER,
            access_lost_at      INTEGER,
            access_loss_scope TEXT,
            access_scope_observed_at INTEGER,
            access_loss_event_seq INTEGER,
            access_last_revalidated_at INTEGER,
            access_next_revalidate_at INTEGER,
            read_inbox_max_id   INTEGER,
            read_outbox_max_id  INTEGER,
            read_position_next_attempt_at INTEGER,
            read_position_attempt_count INTEGER NOT NULL DEFAULT 0,
            topic_attribution_version INTEGER NOT NULL DEFAULT 0,
            topic_attribution_state TEXT NOT NULL DEFAULT 'unknown',
            topic_attribution_observed_at INTEGER,
            topic_attribution_completed_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE full_history_enrollment (
            dialog_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),

            updated_at INTEGER NOT NULL
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE messages (
            dialog_id           INTEGER NOT NULL,
            message_id          INTEGER NOT NULL,
            sent_at             INTEGER NOT NULL,
            text                TEXT,
            sender_id           INTEGER,
            sender_first_name   TEXT,
            media_kind          TEXT,
            media_payload       TEXT,
            reply_to_msg_id     INTEGER,
            reply_to_peer_id    INTEGER,
            reply_count         INTEGER NOT NULL DEFAULT 0,
            forum_topic_id      INTEGER,
            is_deleted          INTEGER NOT NULL DEFAULT 0,
            deleted_at          INTEGER,
            edit_date           INTEGER,
            out                 INTEGER NOT NULL DEFAULT 0,
            is_service          INTEGER NOT NULL DEFAULT 0,
            post_author         TEXT,
            formatting_entities TEXT,
            service_action      TEXT,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.execute("CREATE INDEX idx_messages_dialog_sent ON messages(dialog_id, sent_at DESC)")
    conn.execute(
        """
        CREATE TABLE message_read_facts (
            dialog_id      INTEGER NOT NULL,
            message_id     INTEGER NOT NULL,
            read_at        INTEGER,
            checked_at     INTEGER NOT NULL,
            status         TEXT NOT NULL,
            reason         TEXT NOT NULL CHECK (reason IN (
                'resolved', 'date_omitted', 'message_not_read_yet', 'flood_wait',
                'transient', 'message_too_old', 'privacy_restricted',
                'not_mutual_contact', 'invalid_target', 'access_lost'
            )),
            next_attempt_at INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE INDEX idx_message_read_facts_checked
        ON message_read_facts(dialog_id, checked_at)
        """
    )
    conn.execute(
        """
        CREATE INDEX idx_message_read_facts_next_attempt
        ON message_read_facts(dialog_id, next_attempt_at)
        WHERE next_attempt_at IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_reactions (
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            emoji       TEXT NOT NULL,
            count       INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (dialog_id, message_id, emoji)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_reactions_freshness (
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            checked_at  INTEGER NOT NULL,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_versions (
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            version     INTEGER NOT NULL,
            old_text    TEXT,
            edit_date   INTEGER,
            PRIMARY KEY (dialog_id, message_id, version)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_transcriptions (
            dialog_id        INTEGER NOT NULL,
            message_id       INTEGER NOT NULL,
            text             TEXT NOT NULL CHECK (trim(text) <> ''),
            transcription_id INTEGER NOT NULL,
            received_at      INTEGER NOT NULL,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS topic_metadata (
            dialog_id           INTEGER NOT NULL,
            topic_id            INTEGER NOT NULL,
            title               TEXT NOT NULL,
            top_message_id      INTEGER,
            is_general          INTEGER NOT NULL DEFAULT 0,
            is_deleted          INTEGER NOT NULL DEFAULT 0,
            inaccessible_error  TEXT,
            inaccessible_at     INTEGER,
            updated_at          INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (dialog_id, topic_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entities (
            id              INTEGER PRIMARY KEY,
            type            TEXT NOT NULL,
            name            TEXT,
            username        TEXT,
            name_normalized TEXT,
            updated_at      INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dialogs (
            dialog_id   INTEGER PRIMARY KEY,
            name        TEXT,
            type        TEXT,
            members     INTEGER,
            created     INTEGER,
            username    TEXT,
            identity_observed_at INTEGER,
            identity_complete INTEGER NOT NULL DEFAULT 0,
            unread_mentions_count INTEGER NOT NULL DEFAULT 0,
            identity_source TEXT,
            top_message_id INTEGER,
            snapshot_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_forwards (
            dialog_id           INTEGER NOT NULL,
            message_id          INTEGER NOT NULL,
            fwd_from_peer_id    INTEGER,
            fwd_from_name       TEXT,
            fwd_date            INTEGER,
            fwd_channel_post    INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.executescript(
        """
        CREATE TABLE daemon_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            dialog_id INTEGER,
            occurred_at INTEGER NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE conversation_history_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            occurred_at INTEGER NOT NULL,
            dialog_id INTEGER NOT NULL,
            message_id INTEGER,
            version INTEGER,
            daemon_event_id INTEGER,
            reason_code TEXT,
            access_change_cause TEXT,
            actor_id INTEGER
        );
        CREATE UNIQUE INDEX sync_alert_deleted_source ON conversation_history_events(dialog_id, message_id) WHERE kind = 'deleted_message';
        CREATE UNIQUE INDEX sync_alert_edit_source ON conversation_history_events(dialog_id, message_id, version) WHERE kind = 'edit';
        CREATE UNIQUE INDEX sync_alert_access_source ON conversation_history_events(daemon_event_id) WHERE kind = 'access_lost';
        CREATE TRIGGER sync_alert_message_insert_deleted AFTER INSERT ON messages
        WHEN NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL BEGIN
            INSERT OR IGNORE INTO conversation_history_events(kind, occurred_at, dialog_id, message_id)
            VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
        END;
        CREATE TRIGGER sync_alert_message_delete_transition AFTER UPDATE OF is_deleted, deleted_at ON messages
        WHEN OLD.is_deleted = 0 AND NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL BEGIN
            INSERT OR IGNORE INTO conversation_history_events(kind, occurred_at, dialog_id, message_id)
            VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
        END;
        CREATE TRIGGER sync_alert_message_edit AFTER INSERT ON message_versions
        WHEN NEW.edit_date IS NOT NULL BEGIN
            INSERT INTO conversation_history_events(kind, occurred_at, dialog_id, message_id, version)
            VALUES ('edit', NEW.edit_date, NEW.dialog_id, NEW.message_id, NEW.version);
        END;
        CREATE TRIGGER sync_alert_access_lost AFTER INSERT ON daemon_events
        WHEN NEW.kind = 'access_lost' BEGIN
            INSERT INTO conversation_history_events(kind, occurred_at, dialog_id, daemon_event_id)
            VALUES ('access_lost', NEW.occurred_at, NEW.dialog_id, NEW.id);
        END;
        """
    )
    if with_fts:
        conn.execute(MESSAGES_FTS_DDL)
    install_dialog_directory_coverage_schema(conn)
    _install_message_observation_schema(conn)
    conn.execute("ALTER TABLE messages ADD COLUMN rich_message TEXT")
    conn.execute("ALTER TABLE messages ADD COLUMN formatting_text TEXT")
    conn.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL)")
    _apply_migration_84(conn, 83)
    conn.commit()
    return conn


def _make_db_with_dialogs(
    *, with_fts: bool = False, with_entities: bool = False, db_path: Path | None = None
) -> sqlite3.Connection:
    """_make_db() + dialogs table + 4 indexes (Phase 40 schema v17).

    The draft projection uses the current DDL: list_dialogs reads draft coverage,
    and a hand-written subset would diverge from the columns that code selects.
    """
    conn = _make_db(with_fts=with_fts, with_entities=with_entities, db_path=db_path)
    conn.execute(_DIALOG_FACT_OBSERVATIONS_DDL)
    conn.execute(_DRAFT_CURRENT_DDL)
    conn.execute(_DRAFT_SYNC_STATE_DDL)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dialog_message_bounds ("
        "dialog_id INTEGER PRIMARY KEY, first_message_at INTEGER NOT NULL, "
        "latest_message_id INTEGER NOT NULL, latest_sent_at INTEGER NOT NULL, "
        "latest_out INTEGER NOT NULL CHECK(latest_out IN (0,1))) WITHOUT ROWID"
    )
    conn.execute("DROP TABLE IF EXISTS dialogs")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dialogs (
            dialog_id               INTEGER PRIMARY KEY,
            name                    TEXT,
            type                    TEXT,
            archived                INTEGER NOT NULL DEFAULT 0,
            pinned                  INTEGER NOT NULL DEFAULT 0,
            members                 INTEGER,
            created                 INTEGER,
            joined_at               INTEGER,
            created_at              INTEGER,
            last_message_at         INTEGER,
            top_message_id          INTEGER,
            snapshot_at             INTEGER,
            needs_refresh           INTEGER NOT NULL DEFAULT 0,
            unread_mentions_count   INTEGER NOT NULL DEFAULT 0,
            unread_reactions_count  INTEGER NOT NULL DEFAULT 0,
            unread_count            INTEGER,
            unread_mark             INTEGER,
            unread_count_observed_at INTEGER,
            unread_mark_observed_at INTEGER,
            draft_text              TEXT,
            username                TEXT,
            identity_observed_at    INTEGER,
            identity_complete       INTEGER NOT NULL DEFAULT 0,
            identity_source         TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_type ON dialogs(type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_snapshot_at ON dialogs(snapshot_at)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS own_only_dialogs (
            dialog_id INTEGER PRIMARY KEY,
            inclusion_basis TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    install_dialog_directory_coverage_schema(conn)
    conn.commit()
    return conn


def _make_file_db_with_dialogs(tmp_path: Path) -> tuple[sqlite3.Connection, Path]:
    """Return a file-backed DB copied from the in-memory dialog test schema."""
    source_conn = _make_db_with_dialogs()
    db_path = tmp_path / "sync.db"
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    source_conn.backup(conn)
    return conn, db_path


def _make_db_with_activity() -> sqlite3.Connection:
    """_make_db() + v14/v15 activity_sync_state (Phase 999.1 and 999.1.1).

    Since v15 dropped activity_comments, this helper only layers the
    activity_sync_state table on top of the in-memory schema from _make_db().
    Tests that used to INSERT into activity_comments now INSERT into the
    messages table with out=1 — the unified write path post-Phase 999.1.1.
    """
    conn = _make_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS activity_sync_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    # Seed the three state rows (mirroring v14 migration seeds).
    conn.executemany(
        "INSERT OR IGNORE INTO activity_sync_state (key, value) VALUES (?, ?)",
        [
            ("backfill_complete", "0"),
            ("backfill_offset_id", "0"),
            ("last_sync_at", None),
        ],
    )
    # entities table (needed by LEFT JOIN entities in _get_my_recent_activity).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entities (
            id              INTEGER PRIMARY KEY,
            type            TEXT NOT NULL,
            name            TEXT,
            username        TEXT,
            name_normalized TEXT,
            updated_at      INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dialogs (
            dialog_id               INTEGER PRIMARY KEY,
            name                    TEXT,
            type                    TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_reply ON messages(dialog_id, reply_to_msg_id)")
    conn.commit()
    return conn


def _insert_synced_dialog(
    conn: sqlite3.Connection,
    dialog_id: int,
    **kwargs: Unpack[_InsertSyncedDialogKwargs],
) -> None:
    status = kwargs.get("status", "synced")
    enrollment_enabled = kwargs.get("enrollment_enabled", False)
    last_synced_at = kwargs.get("last_synced_at")
    last_event_at = kwargs.get("last_event_at")
    sync_progress = kwargs.get("sync_progress")
    total_messages = kwargs.get("total_messages")
    access_lost_at = kwargs.get("access_lost_at")
    conn.execute(
        "INSERT INTO synced_dialogs "
        "(dialog_id, status, last_synced_at, last_event_at, sync_progress, total_messages, access_lost_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (dialog_id, status, last_synced_at, last_event_at, sync_progress, total_messages, access_lost_at),
    )
    if status == "synced":
        conn.execute("UPDATE synced_dialogs SET history_depth_complete=1 WHERE dialog_id=?", (dialog_id,))
    seed_full_history_enrollment(conn, dialog_id, enabled=enrollment_enabled)
    conn.commit()


def _seed_dialog_row(
    conn: sqlite3.Connection,
    dialog_id: int,
    **kwargs: Unpack[_SeedDialogRowKwargs],
) -> None:
    """Insert a row into the dialogs table (Phase 44 test helper)."""
    name = kwargs.get("name", "Dialog")
    type_ = kwargs.get("type_", "user")
    archived = kwargs.get("archived", 0)
    pinned = kwargs.get("pinned", 0)
    members = kwargs.get("members")
    created = kwargs.get("created")
    last_message_at = kwargs.get("last_message_at")
    snapshot_at = kwargs.get("snapshot_at", 1700000000)
    needs_refresh = kwargs.get("needs_refresh", 0)
    unread_mentions_count = kwargs.get("unread_mentions_count", 0)
    unread_reactions_count = kwargs.get("unread_reactions_count", 0)
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type, archived, pinned, members, created, "
        "last_message_at, snapshot_at, needs_refresh, unread_mentions_count, "
        "unread_reactions_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            dialog_id,
            name,
            type_,
            archived,
            pinned,
            members,
            created,
            last_message_at,
            snapshot_at,
            needs_refresh,
            unread_mentions_count,
            unread_reactions_count,
        ),
    )
    conn.commit()


def _mark_directory_omitted(conn: sqlite3.Connection, dialog_id: int) -> None:
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE dialog_directory_publication SET account_id=42 WHERE singleton=1")
    conn.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES(42,?,'not_returned','completed_directory',100,1)",
        (dialog_id,),
    )
    conn.commit()


def _publish_test_dialog_directory(
    conn: sqlite3.Connection,
    *,
    completed_at: int | None = None,
    started_at: int | None = None,
    refresh_status: str = "complete",
) -> None:
    """Mark the current test directory snapshot as published."""
    install_dialog_directory_coverage_schema(conn)
    started_at = int(time.time()) - 1 if started_at is None else started_at
    if completed_at is None:
        completed_at = started_at
    conn.execute(
        "UPDATE dialogs SET identity_complete=1, identity_observed_at=?, identity_source='directory'",
        (started_at,),
    )
    conn.execute(
        "UPDATE dialog_directory_publication SET generation=?, observation_started_at=?, "
        "observation_completed_at=? WHERE singleton=1",
        (1, started_at, completed_at),
    )
    conn.execute(
        "UPDATE dialog_directory_state SET status=?, ordinary_status=?, pinned_main_status=?, "
        "pinned_archive_status=?, observation_started_at=?, reason=NULL WHERE singleton=1",
        (refresh_status, refresh_status, refresh_status, refresh_status, started_at),
    )
    conn.commit()


def _insert_message_version(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    version: int,
    **kwargs: Unpack[_InsertMessageVersionKwargs],
) -> None:
    old_text = kwargs.get("old_text", "old text")
    edit_date = kwargs.get("edit_date", 1700000000)
    conn.execute(
        "INSERT INTO message_versions (dialog_id, message_id, version, old_text, edit_date) VALUES (?, ?, ?, ?, ?)",
        (dialog_id, message_id, version, old_text, edit_date),
    )
    conn.commit()


def _insert_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    **kwargs: Unpack[_InsertMessageKwargs],
) -> None:
    text = kwargs.get("text", "test message")
    sent_at = kwargs.get("sent_at", 1700000000)
    sender_first_name = kwargs.get("sender_first_name", "Alice")
    sender_id = kwargs.get("sender_id")
    forum_topic_id = kwargs.get("forum_topic_id")
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_first_name, sender_id, forum_topic_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (dialog_id, message_id, sent_at, text, sender_first_name, sender_id, forum_topic_id),
    )
    conn.commit()


def _insert_topic_metadata(
    conn: sqlite3.Connection,
    dialog_id: int,
    topic_id: int,
    title: str,
) -> None:
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title) VALUES (?, ?, ?)",
        (dialog_id, topic_id, title),
    )
    conn.commit()


def _make_db_with_topics() -> sqlite3.Connection:
    """Use the canonical topic receipt schema, without enabling fixture write guards."""
    conn = _register_sqlite_connection(sqlite3.connect(":memory:"))
    _apply_migrations(conn)
    return conn


# ---------------------------------------------------------------------------
# get_daemon_socket_path
# ---------------------------------------------------------------------------


def test_get_daemon_socket_path(tmp_path: Path) -> None:
    """get_daemon_socket_path returns a path ending in daemon.sock."""
    path = get_daemon_socket_path(tmp_path)
    assert path.name == "daemon.sock", f"Expected daemon.sock, got {path.name}"


def test_get_daemon_socket_path_uses_explicit_state_dir(tmp_path: Path) -> None:
    """The path helper is pure; composition roots provide the state directory."""
    state_dir = tmp_path / "state"

    assert get_daemon_socket_path(state_dir) == state_dir / "daemon.sock"


# ---------------------------------------------------------------------------
# list_messages — from sync.db
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_from_db() -> None:
    """list_messages with synced dialog returns messages from sync.db, no client call."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1, status="synced")
    _insert_message(conn, 1, 100, text="Hello from DB")

    client = _TestClient()
    client.iter_messages = AsyncMock()
    server = make_server(conn, client)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )

    result, _, _ = await server._handle_client_line(
        json.dumps({"method": "list_messages", "dialog_id": 1, "limit": 10, "message_state": "sent"}).encode(),
        "",
        None,
    )

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    assert result["data"]["source"] == "sync_db"
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["message_id"] == 100
    assert messages[0]["text"] == "Hello from DB"
    # Client must NOT be called for synced dialogs
    _assert_not_called(client.iter_messages)


# ---------------------------------------------------------------------------
# list_messages — locally retained history without enrollment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_without_sync_row_reads_retained_messages() -> None:
    """A missing sync row does not hide retained messages or authorize acquisition."""
    conn = _make_db()
    _insert_message(conn, 2, 200, text="Retained message")
    client = _TestClient()
    client.iter_messages = MagicMock(side_effect=AssertionError("local history must not fetch"))
    server = make_server(conn, client)

    result = await server._list_messages({"dialog_id": 2, "limit": 10, "message_state": "sent"})

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    assert result["data"]["source"] == "sync_db"
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["message_id"] == 200
    client.iter_messages.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_uncached_list_messages_does_not_acquire() -> None:
    conn = _make_db()
    client = _TestClient()
    client.iter_messages = MagicMock(side_effect=AssertionError("local history must not fetch"))
    server = make_server(conn, client)

    result = await server._dispatch({"method": "list_messages", "dialog_id": 2, "limit": 10, "message_state": "sent"})

    assert result["ok"] is True
    assert _response_data(result)["source"] == "sync_db"
    assert _response_data(result)["messages"] == []
    client.iter_messages.assert_not_called()


@pytest.mark.asyncio
async def test_list_messages_context_window_own_only_uses_retained_neighbors() -> None:
    """Own-message coverage still permits a bounded local context window."""
    DIALOG_ID = 7005

    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="own_only")
    _insert_message(conn, DIALOG_ID, 10, text="anchor")
    _insert_message(conn, DIALOG_ID, 11, text="tail")
    client = _TestClient()
    client.get_input_entity = AsyncMock(side_effect=AssertionError("context must remain local"))
    client.get_messages = AsyncMock(side_effect=AssertionError("context must remain local"))
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "context_message_id": 10, "context_size": 4, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert result["data"]["source"] == "sync_db"
    assert [m["message_id"] for m in _response_messages(result)] == [10, 11]
    client.get_input_entity.assert_not_called()
    client.get_messages.assert_not_called()


# ---------------------------------------------------------------------------
# list_messages — name resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_name_resolution() -> None:
    """Natural names resolve from the published canonical dialog directory."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 123, name="Alice", type_="user")
    _seed_dialog_row(conn, 456, name="Other", type_="user")
    _publish_test_dialog_directory(conn)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("natural names must not use exact get_entity"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("natural names must stay local"))

    async def _empty_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        del args, kwargs
        if False:
            yield None

    client.iter_messages = _empty_messages
    server = make_server(conn, client)

    result = await server._list_messages({"dialog": "Alice", "limit": 10})

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("message_state", ["draft", "all"])
async def test_draft_bearing_natural_reads_stay_local(message_state: str) -> None:
    """Draft-bearing reads must not resolve a local selector through Telegram."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 123, name="Alice", type_="user")
    _publish_test_dialog_directory(conn)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("draft selector must stay local"))
    client.iter_messages = AsyncMock(side_effect=AssertionError("draft-bearing read must not fetch history"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("draft selector must stay local"))
    server = make_server(conn, client)

    result = await server._list_messages({"dialog": "Alice", "message_state": message_state})

    assert result["ok"] is True
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(AsyncMock, client.iter_messages).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


# ---------------------------------------------------------------------------
# list_messages — name resolution not found
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_name_resolution_not_found() -> None:
    """list_messages returns error when dialog name cannot be resolved."""
    # Use _make_db_with_dialogs() — dialogs table exists since schema v17 (Phase 41)
    # and is always present in production. Step 2.5 queries this table.
    conn = _make_db_with_dialogs()

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError("Not found"))

    client.iter_dialogs = MagicMock(side_effect=AssertionError("natural names must stay local"))
    server = make_server(conn, client)

    result = await server._list_messages({"dialog": "nonexistent", "limit": 10})

    assert result["ok"] is False
    assert result["error"] == "dialog_directory_incomplete"
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coverage_state", "expected_error", "expected_status"),
    [
        pytest.param("never", "dialog_directory_incomplete", "never"),
        pytest.param("in_progress", "dialog_directory_incomplete", "in_progress"),
        pytest.param("stale", "stale_local_directory", "stale"),
        pytest.param("complete", "dialog_not_found", "complete"),
    ],
)
async def test_local_name_miss_reports_directory_coverage(
    coverage_state: str,
    expected_error: str,
    expected_status: str,
) -> None:
    conn = _make_db_with_dialogs()
    if coverage_state == "in_progress":
        conn.execute(
            "UPDATE dialog_directory_state SET status='in_progress', observation_started_at=?, reason=NULL "
            "WHERE singleton=1",
            (int(time.time()),),
        )
        conn.commit()
    elif coverage_state == "stale":
        _publish_test_dialog_directory(conn, started_at=int(time.time()) - 901)
    elif coverage_state == "complete":
        _publish_test_dialog_directory(conn)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("natural names must stay local"))
    result = await make_server(conn, client)._resolve_dialog_id(required_dialog_selector(dialog="missing"))

    assert isinstance(result, dict)
    assert result["error"] == expected_error
    assert cast(dict[str, object], result["directory_coverage"])["status"] == expected_status
    client.iter_dialogs.assert_not_called()


# ---------------------------------------------------------------------------
# list_messages — missing dialog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_missing_dialog() -> None:
    """list_messages with no dialog_id and no dialog string returns missing_dialog error."""
    server = make_server()

    result = await server._list_messages({})

    assert result["ok"] is False
    assert result["error"] == "missing_dialog"


# ---------------------------------------------------------------------------
# search_messages — FTS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_messages_fts() -> None:
    """search_messages stems query and runs FTS MATCH, returning matching messages."""
    conn = _make_db(with_fts=True)
    _insert_synced_dialog(conn, 1, status="synced")
    _insert_message(conn, 1, 100, text="написал сообщение")

    # Populate FTS table
    stemmed = stem_text("написал сообщение")
    conn.execute(
        "INSERT INTO messages_fts(dialog_id, message_id, stemmed_text) VALUES (?, ?, ?)",
        (1, 100, stemmed),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"dialog_id": 1, "query": "написали", "limit": 10})

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    messages = _response_messages(result)
    assert len(messages) >= 1, "FTS must find morphological match"
    assert messages[0]["message_id"] == 100


@pytest.mark.asyncio
async def test_search_messages_keeps_raw_text_while_list_projects_hidden_links() -> None:
    """Search rows stay plain while the authoritative list body renders links."""
    conn = _make_db(with_fts=True)
    conn.execute(
        """
        CREATE TABLE message_entities (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            offset INTEGER NOT NULL,
            length INTEGER NOT NULL,
            type TEXT NOT NULL,
            value TEXT
        )
        """
    )
    _insert_synced_dialog(conn, 1, status="synced")
    raw_text = ("prefix " * 18) + "needle" + (" tail" * 24)
    _insert_message(conn, 1, 100, text=raw_text)
    link_offset = raw_text.index("needle")
    conn.execute(
        "INSERT INTO message_entities VALUES (?, ?, ?, ?, 'text_url', ?)",
        (1, 100, link_offset, len("needle"), "https://example.test/hidden"),
    )
    conn.execute(
        "INSERT INTO messages_fts(dialog_id, message_id, stemmed_text) VALUES (?, ?, ?)",
        (1, 100, stem_text(raw_text)),
    )
    conn.commit()

    server = make_server(conn)
    search_result = await server._search_messages({"dialog_id": 1, "query": "needle", "limit": 10})
    search_message = _response_messages(search_result)[0]
    assert search_message["text"] == raw_text

    list_result = await server._list_messages({"dialog_id": 1, "limit": 10})
    list_message = _response_messages(list_result)[0]
    expected_text = ("prefix " * 18) + "[needle](https://example.test/hidden)" + (" tail" * 24)
    assert list_message["text"] == expected_text


# ---------------------------------------------------------------------------
# search_messages — queries without searchable tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "  ", "!!! ???", "😀👍"])
async def test_search_messages_without_searchable_tokens(query: str) -> None:
    """search_messages rejects queries that cannot produce an indexed token."""
    server = make_server(_make_db(with_fts=True))
    result = await server._search_messages({"dialog_id": 1, "query": query, "limit": 10})

    assert result == {
        "ok": False,
        "error": "invalid_query",
        "message": (
            "query must contain at least one Cyrillic or Latin letter or ASCII digit. "
            "Action: pass a searchable query, or use list_messages."
        ),
    }


# ---------------------------------------------------------------------------
# search_messages — name resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_messages_name_resolution() -> None:
    """search_messages resolves a natural name from the local canonical directory."""
    conn = _make_db_with_dialogs(with_fts=True)
    _seed_dialog_row(conn, 123, name="Alice", type_="user")
    _seed_dialog_row(conn, 456, name="Other", type_="user")
    _publish_test_dialog_directory(conn)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("natural names must not use exact get_entity"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("natural names must stay local"))
    server = make_server(conn, client)

    result = await server._search_messages({"dialog": "Alice", "query": "hello"})

    assert result["ok"] is True
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


# ---------------------------------------------------------------------------
# search_messages — global mode (no dialog)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_messages_global_searches_all_dialogs() -> None:
    """search_messages with no dialog searches across all synced dialogs."""
    conn = _make_db(with_fts=True, with_entities=True)
    _insert_synced_dialog(conn, 1, status="synced")
    _insert_synced_dialog(conn, 2, status="synced")
    _insert_message(conn, 1, 10, text="написал сообщение")
    _insert_message(conn, 2, 20, text="написали письмо")
    _insert_entity(conn, 1, name="Dialog One")
    _insert_entity(conn, 2, name="Dialog Two")

    for dialog_id, message_id, text in [(1, 10, "написал сообщение"), (2, 20, "написали письмо")]:
        stemmed = stem_text(text)
        conn.execute(
            "INSERT INTO messages_fts(dialog_id, message_id, stemmed_text) VALUES (?, ?, ?)",
            (dialog_id, message_id, stemmed),
        )
    conn.commit()

    client = _TestClient()
    client.iter_messages = MagicMock(side_effect=AssertionError("local search must not fetch Telegram"))
    server = make_server(conn, client)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    result = await server._search_messages({"query": "написали", "limit": 10})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 2
    dialog_ids = {m["dialog_id"] for m in messages}
    assert dialog_ids == {1, 2}
    dialog_names = {m["dialog_name"] for m in messages}
    assert dialog_names == {"Dialog One", "Dialog Two"}
    client.iter_messages.assert_not_called()


@pytest.mark.asyncio
async def test_global_search_batches_facts_for_twenty_dialogs() -> None:
    conn = _make_db(with_fts=True, with_entities=True)
    for dialog_id in range(1, 21):
        _insert_synced_dialog(conn, dialog_id)
        _insert_message(conn, dialog_id, 7, text="searchterm")
        _insert_entity(conn, dialog_id, name=f"Dialog {dialog_id}")
        conn.execute(
            "INSERT INTO messages_fts(dialog_id,message_id,stemmed_text) VALUES (?,?,?)",
            (dialog_id, 7, stem_text("searchterm")),
        )
    conn.commit()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    result = await make_server(conn)._search_messages({"query": "searchterm", "limit": 20})
    conn.set_trace_callback(None)
    assert result["ok"] is True
    assert {item["dialog_id"] for item in _response_messages(result)} == set(range(1, 21))
    assert sum("WITH keys AS MATERIALIZED" in query for query in queries) <= 5
    assert sum("WITH ids AS MATERIALIZED" in query for query in queries) <= 1


@pytest.mark.asyncio
async def test_search_messages_global_dialog_name_fallback() -> None:
    """Global search falls back to string dialog_id when entity has no name."""
    conn = _make_db(with_fts=True, with_entities=True)
    _insert_synced_dialog(conn, 99, status="synced")
    _insert_message(conn, 99, 5, text="тест")
    stemmed = stem_text("тест")
    conn.execute(
        "INSERT INTO messages_fts(dialog_id, message_id, stemmed_text) VALUES (99, 5, ?)",
        (stemmed,),
    )
    conn.commit()
    # No entity row for dialog 99 — COALESCE should return '99'

    server = make_server(conn)
    result = await server._search_messages({"query": "тест", "limit": 10})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["dialog_name"] == "99"
    assert messages[0]["dialog_id"] == 99


@pytest.mark.asyncio
async def test_search_messages_global_navigation_token_uses_dialog_id_zero() -> None:
    """Global search next_navigation token encodes dialog_id=0."""
    from mcp_telegram.pagination import decode_navigation_token

    conn = _make_db(with_fts=True, with_entities=True)
    _insert_synced_dialog(conn, 1, status="synced")
    for msg_id in range(1, 6):
        _insert_message(conn, 1, msg_id, text="слово")
        conn.execute(
            "INSERT INTO messages_fts(dialog_id, message_id, stemmed_text) VALUES (1, ?, ?)",
            (msg_id, stem_text("слово")),
        )
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"query": "слово", "limit": 3})

    assert result["ok"] is True
    next_nav = result["data"]["next_navigation"]
    assert next_nav is not None
    nav = decode_navigation_token(next_nav)
    assert nav.dialog_id == 0


# ---------------------------------------------------------------------------
# _classify_dialog_type unit tests
# ---------------------------------------------------------------------------


def test_classify_dialog_type_forum() -> None:
    from telethon.tl.types import Channel  # type: ignore[import-untyped]

    entity = Channel.__new__(Channel)
    entity.megagroup = True
    entity.forum = True
    entity.broadcast = False
    assert classify_dialog_type(entity) == DialogType.FORUM


def test_classify_dialog_type_group() -> None:
    from telethon.tl.types import Channel  # type: ignore[import-untyped]

    entity = Channel.__new__(Channel)
    entity.megagroup = True
    entity.forum = False
    entity.broadcast = False
    # megagroup (not forum) → SUPERGROUP under the canonical vocabulary
    assert classify_dialog_type(entity) == DialogType.SUPERGROUP


def test_classify_dialog_type_channel_broadcast() -> None:
    from telethon.tl.types import Channel  # type: ignore[import-untyped]

    entity = Channel.__new__(Channel)
    entity.broadcast = True
    entity.megagroup = False
    entity.forum = False
    assert classify_dialog_type(entity) == DialogType.CHANNEL


def test_classify_dialog_type_bot() -> None:
    entity = MagicMock()
    entity.first_name = "BotFather"
    entity.bot = True
    assert classify_dialog_type(entity) == DialogType.BOT


def test_classify_dialog_type_user() -> None:
    entity = MagicMock()
    entity.first_name = "Alice"
    entity.bot = False
    assert classify_dialog_type(entity) == DialogType.USER


def test_classify_dialog_type_chat() -> None:
    from telethon.tl.types import Chat  # type: ignore[import-untyped]

    entity = Chat.__new__(Chat)
    # legacy basic group (Chat) → GROUP under the canonical vocabulary
    assert classify_dialog_type(entity) == DialogType.GROUP


def test_classify_dialog_type_none() -> None:
    assert classify_dialog_type(None) == DialogType.UNKNOWN


# ---------------------------------------------------------------------------
# list_dialogs — sync_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_dialogs_sync_status_via_sql() -> None:
    """list_dialogs returns correct sync_status for each dialog via SQL path."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Chat One", type_="User", archived=True)
    _seed_dialog_row(conn, 2, name="Chat Two", type_="Channel")
    _insert_synced_dialog(conn, 1, status="synced")
    # dialog_id=2 not in synced_dialogs — should default to "not_synced"

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})

    assert result["ok"] is True
    dialogs = result["data"]["dialogs"]
    assert len(dialogs) == 2

    by_id = {d["id"]: d for d in dialogs}
    assert by_id[1]["history_sync_state"] == "complete_as_of_last_sync"
    assert by_id[1]["archived"] is True
    assert by_id[2]["history_sync_state"] == "not_synced"
    assert by_id[2]["archived"] is False
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_respects_limit_after_projection() -> None:
    """list_dialogs applies limit to the final agent-visible projection."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Chat One", type_="User", last_message_at=300)
    _seed_dialog_row(conn, 2, name="Chat Two", type_="User", last_message_at=200)
    _seed_dialog_row(conn, 3, name="Chat Three", type_="User", last_message_at=100)
    server = make_server(conn)

    result = await server._list_dialogs({"limit": 1})

    assert result["ok"] is True
    dialogs = result["data"]["dialogs"]
    assert len(dialogs) == 1
    assert dialogs[0]["id"] == 1


@pytest.mark.asyncio
async def test_list_dialogs_limits_expensive_projection_after_folder_and_name_filter(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    for dialog_id in range(1, 21):
        _seed_dialog_row(conn, dialog_id, name=f"Example {dialog_id}", type_="User", last_message_at=1000 - dialog_id)
    seed_folder_snapshot(conn, [(3, "Work")], [(3, 19), (3, 20)])
    server = make_server(conn)
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    result = server._get_reading_service()._list_dialogs_sync(
        conn,
        server._get_reading_service().directory_request(
            {"folder_id": 3, "filter": "Example", "limit": 1}, account_id=42, folder_snapshot_stale_after_seconds=900
        ),
    )
    conn.set_trace_callback(None)
    dialogs = cast(list[dict[str, object]], _response_data(result)["dialogs"])
    assert [item["id"] for item in dialogs] == [19]
    aggregate = [query for query in queries if "FROM messages" in query and "AS local_message_count" in query]
    assert len(aggregate) == 1 and "json_each('[19]')" in aggregate[0]
    assert sum("FROM scheduled_reconciliation_state WHERE dialog_id=" in query for query in queries) == 0

    service = server._get_reading_service()
    for folder_id, limit in (("3", "1"), (3, True), (3.0, 1.8), (3, [])):
        request = service.directory_request(
            {"folder_id": folder_id, "filter": "Example", "limit": limit},
            account_id=42,
            folder_snapshot_stale_after_seconds=900,
        )
        result = service._list_dialogs_sync(conn, request)
        dialogs = cast(list[dict[str, object]], _response_data(result)["dialogs"])
        assert [item["id"] for item in dialogs] == ([19, 20] if limit == [] else [19])


@pytest.mark.asyncio
async def test_list_dialogs_keeps_reader_folder_snapshot_after_concurrent_change(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    _seed_dialog_row(conn, 1, name="First", type_="User", last_message_at=20)
    _seed_dialog_row(conn, 2, name="Second", type_="User", last_message_at=10)
    seed_folder_snapshot(conn, [(3, "Work")], [(3, 1), (3, 2)])
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    service = server._get_reading_service()
    original = service.list_dialogs

    async def list_then_change(req: DirectoryRequest | DirectoryRejectedRequest) -> dict:
        result = await original(req)
        seed_folder_snapshot(conn, [(3, "Work")], [(3, 2)])
        conn.commit()
        return result

    service.list_dialogs = list_then_change  # type: ignore[method-assign]
    result = await server._list_dialogs({"folder_id": 3, "limit": 1})
    dialogs = cast(list[dict[str, object]], _response_data(result)["dialogs"])
    assert [item["id"] for item in dialogs] == [1]
    assert dialogs[0]["folder_ids"] == [3]


@pytest.mark.asyncio
async def test_list_dialogs_serves_preserved_folder_snapshot_without_refresh(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    _seed_dialog_row(conn, 123, name="Fixture Person", type_="User")
    seed_folder_snapshot(conn, [(3, "Old")], [(3, 123)])
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    result = await server._list_dialogs({})

    assert result["ok"] is True
    dialogs = cast(list[dict[str, object]], _response_data(result)["dialogs"])
    assert len(dialogs) == 1
    assert dialogs[0]["folder_ids"] == [3]
    assert dialogs[0]["folders"] == [{"id": 3, "title": "Old"}]
    response_data = cast(dict[str, object], _response_data(result))
    snapshot = cast(dict[str, object], response_data["folder_snapshot"])
    assert snapshot["status"] == "unavailable"


@pytest.mark.asyncio
async def test_list_folders_includes_canonical_directory_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.folders.sqlite_repository import SQLiteFolderSnapshotRepository

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    seed_folder_snapshot(conn, [(3, "Work")], [])
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))

    calls = 0
    original = SQLiteFolderSnapshotRepository.read_catalog_version

    def counted(repository: SQLiteFolderSnapshotRepository) -> tuple[int | None, int, str | None, bool]:
        nonlocal calls
        calls += 1
        return original(repository)

    monkeypatch.setattr(SQLiteFolderSnapshotRepository, "read_catalog_version", counted)
    with patch("mcp_telegram.dialog_directory_coverage.time.time", return_value=1700000000):
        result = await server._dispatch({"method": "list_folders"})
        expected = read_dialog_directory_coverage(conn).to_wire()

    assert calls == 1
    assert result["ok"] is True
    data = cast(dict[str, object], _response_data(result))
    assert data["directory_coverage"] == expected
    snapshot = cast(dict[str, object], data["folder_snapshot"])
    assert snapshot["generation"] == 1 and snapshot["completed_at"] == 1
    assert snapshot["status"] == "unavailable" and snapshot["complete"] is False
    folders = cast(list[dict[str, object]], data["folders"])
    assert len(folders) == 1 and folders[0]["dialog_count"] == 0
    assert folders[0]["unknown_membership_count"] == 0


@pytest.mark.asyncio
async def test_folder_overview_rejects_foreign_owner_before_reprojection(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    seed_folder_snapshot(conn, [(3, "Empty")], [])
    server = make_server(conn)
    server.self_id = 43
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 43, 2, 99))
    with patch.object(server, "_reproject_due_folder_memberships", new_callable=AsyncMock) as reproject:
        result = await server._list_folders({})
    assert result["error"] == "account_unverified"
    reproject.assert_not_awaited()
    conn.close()


@pytest.mark.asyncio
async def test_folder_overview_owner_read_does_not_block_and_fences_reprojection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from mcp_telegram.folders.sqlite_repository import SQLiteFolderSnapshotRepository

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    seed_folder_snapshot(conn, [(3, "Empty")], [])
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    started, release = threading.Event(), threading.Event()
    original = SQLiteFolderSnapshotRepository.read_snapshot_revision

    def blocked(
        repository: SQLiteFolderSnapshotRepository,
    ) -> tuple[int | None, int | None, str | None, int | None] | None:
        started.set()
        assert release.wait(10)
        return original(repository)

    monkeypatch.setattr(SQLiteFolderSnapshotRepository, "read_snapshot_revision", blocked)
    with patch.object(server, "_reproject_due_folder_memberships", new_callable=AsyncMock) as reproject:
        request = asyncio.create_task(server._dispatch({"method": "list_folders"}))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            result = await asyncio.wait_for(server._dispatch({"method": "get_sync_status", "dialog_id": 123}), 5)
            assert result["ok"] is True
            server.self_id = 43
            release.set()
            assert (await request)["error"] == "account_unverified"
            reproject.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)
            await server.shutdown()
            conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_folder_overview_background_read_is_fenced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    import threading

    import mcp_telegram.daemon_api as daemon_api

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    seed_folder_snapshot(conn, [(3, "Empty")], [])
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    started, release = threading.Event(), threading.Event()
    original = daemon_api.folder_summaries

    def blocked(reader: sqlite3.Connection, *, account_id: int | None) -> list[dict[str, object]]:
        started.set()
        assert release.wait(10)
        return original(reader, account_id=account_id)

    monkeypatch.setattr(daemon_api, "folder_summaries", blocked)
    request = asyncio.create_task(server._dispatch({"method": "list_folders"}))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if cancel:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert server._selector_read_tasks
        else:
            server.self_id = 43
        result = await asyncio.wait_for(server._dispatch({"method": "get_sync_status", "dialog_id": 123}), 5)
        assert result["ok"] is True
        release.set()
        if not cancel:
            assert (await request)["error"] == "account_unverified"
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await server.shutdown()
        conn.close()


@pytest.mark.asyncio
async def test_list_dialogs_with_folder_filter_uses_preserved_snapshot(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    _seed_dialog_row(conn, 123, name="Fixture Person", type_="User")
    seed_folder_snapshot(conn, [(3, "Old")], [(3, 123)])
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    result = await server._list_dialogs({"folder_id": 3})

    assert result["ok"] is True
    dialogs = cast(list[dict[str, object]], _response_data(result)["dialogs"])
    assert len(dialogs) == 1
    assert dialogs[0]["folder_ids"] == [3]
    assert dialogs[0]["folders"] == [{"id": 3, "title": "Old"}]


@pytest.mark.asyncio
async def test_list_dialogs_archive_folder_uses_canonical_archive_facts(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    _seed_dialog_row(conn, 1, name="Archived", type_="User", archived=True)
    _seed_dialog_row(conn, 2, name="Main", type_="User", archived=False)
    conn.execute("INSERT INTO dialog_directory_facts VALUES (1,NULL,1,NULL,NULL,NULL)")
    conn.execute("INSERT INTO dialog_directory_facts VALUES (2,NULL,0,NULL,NULL,NULL)")
    server = make_server(conn)

    result = await server._list_dialogs({"folder_id": 1})

    data = cast(dict[str, object], _response_data(result))
    assert [dialog["id"] for dialog in cast(list[dict[str, object]], data["dialogs"])] == [1]
    assert data["folder_membership_unknown_count"] == 0


@pytest.mark.asyncio
async def test_list_dialogs_ignore_pinned_keeps_archive_only_pin(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    _seed_dialog_row(conn, 1, name="Archived", type_="User", pinned=0)
    conn.execute("INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (1,1,0)")
    server = make_server(conn)

    result = await server._list_dialogs({"ignore_pinned": True})

    assert result["ok"] is True
    assert [dialog["id"] for dialog in cast(list[dict[str, object]], _response_data(result)["dialogs"])] == [1]


@pytest.mark.asyncio
async def test_list_dialogs_file_db_uses_threaded_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _db_path = _make_file_db_with_dialogs(tmp_path)
    _seed_dialog_row(conn, 101, name="Threaded", type_="user", last_message_at=100)
    server = make_server(conn)

    called = False

    async def _same_thread_to_thread(func: object, *args: object, **kwargs: object) -> object:
        nonlocal called
        called = True
        return cast(Callable[..., object], func)(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _same_thread_to_thread)

    result = await server._list_dialogs({})

    assert called is True
    dialogs = cast(list[dict[str, object]], result["data"]["dialogs"])
    assert dialogs[0]["name"] == "Threaded"


@pytest.mark.asyncio
async def test_list_dialogs_memory_db_uses_direct_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 101, name="Memory", type_="user", last_message_at=100)
    server = make_server(conn)

    async def _unexpected_to_thread(*args: object, **kwargs: object) -> object:
        raise AssertionError("in-memory list_dialogs must not use asyncio.to_thread")

    monkeypatch.setattr(asyncio, "to_thread", _unexpected_to_thread)

    result = await server._list_dialogs({})

    dialogs = cast(list[dict[str, object]], result["data"]["dialogs"])
    assert dialogs[0]["name"] == "Memory"


@pytest.mark.asyncio
async def test_list_dialogs_filter_substring_latinized_sql() -> None:
    """filter='женск' matches 'KS x Женские сезоны' via Python fuzzy pass on SQL result set."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="KS x Женские сезоны", type_="Chat")
    _seed_dialog_row(conn, 2, name="Random Chat", type_="Chat")
    _seed_dialog_row(conn, 3, name="Golang Дайджест", type_="Chat")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    out = await server._list_dialogs({"filter": "женск"})
    names = {d["name"] for d in out["data"]["dialogs"]}
    assert "KS x Женские сезоны" in names
    assert "Random Chat" not in names
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_filter_acronym_sql() -> None:
    """filter='ЖС' matches 'KS x Женские Сезоны' via Python acronym pass on SQL result set."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="KS x Женские Сезоны", type_="Chat")
    _seed_dialog_row(conn, 2, name="Random Channel", type_="Channel")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    out = await server._list_dialogs({"filter": "ЖС"})
    names = {d["name"] for d in out["data"]["dialogs"]}
    assert names == {"KS x Женские Сезоны"}
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_filter_empty_and_none_are_noop_sql() -> None:
    """Missing filter / empty string must NOT filter anything (backward-compat, SQL path)."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Alpha", type_="Chat")
    _seed_dialog_row(conn, 2, name="Beta", type_="Chat")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))

    for req in ({}, {"filter": None}, {"filter": "   "}):
        server = make_server(conn, client)
        out = await server._list_dialogs(cast(dict[str, object], req))
        assert len(out["data"]["dialogs"]) == 2, req
    cast(MagicMock, client.iter_dialogs).assert_not_called()


# ---------------------------------------------------------------------------
# Phase 44 ListDialogs SQL migration — new tests (RED bar before Task 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_dialogs_sql_only_no_iter_dialogs() -> None:
    """Test A: pure SQL path — iter_dialogs must never be called."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="User Chat", type_="User")
    _seed_dialog_row(conn, 2, name="My Channel", type_="Channel")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    assert len(result["data"]["dialogs"]) == 2
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_filter_substring_sql_pushdown() -> None:
    """Test B: ASCII substring filter pushes down to SQL LIKE."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="KS x Женские сезоны", type_="Chat")
    _seed_dialog_row(conn, 2, name="Random Chat", type_="Chat")
    _seed_dialog_row(conn, 3, name="Golang Дайджест", type_="Chat")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    out = await server._list_dialogs({"filter": "женск"})
    assert out["ok"] is True
    names = {d["name"] for d in out["data"]["dialogs"]}
    assert names == {"KS x Женские сезоны"}
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_filter_cyrillic_acronym_on_full_set() -> None:
    """Test C: Cyrillic filter skips LIKE (name_pat=None) — Python acronym pass runs on full set."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="KS x Женские Сезоны", type_="Chat")
    _seed_dialog_row(conn, 2, name="Random Channel", type_="Channel")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    out = await server._list_dialogs({"filter": "ЖС"})
    assert out["ok"] is True
    names = {d["name"] for d in out["data"]["dialogs"]}
    assert names == {"KS x Женские Сезоны"}
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_filter_ascii_acronym_falls_back_when_like_empty() -> None:
    """Test C2: ASCII acronym 'KJ' matches 'Kitchen Journal' via safety-net retry."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Kitchen Journal", type_="Chat")
    _seed_dialog_row(conn, 2, name="Random Channel", type_="Channel")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    # "KJ" has no literal substring match ("kj" not in "kitchen journal")
    # but acronym match via word-initials "kj" works.
    out = await server._list_dialogs({"filter": "KJ"})
    assert out["ok"] is True
    names = {d["name"] for d in out["data"]["dialogs"]}
    assert names == {"Kitchen Journal"}
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_snapshot_age_annotation_when_stale() -> None:
    """Test D: snapshot_age_h returned as integer when MAX(snapshot_at) older than 12h."""
    conn = _make_db_with_dialogs()
    stale_at = int(time.time()) - 13 * 3600
    _seed_dialog_row(conn, 1, name="Old Chat", type_="Chat", snapshot_at=stale_at)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    assert result["data"]["snapshot_age_h"] == 13
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_snapshot_age_annotation_when_fresh() -> None:
    """Test E: snapshot_age_h is None when MAX(snapshot_at) is recent."""
    conn = _make_db_with_dialogs()
    fresh_at = int(time.time())
    _seed_dialog_row(conn, 1, name="Fresh Chat", type_="Chat", snapshot_at=fresh_at)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    assert result["data"]["snapshot_age_h"] is None
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_bootstrap_pending_when_table_truly_empty() -> None:
    """Test F: bootstrap_pending=True when dialogs table has zero rows (truly empty)."""
    conn = _make_db_with_dialogs()
    # No rows inserted at all.

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    assert result["data"]["dialogs"] == []
    assert result["data"]["bootstrap_pending"] is True
    assert result["data"]["snapshot_age_h"] is None
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_bootstrap_false_when_only_omitted_rows() -> None:
    """A retained dialog omitted from the latest directory is not a bootstrap."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Omitted Chat", type_="Chat")
    _mark_directory_omitted(conn, 1)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    assert result["data"]["dialogs"] == []
    assert result["data"]["bootstrap_pending"] is False
    assert result["data"]["snapshot_age_h"] is None
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_includes_access_lost_archive() -> None:
    """A retained access-lost dialog remains available in the catalogue."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 42, name="Lost Group", type_="Chat", last_message_at=1700000001)
    _insert_synced_dialog(
        conn,
        42,
        status="access_lost",
        total_messages=100,
        access_lost_at=1700000100,
    )

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})

    assert result["ok"] is True
    by_id = {d["id"]: d for d in result["data"]["dialogs"]}
    assert by_id[42]["name"] == "Lost Group"
    assert by_id[42]["history_sync_state"] == "access_lost_archive"
    assert by_id[42]["access_lost_at"] == 1700000100
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_includes_orphan_access_lost_archive() -> None:
    """access_lost archives without a dialogs snapshot are still discoverable by id."""
    conn = _make_db_with_dialogs()
    _insert_synced_dialog(
        conn,
        84,
        status="access_lost",
        last_synced_at=1700000000,
        last_event_at=1700000050,
        access_lost_at=1700000100,
    )

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})

    assert result["ok"] is True
    dialogs = result["data"]["dialogs"]
    assert len(dialogs) == 1
    assert dialogs[0]["id"] == 84
    assert dialogs[0]["name"] == "84"
    assert dialogs[0]["display_name_source"] == "numeric"
    assert dialogs[0]["type"] == "unknown"
    assert dialogs[0]["last_message_at"] is None
    assert dialogs[0]["history_sync_state"] == "access_lost_archive"
    assert dialogs[0]["access_lost_at"] == 1700000100
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_diff04_fields_present_without_draft_preview() -> None:
    """Dialog rows retain unread facts but do not expose a draft preview."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(
        conn,
        1,
        name="Active Chat",
        type_="Chat",
        unread_mentions_count=2,
        unread_reactions_count=1,
    )
    _seed_dialog_row(
        conn,
        2,
        name="Quiet Chat",
        type_="Chat",
        unread_mentions_count=0,
        unread_reactions_count=0,
    )

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    by_id = {d["id"]: d for d in result["data"]["dialogs"]}
    assert by_id[1]["unread_mentions_count"] == 2
    assert by_id[1]["unread_reactions_count"] == 1
    assert "draft_text" not in by_id[1]
    assert by_id[2]["unread_mentions_count"] == 0
    assert by_id[2]["unread_reactions_count"] == 0
    assert "draft_text" not in by_id[2]
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_dm_unread_in_out_preserved() -> None:
    """Test H: WR-06 — User rows carry counts; Channel rows carry explicit nulls."""
    conn = _make_db_with_dialogs()
    # User DM row
    _seed_dialog_row(conn, 10, name="DM Peer", type_="User")
    # Direct INSERT with read cursors — _insert_synced_dialog doesn't expose read_inbox_max_id
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, read_inbox_max_id, read_outbox_max_id) "
        "VALUES (10, 'synced', 10, 10)"
    )
    seed_full_history_enrollment(conn, 10, enabled=True)
    conn.commit()
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, out, is_deleted) VALUES (10, 11, 1700000001, 0, 0)"
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, out, is_deleted) VALUES (10, 12, 1700000002, 1, 0)"
    )
    conn.commit()

    # Channel row — no synced_dialogs entry
    _seed_dialog_row(conn, 20, name="News Channel", type_="Channel")

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    result = await server._list_dialogs({})
    assert result["ok"] is True
    by_id = {d["id"]: d for d in result["data"]["dialogs"]}

    # User row has unread_in and unread_out
    assert "unread_in" in by_id[10]
    assert "unread_out" in by_id[10]
    assert by_id[10]["unread_in"] == 1
    assert by_id[10]["unread_out"] == 1

    # Non-DM rows retain the stable schema with explicit nullable values.
    assert by_id[20]["unread_in"] is None
    assert by_id[20]["unread_out"] is None
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_exclude_archived_filters_via_sql() -> None:
    """Test I: exclude_archived=True maps to WHERE archived=0 (row filter, not just order)."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Active Chat", type_="Chat", archived=0)
    _seed_dialog_row(conn, 2, name="Archived Chat", type_="Chat", archived=1)
    _seed_dialog_row(conn, 3, name="Another Active", type_="Chat", archived=0)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    # With exclude_archived=True, only non-archived rows returned
    out = await server._list_dialogs({"exclude_archived": True})
    assert out["ok"] is True
    ids = {d["id"] for d in out["data"]["dialogs"]}
    assert ids == {1, 3}
    assert 2 not in ids

    # Default (exclude_archived=False) returns all three
    out_all = await server._list_dialogs({})
    assert len(out_all["data"]["dialogs"]) == 3
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_ignore_pinned_filters_via_sql() -> None:
    """Test J: ignore_pinned=True maps to WHERE pinned=0 (row filter); default returns all ordered pinned-first."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1, name="Pinned A", type_="Chat", pinned=1, last_message_at=1700000010)
    _seed_dialog_row(conn, 2, name="Unpinned B", type_="Chat", pinned=0, last_message_at=1700000020)
    _seed_dialog_row(conn, 3, name="Pinned C", type_="Chat", pinned=1, last_message_at=1700000005)

    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))
    server = make_server(conn, client)

    # With ignore_pinned=True, only unpinned rows returned
    out = await server._list_dialogs({"ignore_pinned": True})
    assert out["ok"] is True
    ids = [d["id"] for d in out["data"]["dialogs"]]
    assert ids == [2]

    # Default (ignore_pinned=False) returns all three, pinned rows first
    out_all = await server._list_dialogs({})
    all_ids = [d["id"] for d in out_all["data"]["dialogs"]]
    assert len(all_ids) == 3
    # Pinned rows (1 and 3) come before unpinned row (2)
    pinned_positions = [i for i, d in enumerate(out_all["data"]["dialogs"]) if d["id"] in {1, 3}]
    unpinned_positions = [i for i, d in enumerate(out_all["data"]["dialogs"]) if d["id"] == 2]
    assert max(pinned_positions) < min(unpinned_positions)
    cast(MagicMock, client.iter_dialogs).assert_not_called()


# ---------------------------------------------------------------------------
# list_topics — through daemon
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_topics_through_daemon() -> None:
    """list_topics reads from topic_metadata snapshot — zero Telegram API calls."""
    conn = _make_db_with_topics()
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title, updated_at, is_general, is_deleted) "
        "VALUES (123, 1, 'General', 0, 1, 0)"
    )
    conn.execute("UPDATE topic_metadata SET known_fields=known_fields | 1")
    conn.commit()

    client = _TestClient()
    server = make_server(conn, client)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )

    result, _, _ = await server._handle_client_line(b'{"method":"list_topics","dialog_id":123}', "", None)

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    assert "topics" in result["data"]
    assert len(result["data"]["topics"]) == 1
    assert result["data"]["topics"][0]["id"] == 1
    assert result["data"]["topics"][0]["title"] == "General"
    cast(AsyncMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
async def test_list_topics_rejects_saved_messages_without_refreshing_topics() -> None:
    client = _TestClient()
    server = make_server(client=client)
    server.self_id = 12345

    result = await server._list_topics({"dialog_id": 12345})

    assert result["ok"] is False
    assert result["error"] == "saved_messages_not_supported"
    assert "ListMessages" in result["required_action"]
    cast(MagicMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [False, True])
async def test_list_topics_missing_icon_never_acquires_or_offers_refresh(protected: bool) -> None:
    """Optional icon absence is not acquisition authority, regardless of protection."""

    conn = _make_db_with_topics()
    conn.execute(
        "INSERT INTO topic_metadata "
        "(dialog_id, topic_id, title, icon_emoji_id, icon_emoji, icon_color, updated_at, is_general, is_deleted, "
        "pinned, hidden, known_fields) "
        "VALUES (123, 7, 'Cached topic', 42, NULL, 6, 100, 0, 0, 0, 0, 25)"
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("cached catalog must not acquire Telegram"))
    server = make_server(conn, client)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=protected,
        reason="test",
        opened_at=1,
        events_in_window=1,
        wait_s_in_window=1,
        window_seconds=1,
        source="test",
    )
    sink = MagicMock()
    server.bind_demand_sink(sink)
    before = conn.total_changes

    result, _, _ = await server._handle_client_line(b'{"method":"list_topics","dialog_id":123}', "", None)

    assert result["ok"] is True
    assert result["data"]["dialog_id"] == 123
    assert result["data"]["topics"] == [
        {
            "id": 7,
            "title": "Cached topic",
            "icon_emoji_id": 42,
            "icon_emoji": None,
            "icon_color": 6,
            "date": None,
            "pinned": False,
            "hidden": False,
            "snapshot_at": None,
        }
    ]
    assert result["data"]["catalog"]["coverage"] == "partial"
    assert conn.total_changes == before
    assert sink.mock_calls == []
    cast(AsyncMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
async def test_list_topics_old_local_facts_are_not_expired() -> None:
    """Observation age does not hide a topic or spend acquisition authority."""
    conn = _make_db_with_topics()
    conn.execute(
        "INSERT INTO topic_metadata "
        "(dialog_id, topic_id, title, icon_emoji_id, icon_emoji, updated_at, snapshot_at, is_general, is_deleted) "
        "VALUES (123, 7, 'Retained topic', 42, '🧭', 1, 1, 0, 0)"
    )
    conn.execute("UPDATE topic_metadata SET known_fields=known_fields | 1")
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("old facts remain readable without Telegram"))
    server = make_server(conn, client)
    sink = MagicMock()
    server.bind_demand_sink(sink)
    before = conn.total_changes

    result, _, _ = await server._handle_client_line(b'{"method":"list_topics","dialog_id":123}', "", None)

    assert result["ok"] is True
    assert result["data"]["topics"][0]["title"] == "Retained topic"
    assert result["data"]["topics"][0]["icon_emoji"] == "🧭"
    assert result["data"]["catalog"]["coverage"] == "partial"
    assert conn.total_changes == before
    assert sink.mock_calls == []
    cast(AsyncMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
async def test_list_topics_empty_snapshot() -> None:
    """_list_topics reports that an empty catalog was never refreshed."""
    conn = _make_db_with_topics()
    client = _TestClient()
    server = make_server(conn, client)
    sink = MagicMock()
    server.bind_demand_sink(sink)
    before = conn.total_changes

    result = await server._list_topics({"dialog_id": 456})

    assert result["ok"] is True
    assert result["data"]["topics"] == []
    assert result["data"]["dialog_id"] == 456
    assert result["data"]["empty_reason"] == "topic_catalog_not_observed"
    assert result["data"]["catalog"]["coverage"] == "not_observed"
    assert conn.total_changes == before
    assert sink.mock_calls == []
    cast(AsyncMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_list_topics_empty_receipt_distinguishes_complete_from_pending_without_acquisition(pending: bool) -> None:
    conn = _make_db_with_topics()
    seed_full_history_enrollment(conn, 42, enabled=True)
    conn.commit()
    repository = TopicCatalogRepository(conn)
    repository.request(42, "enrollment")
    scan = repository.begin_page(42)
    assert scan is not None
    assert repository.apply_page(scan, TopicPage((), 0, False, None))
    if pending:
        repository.request(42, "topic_changed")
    expected_catalog = repository.coverage(42)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("receipt read must not acquire"))
    server = make_server(conn, client)
    sink = MagicMock()
    server.bind_demand_sink(sink)
    before = conn.total_changes

    result = await server._list_topics({"dialog_id": 42})

    assert result["ok"] is True
    assert result["data"]["topics"] == []
    assert result["data"]["catalog"] == expected_catalog
    assert result["data"]["empty_reason"] == ("topic_catalog_partial" if pending else "no_active_topics")
    assert result["data"]["catalog"]["coverage"] == ("partial" if pending else "complete")
    assert conn.total_changes == before
    assert sink.mock_calls == []
    client.assert_not_called()
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_list_topics_name_miss_does_not_iterate_telegram_dialogs() -> None:
    """list_topics misses must fail from local caches without live iter_dialogs fallback."""
    conn = _make_db_with_dialogs()
    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("list_topics must not call iter_dialogs on cache miss"))
    server = make_server(conn, client)

    result = await server._list_topics({"dialog": "integration-smoke-placeholder"})

    assert result["ok"] is False
    assert result["error"] == "dialog_directory_incomplete"
    cast(MagicMock, client.iter_dialogs).assert_not_called()
    cast(AsyncMock, client.get_entity).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["Cached Forum", "cached forum"])
async def test_list_topics_cached_display_name_resolves_without_rpc(selector: str) -> None:
    """ListTopics resolves exact and fuzzy names from canonical dialog rows."""
    conn = _make_db_with_topics()
    conn.execute("INSERT INTO dialogs (dialog_id, name, type) VALUES (321, 'Cached Forum', 'supergroup')")
    _publish_test_dialog_directory(conn)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("remote lookup forbidden"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("live lookup forbidden"))
    server = make_server(conn, client)

    result = await server._list_topics({"dialog": selector})

    assert result["ok"] is True
    assert result["data"]["topics"] == []
    assert result["data"]["dialog_id"] == 321
    assert result["data"]["empty_reason"] == "topic_catalog_not_observed"
    assert result["data"]["catalog"]["coverage"] == "not_observed"
    cast(AsyncMock, client.get_entity).assert_not_called()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["@forum_bot", "https://t.me/forum_bot"])
async def test_list_topics_cached_username_selectors_resolve_without_rpc(selector: str) -> None:
    """Canonical @username and t.me selectors resolve without Telegram lookups."""
    conn = _make_db_with_topics()
    conn.execute("INSERT INTO dialogs (dialog_id, name, type) VALUES (322, 'Forum Bot', 'user')")
    _publish_test_dialog_directory(conn)
    conn.execute("UPDATE dialogs SET username='forum_bot' WHERE dialog_id=322")
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("remote lookup forbidden"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("live lookup forbidden"))
    server = make_server(conn, client)

    result = await server._list_topics({"dialog": selector})

    assert result["ok"] is True
    assert result["data"]["topics"] == []
    assert result["data"]["dialog_id"] == 322
    assert result["data"]["empty_reason"] == "topic_catalog_not_observed"
    assert result["data"]["catalog"]["coverage"] == "not_observed"
    cast(AsyncMock, client.get_entity).assert_not_called()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_topics_cached_selector_does_not_acquire_missing_catalog() -> None:
    """Successful local resolution does not authorize a missing-catalog fetch."""

    conn = _make_db_with_topics()
    conn.execute("INSERT INTO dialogs (dialog_id, name, type) VALUES (323, 'Forum Group', 'supergroup')")
    _publish_test_dialog_directory(conn)
    conn.execute("UPDATE dialogs SET username='forum_group' WHERE dialog_id=323")
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=True))
    server = make_server(conn, client)

    result = await server._list_topics({"dialog": "@forum_group"})

    assert result["ok"] is True
    assert result["data"]["dialog_id"] == 323
    assert result["data"]["topics"] == []
    assert result["data"]["catalog"]["coverage"] == "not_observed"
    assert result["data"]["empty_reason"] == "topic_catalog_not_observed"
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_list_topics_never_enters_acquisition_scope() -> None:
    conn = _make_db_with_topics()
    client = _TestClient()
    client.get_entity = AsyncMock(return_value=SimpleNamespace(forum=True))
    server = make_server(conn, client)
    sink = MagicMock()
    server.bind_demand_sink(sink)
    before = conn.total_changes

    result = await server._dispatch({"method": "list_topics", "dialog_id": 323})

    assert result["ok"] is True
    client.assert_not_called()
    assert conn.total_changes == before
    assert sink.mock_calls == []
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_list_topics_missing_private_bot_catalog_is_not_known_empty() -> None:
    """Bot-topic support does not turn an unknown local catalog into a remote read."""

    conn = _make_db_with_topics()
    client = _TestClient()
    client.get_entity = AsyncMock(return_value=SimpleNamespace(bot=True, bot_forum_view=True))
    server = make_server(conn, client)

    result = await server._list_topics({"dialog_id": 8583106747})

    assert result["ok"] is True
    assert result["data"]["topics"] == []
    assert result["data"]["catalog"]["coverage"] == "not_observed"
    assert result["data"]["empty_reason"] == "topic_catalog_not_observed"
    assert conn.execute("SELECT COUNT(*) FROM topic_metadata").fetchone()[0] == 0
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_list_topics_hidden_is_locally_visible() -> None:
    """A retained hidden topic is locally visible with its observed hidden flag."""
    conn = _make_db_with_topics()
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title, updated_at, hidden, is_general, is_deleted) "
        "VALUES (789, 1, 'Visible', 0, 0, 0, 0)"
    )
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title, updated_at, hidden, is_general, is_deleted) "
        "VALUES (789, 2, 'HiddenTopic', 0, 1, 0, 0)"
    )
    conn.execute("UPDATE topic_metadata SET known_fields=known_fields | 17")
    conn.commit()
    client = _TestClient()
    server = make_server(conn, client)

    result = await server._list_topics({"dialog_id": 789})

    assert result["ok"] is True
    topic_ids = [t["id"] for t in result["data"]["topics"]]
    assert 1 in topic_ids
    assert 2 in topic_ids
    assert result["data"]["topics"][1]["hidden"] is True


@pytest.mark.asyncio
async def test_list_topics_deleted_excluded() -> None:
    """_list_topics excludes rows with is_deleted=1."""
    conn = _make_db_with_topics()
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title, updated_at, is_deleted, is_general) "
        "VALUES (101, 1, 'Active', 0, 0, 0)"
    )
    conn.execute(
        "INSERT INTO topic_metadata (dialog_id, topic_id, title, updated_at, is_deleted, is_general) "
        "VALUES (101, 2, 'Deleted', 0, 1, 0)"
    )
    conn.commit()
    client = _TestClient()
    server = make_server(conn, client)

    result = await server._list_topics({"dialog_id": 101})

    assert result["ok"] is True
    topic_ids = [t["id"] for t in result["data"]["topics"]]
    assert 1 in topic_ids
    assert 2 not in topic_ids, "is_deleted=1 topic must not appear"


# ---------------------------------------------------------------------------
# get_me — through daemon
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_me_through_daemon() -> None:
    client = _TestClient()
    client.get_me = AsyncMock()
    server = make_server(client=client)
    server.self_profile = {
        "id": 12345,
        "first_name": "Test",
        "last_name": "User",
        "username": "testuser",
    }

    result = await server._get_me({})

    assert result["ok"] is True
    assert result["data"]["id"] == 12345
    assert result["data"]["first_name"] == "Test"
    assert result["data"]["username"] == "testuser"
    cast(AsyncMock, client.get_me).assert_not_called()


@pytest.mark.asyncio
async def test_get_me_reports_unavailable_before_identity_is_primed() -> None:
    server = make_server()

    result = await server._get_me({})

    assert result == {"ok": False, "error": "not_found", "message": "account info unavailable"}


async def test_protected_startup_exposes_safe_status_without_enabling_other_reads() -> None:
    server = make_server()
    server._ready = False
    server._account_safety_status = lambda: {
        "generation": "current",
        "reason": "unresolved_outbound_outcome",
        "known_retry_until_utc": 123,
    }
    response, _, _ = await server._handle_client_line(b'{"method":"get_account_protection"}', "", None)
    assert response["ok"] is True
    assert response["data"]["account_protection"]["generation"] == "current"
    unavailable, _, _ = await server._handle_client_line(b'{"method":"get_me"}', "", None)
    assert unavailable["error"] == "daemon_not_ready"


async def test_protected_startup_diagnostics_reach_mcp_through_actual_ipc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from jsonschema import validate

    from mcp_telegram import server as mcp_server
    from mcp_telegram.daemon_client import DaemonConnection
    from mcp_telegram.tools._base import ACTIVE_ACCOUNT_PROTECTION_SCHEMA

    api = make_server()
    api._ready = False
    method = "telethon.tl.functions.messages.GetHistoryRequest:4423e6c5"
    api._account_safety_status = lambda: {
        "generation": "operator-only-generation",
        "reason": "unresolved_outbound_outcome",
        "known_retry_until_utc": 123.0,
        "unresolved_request_count": 1,
        "unresolved_requests": [{"method": method, "phase": "unknown"}],
        "unresolved_requests_truncated": False,
    }
    socket_path = tmp_path / "diagnostics.sock"

    @asynccontextmanager
    async def connection() -> AsyncIterator[DaemonConnection]:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        try:
            yield DaemonConnection(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr(mcp_server, "daemon_connection", connection)
    async with await asyncio.start_unix_server(api.handle_client, path=socket_path):
        result = await mcp_server._account_protection_status()
    status = cast(dict[str, object], result["account_protection"])
    validate(status, ACTIVE_ACCOUNT_PROTECTION_SCHEMA)
    assert status["status"] == "active"
    assert "generation" not in status
    assert status["unresolved_requests"] == [{"method": method, "phase": "unknown"}]
    assert status["known_retry_until_utc"] == 123.0
    assert "no confirmed response" in cast(str, status["notice"])


async def test_recovery_authorization_reply_precedes_orderly_shutdown() -> None:
    server = make_server()
    server._ready = False
    calls: list[tuple[str, bool]] = []

    async def authorize(generation: str, acknowledged: bool) -> None:
        calls.append((generation, acknowledged))

    server._account_recovery = authorize
    request_shutdown = MagicMock(wraps=server._request_shutdown)
    server._request_shutdown = request_shutdown
    reader = asyncio.StreamReader()
    reader.feed_data(
        b'{"method":"recover_account","expected_generation":"current","acknowledge_unknown_outcome":true}\n'
    )
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()

    def capture_reply(data: bytes) -> None:
        assert not server._shutdown_event.is_set()
        assert b'"authorized"' in data

    writer.write.side_effect = capture_reply
    await server.handle_client(reader, writer)
    assert calls == [("current", True)]
    assert server._shutdown_event.is_set()
    request_shutdown.assert_called_once_with("recover_account")


async def test_recovery_without_acknowledgement_does_not_call_write_owner() -> None:
    server = make_server()
    authorize = AsyncMock()
    server._account_recovery = authorize
    response, _, _ = await server._handle_client_line(
        b'{"method":"recover_account","expected_generation":"current"}', "", None
    )
    assert response["error"] == "recovery_not_available"
    authorize.assert_not_called()
    assert not server._shutdown_event.is_set()


@pytest.mark.parametrize(
    ("failure", "generation", "error"),
    [
        (ValueError(), "newer", "stale_protection_generation"),
        (ValueError(), "current", "recovery_not_eligible"),
        (RuntimeError(), "current", "safety_storage_failure"),
    ],
)
async def test_recovery_refusal_never_restarts_or_unlocks(failure: Exception, generation: str, error: str) -> None:
    server = make_server()
    server._ready = False
    authorize = AsyncMock(side_effect=failure)
    server._account_recovery = authorize
    safety: dict[str, object] = {"generation": generation}
    server._account_safety_status = lambda: safety
    reader = asyncio.StreamReader()
    reader.feed_data(
        b'{"method":"recover_account","expected_generation":"current","acknowledge_unknown_outcome":true}\n'
    )
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()

    await server.handle_client(reader, writer)

    assert json.loads(writer.write.call_args.args[0]) == {"ok": False, "error": error}
    authorize.assert_awaited_once_with("current", True)
    assert not server._shutdown_event.is_set()
    assert server._ready is False


# ---------------------------------------------------------------------------
# _dispatch — unknown method
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_method() -> None:
    """_dispatch with unknown method returns ok=False, error=unknown_method."""
    server = make_server()
    result = await server._dispatch({"method": "foo_unknown"})

    assert result["ok"] is False
    assert result["error"] == "unknown_method"


@pytest.mark.asyncio
async def test_daemon_api_keeps_local_status_available_when_flood_wait_kill_switch_is_open(tmp_path: Path) -> None:
    """An active circuit does not pre-dispatch reject a local daemon read."""
    server = make_server(_make_db(db_path=tmp_path / "sync.db"))
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True,
        reason="too_many_flood_wait_events",
        opened_at=1_700_000_000,
        events_in_window=5,
        wait_s_in_window=300,
        window_seconds=600,
        source="test",
    )

    server._conn.commit()
    response, method, request_id = await server._handle_client_line(
        b'{"method":"get_sync_status","request_id":"deadbeef"}',
        "",
        None,
    )

    assert method == "get_sync_status"
    assert request_id == "deadbeef"
    assert response["ok"] is True
    assert response["data"]["dialog_id"] == 0


def test_get_account_protection_reports_only_process_local_status() -> None:
    server = make_server()

    server._transport_connected = lambda: False
    assert server._get_account_protection({}) == {
        "ok": True,
        "data": {"account_protection": None, "telegram_connected": False},
    }

    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True,
        reason="too_many_flood_wait_events",
        opened_at=1_700_000_000,
        events_in_window=5,
        wait_s_in_window=300,
        window_seconds=600,
        source="test",
    )

    assert server._get_account_protection({}) == {
        "ok": True,
        "data": {
            "telegram_connected": False,
            "account_protection": {
                "status": "active",
                "outbound_acquisition": "blocked",
                "recovery": "manual",
                "notice": (
                    "Background Telegram acquisition is blocked by account protection. Retained local reads remain "
                    "available; use this result's source and coverage to assess requested data. New incoming data "
                    "and freshness may be limited. Recovery requires operator action."
                ),
                "reason": "too_many_flood_wait_events",
                "opened_at": 1_700_000_000,
            },
        },
    }


@pytest.mark.parametrize(
    "automatic_state,mode",
    [("waiting", "automatic"), ("reconciling", "automatic"), ("manual", "manual"), ("disabled", "manual")],
)
def test_account_protection_exposes_automatic_wait_without_changing_local_data(automatic_state: str, mode: str) -> None:
    from jsonschema import validate

    from mcp_telegram.server import _bounded_account_protection, _is_valid_active_account_protection
    from mcp_telegram.tools._base import ACTIVE_ACCOUNT_PROTECTION_SCHEMA

    server = make_server()
    automatic = {
        "enabled": automatic_state != "disabled",
        "state": automatic_state,
        "attempts": 2,
        "max_attempts": 6,
        "next_attempt_at_utc": 12345.0 if automatic_state == "waiting" else None,
    }
    server._account_safety_status = lambda: {
        "generation": "operator-only",
        "reason": "flood_wait_circuit_open",
        "automatic_resume": automatic,
    }
    response = server._get_account_protection({})
    data = cast(dict[str, object], response["data"])
    protection = cast(dict[str, object], data["account_protection"])
    assert protection["recovery"] == mode
    assert protection["automatic_resume"] == automatic
    assert _is_valid_active_account_protection(protection)
    bounded = _bounded_account_protection(protection)
    projected = cast(dict[str, object], bounded["automatic_resume"])
    assert ("next_attempt_at_utc" in projected) == (automatic_state == "waiting")
    validate(bounded, ACTIVE_ACCOUNT_PROTECTION_SCHEMA)


def test_account_protection_reconciling_exposes_blockers_and_history_without_stale_trial() -> None:
    from jsonschema import validate

    from mcp_telegram.server import _bounded_account_protection, _is_valid_active_account_protection
    from mcp_telegram.tools._base import ACTIVE_ACCOUNT_PROTECTION_SCHEMA

    server = make_server()
    server._account_safety_status = lambda: {
        "reason": "unresolved_outbound_outcome",
        "unresolved_request_count": 2,
        "blocking_request_count": 1,
        "historical_unknown_request_count": 1,
        "unresolved_requests": [
            {"method": "messages.GetHistoryRequest", "phase": "unknown", "blocks_acquisition": True},
            {"method": "users.GetUsersRequest", "phase": "unknown", "blocks_acquisition": False},
        ],
        "automatic_resume": {
            "enabled": True,
            "eligible": False,
            "state": "reconciling",
            "attempts": 1,
            "max_attempts": 6,
            "block_reason": "recovery_reconciliation_pending",
        },
    }
    response = server._get_account_protection({})
    status = cast(dict[str, object], cast(dict[str, object], response["data"])["account_protection"])
    assert status["recovery"] == "automatic"
    assert "reconciling" in cast(str, status["notice"])
    assert "Historical unknown outcomes" in cast(str, status["notice"])
    assert _is_valid_active_account_protection(status)
    bounded = _bounded_account_protection(status)
    assert "Automatic recovery is reconciling" in cast(str, bounded["notice"])
    assert "Historical unknown outcomes" in cast(str, bounded["notice"])
    assert len(cast(str, bounded["notice"])) <= 400
    validate(bounded, ACTIVE_ACCOUNT_PROTECTION_SCHEMA)


def test_bounded_manual_protection_preserves_operator_action_with_history() -> None:
    from mcp_telegram.server import _bounded_account_protection

    server = make_server()
    server._account_safety_status = lambda: {
        "reason": "unresolved_outbound_outcome",
        "historical_unknown_request_count": 100,
        "automatic_resume": {"enabled": True, "eligible": False, "state": "manual", "attempts": 0, "max_attempts": 6},
    }
    response = server._get_account_protection({})
    protection = cast(dict[str, object], cast(dict[str, object], response["data"])["account_protection"])
    bounded = _bounded_account_protection(protection)
    assert "Historical unknown outcomes" in cast(str, bounded["notice"])
    assert "Recovery requires operator action" in cast(str, bounded["notice"])
    assert len(cast(str, bounded["notice"])) <= 400


@pytest.mark.parametrize(
    ("state", "phase", "eligible", "due", "action"),
    [
        ("reconciling", None, False, None, "Automatic recovery is reconciling the current protection."),
        (
            "waiting",
            "waiting",
            True,
            12345,
            "An automatic trial is scheduled; its time is conditional, not a recovery ETA.",
        ),
        (
            "manual",
            "fencing",
            True,
            None,
            "Automatic recovery is preparing; consult its status for eligibility and blocks.",
        ),
        (
            "trial",
            "consumed",
            True,
            None,
            "Automatic recovery is in progress; consult its status for eligibility and blocks.",
        ),
        (
            "stability",
            "succeeded",
            True,
            None,
            "Automatic recovery is in progress; consult its status for eligibility and blocks.",
        ),
        ("manual", None, False, None, "Recovery requires operator action."),
    ],
)
def test_bounded_protection_notice_preserves_whole_action(
    state: str, phase: str | None, eligible: bool, due: int | None, action: str
) -> None:
    from mcp_telegram.server import _bounded_account_protection

    server = make_server()
    server._account_safety_status = lambda: {
        "reason": "unresolved_outbound_outcome",
        "historical_unknown_request_count": 1,
        "automatic_resume": {
            "enabled": True,
            "eligible": eligible,
            "state": state,
            "phase": phase,
            "next_trial_at_utc": due,
            "attempts": 1,
            "max_attempts": 6,
        },
    }
    response = server._get_account_protection({})
    protection = cast(dict[str, object], cast(dict[str, object], response["data"])["account_protection"])
    notice = cast(str, _bounded_account_protection(protection)["notice"])
    assert "Historical unknown outcomes" in notice and action in notice
    assert len(notice) <= 400


@pytest.mark.asyncio
async def test_daemon_api_projects_latched_rpc_without_finite_retry() -> None:
    server = make_server()

    async def latched_dispatch(_req: dict[str, object]) -> dict[str, object]:
        raise TelegramRpcThrottled(latched=True)

    server._dispatch = latched_dispatch  # type: ignore[method-assign]

    response = await server._dispatch_with_error_projection({}, method="list_topics", request_id="deadbeef")

    assert response == {
        "ok": False,
        "error": "flood_wait_kill_switch_open",
        "message": "Telegram acquisition is blocked by account protection.",
        "required_action": "manual_operator_recovery",
        "retryable": False,
    }


# ---------------------------------------------------------------------------
# handle_client — exception in handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_client_exception() -> None:
    """handle_client writes error response when _dispatch raises."""
    server = make_server()

    # Override _dispatch to raise
    async def _bad_dispatch(req: dict) -> dict:
        raise RuntimeError("boom")

    server._dispatch = _bad_dispatch  # type: ignore[method-assign]

    # Create mock reader/writer
    request_line = json.dumps({"method": "list_messages"}).encode() + b"\n"
    reader = asyncio.StreamReader()
    reader.feed_data(request_line)
    reader.feed_eof()

    written: list[bytes] = []

    writer = MagicMock()
    writer.write = lambda data: written.append(data)
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()

    await server.handle_client(reader, writer)

    # Verify error response was written
    assert len(written) > 0
    response_data = b"".join(written)
    parsed = cast(dict[str, object], json.loads(response_data.decode().strip()))
    assert parsed["ok"] is False


# ---------------------------------------------------------------------------
# handle_client — round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_client_round_trip() -> None:
    """handle_client reads JSON request, dispatches, writes JSON response."""
    server = make_server()

    # Provide a get_me request against the daemon-owned snapshot.
    server.self_profile = {
        "id": 42,
        "first_name": "Round",
        "last_name": "Trip",
        "username": "rt",
    }

    request_line = json.dumps({"method": "get_me"}).encode() + b"\n"
    reader = asyncio.StreamReader()
    reader.feed_data(request_line)
    reader.feed_eof()

    written: list[bytes] = []
    writer = MagicMock()
    writer.write = lambda data: written.append(data)
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()

    await server.handle_client(reader, writer)

    response_data = b"".join(written)
    parsed = cast(dict[str, object], json.loads(response_data.decode().strip()))
    assert parsed["ok"] is True
    data = cast(dict[str, object], parsed["data"])
    assert data["id"] == 42


# ---------------------------------------------------------------------------
# mark_dialog_for_sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_message_enqueues_without_resetting_existing_attempts(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _register_sqlite_connection(sqlite3.connect(db_path))
    server = make_server(conn)
    server.self_id = 42
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99))
    server.bind_demand_sink(MagicMock(offer=MagicMock(return_value=True)))
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES(1,'synced')")
    conn.execute("INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES(1,1,1)")
    conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(1,7,1,'text')")
    conn.commit()
    request = {"method": "repair_message", "dialog_id": 1, "message_id": 7}
    response = await server._dispatch(request)
    assert cast(dict[str, object], response["data"])["status"] == "queued"
    conn.execute("UPDATE hydration_jobs SET attempts=3,terminal=1 WHERE kind='rich_composition'")
    conn.commit()
    response = await server._dispatch(request)
    assert cast(dict[str, object], response["data"])["terminal"] is True
    assert cast(dict[str, object], response["data"])["attempts"] == 3


@pytest.mark.asyncio
async def test_mark_dialog_for_sync_enable() -> None:
    """mark_dialog_for_sync with enable=True queues full-history enrollment."""
    conn = _make_db()
    server = make_server(conn)
    offered: list[DemandKind] = []
    sink = MagicMock()

    def offer(kind: DemandKind) -> bool:
        assert not conn.in_transaction
        offered.append(kind)
        return True

    sink.offer.side_effect = offer
    server.bind_demand_sink(sink)
    result = await server._dispatch({"method": "mark_dialog_for_sync", "dialog_id": 42, "enable": True})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["action"] == "queue_full_history"
    assert data["full_history_will_be_fetched"] is True
    row = cast(
        tuple[object, ...] | None, conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id = 42").fetchone()
    )
    assert row is not None
    assert row[0] == "not_synced"
    assert offered == [
        DemandKind.FULL_SYNC_PAGE,
        DemandKind.BACKFILL_HYDRATION_BATCH,
        DemandKind.READ_RECEIPT_BATCH,
        DemandKind.TOPIC_SNAPSHOT,
    ]
    assert TopicCatalogRepository(conn).coverage(42)["pending"] is True


@pytest.mark.asyncio
async def test_mark_dialog_for_sync_ignores_existing() -> None:
    """mark_dialog_for_sync on already-synced dialog keeps status and requests delta refresh."""
    conn = _make_db()
    _insert_synced_dialog(conn, 42, status="synced")
    conn.execute(
        "UPDATE synced_dialogs SET topic_attribution_version=2, topic_attribution_state='complete' WHERE dialog_id=42"
    )
    conn.commit()
    hydration_requests: list[tuple[sqlite3.Connection, int, int]] = []
    server = make_server(conn, hydration_requester=lambda *request: hydration_requests.append(request))
    offered: list[DemandKind] = []
    sink = MagicMock()

    def offer(kind: DemandKind) -> bool:
        assert not conn.in_transaction
        offered.append(kind)
        return True

    sink.offer.side_effect = offer
    server.bind_demand_sink(sink)
    result = await server._dispatch({"method": "mark_dialog_for_sync", "dialog_id": 42, "enable": True})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["action"] == "request_delta_refresh"
    assert data["full_history_will_be_fetched"] is False
    row = cast(
        tuple[object, ...] | None,
        conn.execute("SELECT status, delta_refresh_requested_at FROM synced_dialogs WHERE dialog_id = 42").fetchone(),
    )
    assert row is not None
    assert row[0] == "synced"  # NOT overwritten
    assert isinstance(row[1], int)
    assert len(hydration_requests) == 1
    requested_conn, requested_dialog_id, requested_at = hydration_requests[0]
    assert requested_conn is conn
    assert requested_dialog_id == 42
    assert isinstance(requested_at, int)
    assert offered == [
        DemandKind.DELTA_GAP_FILL,
        DemandKind.BACKFILL_HYDRATION_BATCH,
        DemandKind.READ_RECEIPT_BATCH,
        DemandKind.TOPIC_SNAPSHOT,
    ]
    assert TopicCatalogRepository(conn).coverage(42)["pending"] is True


@pytest.mark.asyncio
async def test_mark_dialog_for_sync_disable() -> None:
    """mark_dialog_for_sync with enable=False preserves factual synced coverage."""
    conn = _make_db()
    _insert_synced_dialog(conn, 42, status="synced")
    server = make_server(conn)
    result = await server._dispatch({"method": "mark_dialog_for_sync", "dialog_id": 42, "enable": False})
    assert result["ok"] is True
    row = cast(
        tuple[object, ...] | None, conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id = 42").fetchone()
    )
    assert row is not None
    assert row[0] == "synced"
    enrollment = conn.execute("SELECT enabled FROM full_history_enrollment WHERE dialog_id = 42").fetchone()
    assert enrollment is not None
    assert tuple(enrollment) == (0,)


# ---------------------------------------------------------------------------
# get_sync_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_sync_status_synced_dialog(tmp_path: Path) -> None:
    """get_sync_status returns all required fields for a synced dialog."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(
        conn,
        -1001234567890,
        status="synced",
        last_synced_at=1700000000,
        last_event_at=1700001000,
        sync_progress=500,
        total_messages=500,
    )
    _insert_message(conn, -1001234567890, 1, text="msg1")
    _insert_message(conn, -1001234567890, 2, text="msg2")
    server = make_server(conn)
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": -1001234567890})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["history_sync_state"] == "complete_as_of_last_sync"
    delivery = cast(dict[str, object], data["message_delivery"])
    assert delivery["account"] == {
        "continuity": "unknown",
        "catch_up": {"scope": "account", "state": "unknown", "reason": "owner_unavailable"},
    }
    assert data["saved_message_count"] == 2
    assert data["last_synced_at"] == 1700000000
    assert data["last_event_at"] == 1700001000
    assert data["delete_detection"] == "reliable (channel)"
    assert data["sync_progress_message_id"] == 500


@pytest.mark.asyncio
async def test_get_sync_status_overcount_omits_impossible_coverage(tmp_path: Path) -> None:
    """get_sync_status does not report a fake 100% when local rows outrun Telegram total."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(
        conn,
        -1001234567890,
        status="synced",
        sync_progress=420,
        total_messages=100,
    )
    for i in range(150):
        _insert_message(conn, -1001234567890, i + 1, text=f"msg{i + 1}")
    server = make_server(conn)
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": -1001234567890})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["saved_message_count"] == 150
    assert "sync_progress" not in data
    assert data["sync_progress_message_id"] == 420
    assert data["total_messages"] == 100
    assert data["sync_coverage_pct"] is None


@pytest.mark.asyncio
async def test_get_sync_status_dm_delete_detection(tmp_path: Path) -> None:
    """get_sync_status returns 'best-effort weekly (DM)' delete_detection for positive dialog_id."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 12345, status="synced")
    server = make_server(conn)
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["delete_detection"] == "best-effort weekly (DM)"


@pytest.mark.asyncio
async def test_get_sync_status_reports_suspended_dm_deletion_verification(tmp_path: Path) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 12345, status="synced")
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (
            json.dumps(
                {
                    "status": "suspended",
                    "generation": 4,
                    "scan_started_at": 100,
                    "dialog_id_cursor": 12345,
                    "message_cursor": 12,
                    "next_run_at": 0,
                    "policy_version": 1,
                    "reason": "account_throttle",
                    "state_changed_at": 200,
                }
            ),
        ),
    )
    conn.commit()
    server = make_server(conn)

    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})

    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["delete_detection"] == "paused (DM; older deletions may be stale)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "checkpoint",
    [
        {
            "status": "verifying",
            "generation": 4,
            "scan_started_at": 100,
            "dialog_id_cursor": 12345,
            "message_cursor": 0,
            "next_run_at": 0,
            "policy_version": 1,
            "reason": None,
            "state_changed_at": 200,
        },
        {
            "status": "running",
            "generation": 4,
            "scan_started_at": 100,
            "dialog_id_cursor": 12345,
            "next_run_at": 0,
        },
    ],
)
async def test_get_sync_status_reports_claimed_and_legacy_dm_work_as_paused(
    checkpoint: dict[str, object], tmp_path: Path
) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 12345, status="synced")
    raw = json.dumps(checkpoint)
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (raw,),
    )
    conn.commit()
    server = make_server(conn)

    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})

    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["delete_detection"] == "paused (DM; older deletions may be stale)"
    assert conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone()[0] == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, "", "  ", "{broken", "{}", '{"generation":' + "9" * 5_000 + "}"])
async def test_get_sync_status_reports_invalid_dm_checkpoint_as_paused_without_rewriting(
    payload: str | None, tmp_path: Path
) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 12345, status="synced")
    conn.execute(
        "INSERT INTO daemon_state(key, value) VALUES ('delta_dm_gap_scan_state', ?)",
        (payload,),
    )
    conn.commit()
    before = tuple(conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone())
    server = make_server(conn)

    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})

    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["delete_detection"] == "paused (DM; older deletions may be stale)"
    after = tuple(conn.execute("SELECT value FROM daemon_state WHERE key='delta_dm_gap_scan_state'").fetchone())
    assert after == before


@pytest.mark.asyncio
async def test_get_sync_status_propagates_dm_checkpoint_sql_failure(tmp_path: Path) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 12345, status="synced")
    conn.execute("DROP TABLE daemon_state")
    conn.commit()
    server = make_server(conn)

    with pytest.raises(sqlite3.OperationalError):
        server._conn.commit()
        await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})


@pytest.mark.asyncio
async def test_get_sync_status_non_synced(tmp_path: Path) -> None:
    """get_sync_status for non-synced dialog returns sync_status='not_synced'."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    server = make_server(conn)
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 99999})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["history_sync_state"] == "not_synced"
    assert data["saved_message_count"] == 0


# ---------------------------------------------------------------------------
# conversation change history
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# get_entity_info — daemon-side handler tests live in test_entity_info_user.py,
# test_entity_info_channel.py, test_entity_info_supergroup.py, test_entity_info_group.py,
# and test_entity_info_ttl.py (Plans 02–03).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# list_unread_messages
# ---------------------------------------------------------------------------


def _make_dialog_mock(
    chat_id: int,
    name: str,
    unread_count: int,
    **kwargs: Unpack[_MakeDialogMockKwargs],
) -> MagicMock:
    """Build a mock dialog object matching the attributes _list_unread_messages reads."""
    is_user = kwargs.get("is_user", False)
    is_group = kwargs.get("is_group", False)
    is_channel = kwargs.get("is_channel", False)
    is_bot = kwargs.get("is_bot", False)
    participants_count = kwargs.get("participants_count")
    unread_mentions_count = kwargs.get("unread_mentions_count", 0)
    read_inbox_max_id = kwargs.get("read_inbox_max_id", 0)
    timestamp = kwargs.get("timestamp", 1700000000.0)
    dialog = MagicMock()
    dialog.id = chat_id
    dialog.name = name
    dialog.unread_count = unread_count
    dialog.unread_mentions_count = unread_mentions_count
    dialog.is_user = is_user
    dialog.is_group = is_group
    dialog.is_channel = is_channel

    entity = MagicMock()
    entity.bot = is_bot
    entity.participants_count = participants_count
    dialog.entity = entity

    raw_dialog = MagicMock()
    raw_dialog.read_inbox_max_id = read_inbox_max_id
    dialog.dialog = raw_dialog

    dialog.date = SimpleNamespace(timestamp=lambda: timestamp)

    return dialog


def _make_msg_mock(
    msg_id: int = 1,
    text: str = "Hello",
    timestamp: float = 1700000001.0,
    sender_first_name: str | None = "Alice",
    sender_id: int | None = 999,
) -> MagicMock:
    msg = MagicMock()
    msg.id = msg_id
    msg.message = text
    msg.sender_id = sender_id

    msg.date = SimpleNamespace(timestamp=lambda: timestamp)
    msg.sender = SimpleNamespace(first_name=sender_first_name)

    return msg


# ---------------------------------------------------------------------------
# Seeding helpers for Plan 38-02 SQL-only unread tests
# ---------------------------------------------------------------------------


def _seed_unread_state(
    conn: sqlite3.Connection,
    dialog_id: int,
    read_inbox_max_id: int | None,
    **kwargs: Unpack[_SeedUnreadStateKwargs],
) -> None:
    """Seed synced_dialogs (with read_inbox_max_id + status) + entities row."""
    import time as _time

    entity_type = kwargs.get("entity_type", "User")
    entity_name = kwargs.get("entity_name", "Alice")
    last_event_at = kwargs.get("last_event_at")
    status = kwargs.get("status", "synced")

    conn.execute(
        "INSERT OR IGNORE INTO synced_dialogs (dialog_id, status) VALUES (?, ?)",
        (dialog_id, status),
    )
    conn.execute(
        "UPDATE synced_dialogs SET status=?, read_inbox_max_id=?, last_event_at=? WHERE dialog_id=?",
        (status, read_inbox_max_id, last_event_at or int(_time.time()), dialog_id),
    )
    conn.execute(
        "INSERT OR IGNORE INTO entities (id, type, name, username, name_normalized, updated_at) "
        "VALUES (?, ?, ?, NULL, NULL, ?)",
        (dialog_id, entity_type, entity_name, int(_time.time())),
    )
    conn.commit()


def _seed_unread_dialog(
    conn: sqlite3.Connection,
    dialog_id: int,
    **kwargs: Unpack[_SeedDialogRowKwargs],
) -> None:
    """Seed the minimal dialogs row used by unread filtering."""
    name = kwargs.get("name", "Dialog")
    type_ = kwargs.get("type_", "Group")
    members = kwargs.get("members")
    conn.execute(
        "INSERT OR REPLACE INTO dialogs (dialog_id, name, type, members) VALUES (?, ?, ?, ?)",
        (dialog_id, name, type_, members),
    )
    conn.commit()


def _seed_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    **kwargs: Unpack[_SeedMessageKwargs],
) -> None:
    """Seed a single message row."""
    import time as _time

    text = kwargs.get("text", "hello")
    sender_id = kwargs.get("sender_id", 99)
    sender_first_name = kwargs.get("sender_first_name", "Alice")
    sent_at = kwargs.get("sent_at")
    is_deleted = kwargs.get("is_deleted", 0)
    deleted_at = kwargs.get("deleted_at")

    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, is_deleted, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            dialog_id,
            message_id,
            sent_at or int(_time.time()),
            text,
            sender_id,
            sender_first_name,
            is_deleted,
            deleted_at,
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Plan 38-02: SQL-only unread tests (T1-T11)
# 7 rewrites of original iter_dialogs-based tests + 4 new edge-case tests
# All assert client was never called (zero Telegram API calls)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_unread_messages_basic() -> None:
    """list_unread_messages returns grouped unread messages from sync.db (zero API calls)."""
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10, entity_type="User", entity_name="Alice")
    _seed_message(conn, 1001, message_id=11, text="Hi", sender_first_name="Alice")
    _seed_message(conn, 1001, message_id=12, text="Hey", sender_first_name="Alice")
    _seed_message(conn, 1001, message_id=13, text="Bye", sender_first_name="Alice")

    client = _TestClient()
    server = make_server(conn, client)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )

    result, _, _ = await server._handle_client_line(
        b'{"method":"get_inbox","limit":100,"group_size_threshold":100}', "", None
    )

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    groups = _response_groups(result)
    assert len(groups) == 1
    group = groups[0]
    assert group["dialog_id"] == 1001
    assert group["display_name"] == "Alice"
    assert group["category"] == "user"
    assert group["unread_count"] == 3
    msgs = _group_messages(group)
    assert [m["message_id"] for m in msgs] == [11, 12, 13]

    cast(AsyncMock, client.get_input_entity).assert_not_called()
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [False, True])
async def test_raw_inbox_read_updates_cursor_before_get_inbox_projection(retained: bool) -> None:
    """Raw read updates make the corresponding message disappear from GetInbox."""
    conn = _make_db_with_dialogs()
    dialog_id = 1001
    _seed_unread_state(conn, dialog_id, read_inbox_max_id=10, entity_type="User", entity_name="Alice")
    _seed_unread_dialog(conn, dialog_id, name="Alice", type_="User")
    _seed_message(conn, dialog_id, message_id=11, text="new")

    client = _TestClient()
    manager = EventHandlerManager(
        client, conn, asyncio.Event(), writer=inline_writer(conn), profile_detail_ttl_seconds=300
    )
    manager._synced_dialog_ids.add(dialog_id)
    with delivered_update_context(DeliveredUpdate(900, 100, 900)) if retained else nullcontext():
        await manager.on_raw_inbox_read(
            cast(
                _InboxReadUpdateLike,
                UpdateReadHistoryInbox(
                    peer=PeerUser(user_id=dialog_id),
                    max_id=11,
                    still_unread_count=0,
                    pts=1,
                    pts_count=1,
                    folder_id=None,
                ),
            )
        )

    assert conn.execute("SELECT read_inbox_max_id FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        11,
    )
    assert conn.execute("SELECT unread_count FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (0,)
    if retained:
        assert conn.execute("SELECT observation_order FROM dialog_fact_observations").fetchone() == (900,)
    result = await make_server(conn, client)._dispatch(
        {"method": "get_inbox", "limit": 100, "group_size_threshold": 100}
    )
    assert result["ok"] is True
    assert _response_groups(result) == []


@pytest.mark.asyncio
async def test_list_unread_messages_filters_types_before_budget_allocation() -> None:
    """Type allowlists remove dialogs before ranking and message allocation."""
    conn = _make_db()
    for dialog_id, dialog_type, name in (
        (1001, "user", "Alice"),
        (1002, "bot", "Helper"),
        (1003, "service", "Replies"),
    ):
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0, entity_type=dialog_type, entity_name=name)
        _seed_message(conn, dialog_id, message_id=1, text=name)
    server = make_server(conn, _TestClient())

    result = await server._dispatch({"method": "get_inbox", "limit": 1, "include_dialog_types": ["user"]})

    assert result["ok"] is True
    data = _response_data(result)
    groups = cast(list[dict[str, object]], data["groups"])
    assert [group["dialog_id"] for group in groups] == [1001]
    assert sum(len(_group_messages(group)) for group in groups) == 1

    service_result = await server._dispatch({"method": "get_inbox", "limit": 50, "include_dialog_types": ["service"]})
    service_groups = cast(list[dict[str, object]], _response_data(service_result)["groups"])
    assert [group["dialog_id"] for group in service_groups] == [1003]


@pytest.mark.asyncio
async def test_list_unread_messages_rejects_empty_or_unknown_type_allowlist() -> None:
    server = make_server(_make_db(), _TestClient())
    for allowlist in ([], ["not_a_dialog_type"]):
        result = await server._dispatch({"method": "get_inbox", "include_dialog_types": allowlist})
        assert result["ok"] is False
        assert result["error"] == "invalid_input"


@pytest.mark.asyncio
async def test_list_unread_messages_rejects_removed_scope_parameter() -> None:
    server = make_server(_make_db(), _TestClient())

    result = await server._dispatch({"method": "get_inbox", "scope": "all"})

    assert result["ok"] is False
    assert result["error"] == "invalid_input"


@pytest.mark.asyncio
async def test_list_unread_messages_since_filter_keeps_counts_bodies_and_budget_in_sync() -> None:
    """The inclusive cutoff drives dialog selection, counts, bodies, and allocation."""
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=0, entity_type="User", entity_name="Alice")
    _seed_message(conn, 1001, message_id=1, sent_at=100, text="before")
    _seed_message(conn, 1001, message_id=2, sent_at=200, text="boundary")
    _seed_message(conn, 1001, message_id=3, sent_at=300, text="after")
    _seed_unread_state(conn, 1002, read_inbox_max_id=0, entity_type="User", entity_name="Empty")
    _seed_message(conn, 1002, message_id=1, sent_at=100, text="too old")

    server = make_server(conn, _TestClient())
    result = await server._dispatch({"method": "get_inbox", "since_utc": "1970-01-01T00:03:20Z", "limit": 1})

    assert result["ok"] is True
    groups = _response_groups(result)
    assert [group["dialog_id"] for group in groups] == [1001]
    group = groups[0]
    assert group["unread_count"] == 2
    # A bounded inbox keeps the latest eligible row; rows within the selected
    # window are still emitted chronologically.
    assert [message["message_id"] for message in _group_messages(group)] == [3]


@pytest.mark.asyncio
async def test_list_unread_messages_since_filter_rejects_invalid_bound() -> None:
    server = make_server(_make_db(), _TestClient())
    result = await server._dispatch({"method": "get_inbox", "since_utc": "2026-08-20T10:00:00"})
    assert result == {
        "ok": False,
        "error": "invalid_input",
        "message": "since_utc must include the UTC offset Z or +00:00",
    }


@pytest.mark.asyncio
async def test_list_unread_messages_empty() -> None:
    """list_unread_messages returns empty groups when synced_dialogs is empty."""
    conn = _make_db()
    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    assert _response_groups(result) == []
    cast(AsyncMock, client.get_input_entity).assert_not_called()
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_filters_channels() -> None:
    """Personal inbox semantics exclude channels and include users."""
    conn = _make_db()
    _seed_unread_state(conn, 200, read_inbox_max_id=0, entity_type="Channel", entity_name="News")
    _seed_message(conn, 200, message_id=1)
    _seed_unread_state(conn, 201, read_inbox_max_id=0, entity_type="User", entity_name="Bob")
    _seed_message(conn, 201, message_id=1)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    ids = [g["dialog_id"] for g in _response_groups(result)]
    assert 200 not in ids, "Channel should be filtered by personal inbox semantics"
    assert 201 in ids
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_includes_groups_with_unknown_members() -> None:
    """Unknown member counts stay permissive in the personal inbox."""
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10, entity_type="Group", entity_name="BigGroup")
    _seed_message(conn, 1001, message_id=11)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    groups = _response_groups(result)
    assert len(groups) == 1
    # Seeded entity_type "Group" (capitalized) is the legacy megagroup marker, which
    # parses to the canonical SUPERGROUP. Still group-tier, still included in the personal
    # inbox — only the category label sharpened from the old flat "group".
    assert groups[0]["category"] == "supergroup"
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_includes_groups_below_threshold() -> None:
    """Groups at or below the threshold stay visible in the personal inbox."""
    conn = _make_db()
    _seed_unread_state(conn, 1002, read_inbox_max_id=10, entity_type="Group", entity_name="SmallGroup")
    _seed_unread_dialog(conn, 1002, name="SmallGroup", type_="Group", members=99)
    _seed_message(conn, 1002, message_id=11)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    groups = _response_groups(result)
    assert len(groups) == 1
    assert groups[0]["dialog_id"] == 1002
    assert groups[0]["unread_count"] == 1
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_excludes_groups_above_threshold() -> None:
    """Large groups are excluded from the personal inbox when members are known."""
    conn = _make_db()
    _seed_unread_state(conn, 1003, read_inbox_max_id=10, entity_type="Group", entity_name="LargeGroup")
    _seed_unread_dialog(conn, 1003, name="LargeGroup", type_="Group", members=101)
    _seed_message(conn, 1003, message_id=11)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    assert _response_groups(result) == []
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_budget_limits_messages() -> None:
    """Budget allocation proportionally caps total messages returned."""
    conn = _make_db()
    # Two users with 50 unread each
    for dialog_id in [400, 401]:
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0, entity_type="User", entity_name=f"User{dialog_id}")
        for msg_id in range(1, 51):
            _seed_message(conn, dialog_id, message_id=msg_id)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 10,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    total_messages = sum(len(_group_messages(g)) for g in _response_groups(result))
    assert total_messages <= 10, f"Budget exceeded: {total_messages} messages returned"
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_reports_page_source_total_before_cap() -> None:
    conn = _make_db()
    for dialog_id in range(5000, 5025):
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0, entity_type="User", entity_name=f"User{dialog_id}")
        _seed_message(conn, dialog_id, message_id=1, text="unread")
    _seed_unread_state(conn, 6000, read_inbox_max_id=0, entity_type="User", entity_name="Large")
    for message_id in range(1, 301):
        _seed_message(conn, 6000, message_id=message_id, text="unread")

    server = make_server(conn, _TestClient())
    first = await server._dispatch({"method": "get_inbox", "limit": 40, "page": 1})
    second = await server._dispatch({"method": "get_inbox", "limit": 40, "page": 2})
    first_data = _response_data(first)
    second_data = _response_data(second)

    assert first_data["total_message_count"] == 325
    assert first_data["page_message_count"] == 20
    assert first_data["next_page"] == 2
    assert second_data["page_message_count"] == 305
    assert second_data["remaining_dialog_count"] == 0
    large_group = next(group for group in _response_groups(second) if group["dialog_id"] == 6000)
    assert len(_group_messages(large_group)) == 5


@pytest.mark.asyncio
async def test_list_unread_messages_exhausts_human_tier_before_bots_and_groups() -> None:
    conn = _make_db()
    for dialog_id, entity_type in [(1001, "User"), (1002, "User"), (1003, "Bot"), (1004, "Group")]:
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0, entity_type=entity_type, last_event_at=dialog_id)
        for message_id in range(1, 7):
            _seed_message(conn, dialog_id, message_id=message_id, sent_at=message_id)
    server = make_server(conn, _TestClient())

    first = await server._dispatch({"method": "get_inbox", "limit": 5, "messages_per_dialog": 3})
    groups = _response_groups(first)
    assert [group["dialog_id"] for group in groups] == [1002, 1001, 1003, 1004]
    assert [len(_group_messages(group)) for group in groups] == [3, 2, 0, 0]
    assert [message["message_id"] for message in _group_messages(groups[0])] == [4, 5, 6]
    assert _response_data(first)["total_message_count"] == 24
    assert _response_data(first)["page_message_count"] == 24

    second = await server._dispatch({"method": "get_inbox", "limit": 8, "messages_per_dialog": 3})
    assert [len(_group_messages(group)) for group in _response_groups(second)] == [3, 3, 2, 0]


@pytest.mark.asyncio
async def test_list_unread_messages_custom_dialog_page_preserves_source_counts() -> None:
    conn = _make_db()
    for dialog_id in range(1001, 1006):
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0, last_event_at=dialog_id)
        for message_id in range(1, 5):
            _seed_message(conn, dialog_id, message_id=message_id)
    server = make_server(conn, _TestClient())
    seen: list[int] = []
    for page, page_source_count, remaining, next_page in [(1, 8, 3, 2), (2, 8, 1, 3), (3, 4, 0, None)]:
        result = await server._dispatch(
            {"method": "get_inbox", "page": page, "dialogs_per_page": 2, "messages_per_dialog": 1}
        )
        data = _response_data(result)
        assert data["page_size"] == 2
        assert data["total_message_count"] == 20
        assert data["page_message_count"] == page_source_count
        assert data["remaining_dialog_count"] == remaining
        assert data["next_page"] == next_page
        for group in _response_groups(result):
            assert len(_group_messages(group)) == 1
            seen.append(cast(int, group["dialog_id"]))
    assert seen == [1005, 1004, 1003, 1002, 1001]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "messages_per_dialog", "dialogs_per_page", "expected_page_size", "expected_messages"),
    [(-10, -10, -10, 1, 1), (500, 500, 1, 1, 20), (500, 500, 500, 20, 100), ("bad", "bad", "bad", 20, 40)],
)
async def test_list_unread_messages_clamps_inbox_limits(
    limit: object,
    messages_per_dialog: object,
    dialogs_per_page: object,
    expected_page_size: int,
    expected_messages: int,
) -> None:
    conn = _make_db()
    for dialog_id in range(1001, 1022):
        _seed_unread_state(conn, dialog_id, read_inbox_max_id=0)
        for message_id in range(1, 22):
            _seed_message(conn, dialog_id, message_id=message_id)
    server = make_server(conn, _TestClient())
    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": limit,
            "messages_per_dialog": messages_per_dialog,
            "dialogs_per_page": dialogs_per_page,
        }
    )
    assert _response_data(result)["page_size"] == expected_page_size
    assert sum(len(_group_messages(group)) for group in _response_groups(result)) == expected_messages
    assert _response_data(result)["total_message_count"] == 441
    assert _response_data(result)["page_message_count"] == expected_page_size * 21
    assert _response_data(result)["next_page"] == 2


@pytest.mark.asyncio
async def test_list_unread_messages_dispatch_routing() -> None:
    """_dispatch routes 'list_unread_messages' to _list_unread_messages; empty DB → ok=True."""
    conn = _make_db()
    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch({"method": "get_inbox"})

    assert result["ok"] is True, f"list_unread_messages dispatch failed: {result}"
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_skips_non_synced_or_null() -> None:
    """Only status='synced' AND read_inbox_max_id IS NOT NULL dialogs appear in results."""
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10, status="synced")
    _seed_message(conn, 1001, message_id=11)
    _seed_unread_state(conn, 1002, read_inbox_max_id=10, status="access_lost")
    _seed_message(conn, 1002, message_id=11)
    _seed_unread_state(conn, 1003, read_inbox_max_id=None, status="synced")
    _seed_message(conn, 1003, message_id=11)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    groups = _response_groups(result)
    assert len(groups) == 1
    assert groups[0]["dialog_id"] == 1001
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_read_inbox_max_id_zero_returns_all() -> None:
    """read_inbox_max_id=0 is valid 'never read anything' — all messages are unread.
    Review-mandated test (Codex MEDIUM).
    """
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=0)
    _seed_message(conn, 1001, message_id=1)
    _seed_message(conn, 1001, message_id=2)
    _seed_message(conn, 1001, message_id=3)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    groups = _response_groups(result)
    assert len(groups) == 1
    assert groups[0]["unread_count"] == 3
    assert [m["message_id"] for m in _group_messages(groups[0])] == [1, 2, 3]
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_includes_recent_deleted_human_dm() -> None:
    """A human-DM message deleted before reading remains visible for the configured period."""
    now = int(time.time())
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10)
    _seed_unread_dialog(conn, 1001, type_="user")
    _seed_message(conn, 1001, message_id=11, is_deleted=0)
    _seed_message(conn, 1001, message_id=12, sender_id=1001, is_deleted=1, deleted_at=now)
    _seed_message(conn, 1001, message_id=14, sender_id=1001, is_deleted=1, deleted_at=now - 86_401)
    _seed_message(conn, 1001, message_id=13, is_deleted=0)

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    groups = _response_groups(result)
    assert len(groups) == 1
    assert groups[0]["unread_count"] == 3
    returned = {cast(int, m["message_id"]): m for m in _group_messages(groups[0])}
    assert sorted(returned) == [11, 12, 13]
    assert returned[12]["is_deleted"] == 1
    assert returned[12]["deleted_at"] == now
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_filter_excludes_ids_below_read_position() -> None:
    """message_id <= read_inbox_max_id excluded; strict > predicate."""
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10)
    _seed_message(conn, 1001, message_id=8)  # below — excluded
    _seed_message(conn, 1001, message_id=10)  # equal — excluded (strict >)
    _seed_message(conn, 1001, message_id=11)  # above — included
    _seed_message(conn, 1001, message_id=12)  # above — included

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    groups = _response_groups(result)
    assert len(groups) == 1
    assert groups[0]["unread_count"] == 2
    assert [m["message_id"] for m in _group_messages(groups[0])] == [11, 12]
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_list_unread_messages_response_reports_read_position_pending() -> None:
    """Response carries read-position pending count so callers detect incomplete coverage.
    Review-mandated by all 3 reviewers as HIGH priority.
    """
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10)
    _seed_message(conn, 1001, message_id=11)
    _seed_unread_state(conn, 1002, read_inbox_max_id=None)
    _seed_unread_state(conn, 1003, read_inbox_max_id=None)

    conn.execute("DELETE FROM dialogs WHERE dialog_id=1003")
    conn.execute("DELETE FROM entities WHERE id=1003")

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    data = _response_data(result)
    assert len(cast(list[dict[str, object]], data["groups"])) == 1
    assert data["read_position_pending_count"] == 2
    assert len(cast(list[dict[str, object]], data["read_position_pending_entities"])) == 2
    pending = {row["dialog_id"]: row for row in cast(list[dict[str, object]], data["read_position_pending_entities"])}
    assert pending[1002]["name_unavailable_reason"] is None
    assert pending[1003]["name_unavailable_reason"] == "identity_not_observed"
    cast(MagicMock, client).assert_not_called()


@pytest.mark.asyncio
async def test_inbox_covers_dialogs_whose_history_is_still_syncing() -> None:
    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=0, status="syncing")
    _seed_message(conn, 1001, message_id=11)
    _seed_unread_state(conn, 1002, read_inbox_max_id=None, status="syncing")

    result = await make_server(conn, _TestClient())._dispatch({"method": "get_inbox"})

    assert [(group["dialog_id"], group["unread_count"]) for group in _response_groups(result)] == [(1001, 1)]
    data = _response_data(result)
    assert data["read_position_pending_count"] == 1
    pending = cast(list[dict[str, object]], data["read_position_pending_entities"])
    assert [row["dialog_id"] for row in pending] == [1002]


@pytest.mark.asyncio
async def test_list_unread_messages_excludes_outgoing_and_service_messages() -> None:
    """Regression: CR-01 — out=1 and is_service=1 messages above read_inbox_max_id
    must NOT count as unread and must NOT appear in the returned message list.
    The inbox cursor (read_inbox_max_id) only tracks incoming messages, so
    outgoing and service messages with higher IDs are semantically already-read.
    """
    import time as _time

    conn = _make_db()
    _seed_unread_state(conn, 1001, read_inbox_max_id=10, entity_type="User", entity_name="Alice")
    # Incoming message above cursor — should be counted and returned
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, is_deleted, out, is_service) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0)",
        (1001, 11, int(_time.time()), "incoming", 99, "Alice"),
    )
    # Outgoing message above cursor — must NOT count as unread
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, is_deleted, out, is_service) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, 1, 0)",
        (1001, 12, int(_time.time()), "outgoing", 0, "Me"),
    )
    # Service message above cursor — must NOT count as unread
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, is_deleted, out, is_service) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, 0, 1)",
        (1001, 13, int(_time.time()), "", None, None),
    )
    conn.commit()

    client = _TestClient()
    server = make_server(conn, client)

    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    groups = _response_groups(result)
    assert len(groups) == 1, f"Expected 1 dialog group, got {len(groups)}"
    group = groups[0]
    assert group["unread_count"] == 1, f"Expected unread_count=1 (only incoming), got {group['unread_count']}"
    returned_ids = [m["message_id"] for m in _group_messages(group)]
    assert 11 in returned_ids, "Incoming message (id=11) must appear in results"
    assert 12 not in returned_ids, "Outgoing message (id=12) must NOT appear in inbox"
    assert 13 not in returned_ids, "Service message (id=13) must NOT appear in inbox"
    cast(MagicMock, client).assert_not_called()


# ---------------------------------------------------------------------------
# Helpers for Plan 33-01 tests (entities + telemetry tables)
# ---------------------------------------------------------------------------


def _make_db_with_entities(*, with_fts: bool = False) -> sqlite3.Connection:
    """Return an in-memory SQLite connection with sync.db schema + entities + telemetry."""
    conn = _make_db(with_fts=with_fts)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entities_type_updated ON entities(type, updated_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entities_username ON entities(username)")
    conn.execute(_RUNTIME_OBSERVATIONS_V54_DDL.replace("runtime_observations_v54", "runtime_observations"))
    conn.execute("CREATE INDEX idx_runtime_observations_time ON runtime_observations(observed_at_ms DESC, id DESC)")
    conn.execute("ALTER TABLE runtime_observations ADD COLUMN tool_capability TEXT")
    conn.execute("ALTER TABLE runtime_observations ADD COLUMN contract_version INTEGER")
    conn.execute("CREATE TABLE IF NOT EXISTS daemon_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


def _insert_entity(
    conn: sqlite3.Connection,
    entity_id: int,
    **kwargs: Unpack[_InsertEntityKwargs],
) -> None:
    import time as _time

    entity_type = kwargs.get("entity_type", "user")
    name = kwargs.get("name", "Test User")
    username = kwargs.get("username")
    name_normalized = kwargs.get("name_normalized")
    updated_at = kwargs.get("updated_at")

    if updated_at is None:
        updated_at = int(_time.time())
    conn.execute(
        "INSERT OR REPLACE INTO entities (id, type, name, username, name_normalized, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (entity_id, entity_type, name, username, name_normalized, updated_at),
    )
    conn.commit()


def _insert_telemetry(
    conn: sqlite3.Connection,
    **kwargs: Unpack[_InsertTelemetryKwargs],
) -> None:
    import time as _time

    tool_name = kwargs.get("tool_name", "ListDialogs")
    timestamp = kwargs.get("timestamp")
    duration_ms = kwargs.get("duration_ms", 50.0)
    result_count = kwargs.get("result_count", 10)
    has_cursor = kwargs.get("has_cursor", False)
    page_depth = kwargs.get("page_depth", 1)
    has_filter = kwargs.get("has_filter", False)
    error_type = kwargs.get("error_type")

    if timestamp is None:
        timestamp = _time.time()
    record_runtime_observation(
        conn,
        kind="mcp.call",
        tool_name=tool_name,
        observed_at_ms=int(timestamp * 1000),
        duration_ms=duration_ms,
        result_count=result_count,
        has_cursor=has_cursor,
        page_depth=page_depth,
        has_filter=has_filter,
        error_type=error_type,
    )
    conn.commit()


# ---------------------------------------------------------------------------
# record_telemetry (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"error_type": None}, ("success", None)),
        ({"error_type": "ValueError"}, ("exception", "exception")),
    ],
)
def test_normalize_telemetry_outcome_infers_legacy_events(
    event: dict[str, object],
    expected: tuple[str, str | None],
) -> None:
    assert _normalize_telemetry_outcome(event) == expected


@pytest.mark.parametrize("outcome", [42, "unknown"])
def test_normalize_telemetry_outcome_rejects_invalid_outcomes(outcome: object) -> None:
    result = _normalize_telemetry_outcome({"outcome": outcome})
    assert result == {"ok": False, "error": "invalid_input", "message": "outcome is invalid"}


def test_normalize_telemetry_outcome_success_discards_supplied_code() -> None:
    assert _normalize_telemetry_outcome({"outcome": "success", "error_code": "secret_code"}) == ("success", None)


@pytest.mark.parametrize("outcome", ["tool_error", "validation_error", "exception", "cancelled"])
def test_normalize_telemetry_outcome_accepts_safe_codes_for_errors(outcome: str) -> None:
    assert _normalize_telemetry_outcome({"outcome": outcome, "error_code": "dialog_not_found"}) == (
        outcome,
        "dialog_not_found",
    )


@pytest.mark.parametrize("error_code", [None, "DialogNotFound", "contains secret", "a" * 65])
@pytest.mark.parametrize("outcome", ["tool_error", "validation_error", "exception", "cancelled"])
def test_normalize_telemetry_outcome_falls_back_for_unsafe_error_codes(
    outcome: str,
    error_code: object,
) -> None:
    expected_code = "tool_error" if outcome == "tool_error" else outcome
    assert _normalize_telemetry_outcome({"outcome": outcome, "error_code": error_code}) == (outcome, expected_code)


@pytest.mark.asyncio
async def test_record_telemetry_inserts_row() -> None:
    """record_telemetry inserts a structured mcp.call runtime event."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    result, _, _ = await server._handle_client_line(
        json.dumps(
            {
                "method": "record_telemetry",
                "event": {
                    "tool_name": "ListDialogs",
                    "timestamp": time.time(),
                    "duration_ms": 123.4,
                    "result_count": 5,
                    "has_cursor": False,
                    "page_depth": 1,
                    "has_filter": True,
                    "error_type": None,
                },
            }
        ).encode(),
        "",
        None,
    )
    assert result["ok"] is True
    row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT tool_name, duration_ms, has_filter FROM runtime_observations WHERE kind='mcp.call'"
        ).fetchone(),
    )
    assert row is not None
    assert row[0] == "ListDialogs"
    assert row[1] == 123.4
    assert row[2] is True or row[2] == 1


@pytest.mark.asyncio
async def test_record_telemetry_returns_ok() -> None:
    """record_telemetry returns ok=True on success."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._record_telemetry(
        {
            "event": {
                "tool_name": "SearchMessages",
                "timestamp": 1700000000.0,
                "duration_ms": 50.0,
                "result_count": 0,
                "has_cursor": False,
                "page_depth": 1,
                "has_filter": False,
                "error_type": "NotFound",
            },
        }
    )
    assert result == {"ok": True}


@pytest.mark.asyncio
async def test_record_telemetry_does_not_prune_on_hot_write_path() -> None:
    """The hot telemetry writer leaves batched retention to maintenance."""
    conn = _make_db_with_entities()
    _insert_telemetry(conn, tool_name="AtBoundary")
    _insert_telemetry(conn, tool_name="Expired")
    server = make_server(conn)

    result = await server._record_telemetry(
        {
            "event": {
                "tool_name": "Current",
                "timestamp": time.time(),
                "duration_ms": 50.0,
                "result_count": 0,
                "has_cursor": False,
                "page_depth": 1,
                "has_filter": False,
                "error_type": None,
            }
        }
    )

    assert result == {"ok": True}
    tool_name_rows = cast(
        list[tuple[str]],
        conn.execute("SELECT tool_name FROM runtime_observations WHERE kind='mcp.call' ORDER BY tool_name").fetchall(),
    )
    assert [row[0] for row in tool_name_rows] == ["AtBoundary", "Current", "Expired"]


@pytest.mark.asyncio
async def test_record_telemetry_signals_bound_sink_for_idle_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    server_writer = await SQLiteWriter.open(db_path)
    sink = RuntimeObservationSink(
        db_path,
        writer=server_writer,
        retention_ttl_seconds=3600,
        policy=replace(RuntimeObservationConfig(), prune_every_writes=1, row_cap=2),
    )
    server = make_server(conn)
    server.bind_runtime_observation_sink(sink)
    try:
        for tool_name in ("Oldest", "Older"):
            record_runtime_observation(conn, kind="mcp.call", tool_name=tool_name)
        conn.commit()

        result = await server._record_telemetry(
            {
                "event": {
                    "tool_name": "DirectMcpOnly",
                    "timestamp": time.time(),
                    "duration_ms": 1.0,
                    "result_count": 0,
                    "has_cursor": False,
                    "page_depth": 1,
                    "has_filter": False,
                    "error_type": None,
                }
            }
        )
        assert result == {"ok": True}

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            rows = conn.execute("SELECT tool_name FROM runtime_observations ORDER BY id").fetchall()
            if [row[0] for row in rows] == ["Older", "DirectMcpOnly"]:
                break
            await asyncio.sleep(0.01)
        remaining = conn.execute("SELECT COUNT(*) FROM runtime_observations").fetchone()
        assert remaining is not None and remaining[0] == 2
        rows = conn.execute("SELECT tool_name FROM runtime_observations ORDER BY id").fetchall()
        assert [row[0] for row in rows] == ["Older", "DirectMcpOnly"]
    finally:
        await sink.aclose()
        await server_writer.aclose()
        conn.close()


@pytest.mark.asyncio
async def test_record_telemetry_enqueues_without_writing_loop_connection() -> None:
    conn = _make_db_with_entities()
    server = make_server(conn)
    sink = MagicMock()
    server.bind_runtime_observation_sink(cast(RuntimeObservationSink, sink))

    result = await server._record_telemetry(
        {
            "event": {
                "tool_name": "SignalFailure",
                "timestamp": time.time(),
                "duration_ms": 1.0,
                "result_count": 0,
                "has_cursor": False,
                "page_depth": 1,
                "has_filter": False,
                "error_type": None,
            }
        }
    )

    assert result == {"ok": True}
    sink.record.assert_called_once()
    assert sink.record.call_args.kwargs["kind"] == "mcp.call"
    assert conn.execute("SELECT tool_name FROM runtime_observations").fetchall() == []


@pytest.mark.asyncio
async def test_daemon_api_telemetry_insert_is_not_pruned_on_hot_path() -> None:
    conn = _make_db_with_entities()
    for tool_name in ("Oldest", "Older", "Recent"):
        record_runtime_observation(conn, kind="mcp.call", tool_name=tool_name)
    conn.commit()
    assert await make_server(conn)._record_telemetry({"event": {"tool_name": "Current"}}) == {"ok": True}

    assert [row[0] for row in conn.execute("SELECT tool_name FROM runtime_observations ORDER BY id")] == [
        "Oldest",
        "Older",
        "Recent",
        "Current",
    ]


@pytest.mark.asyncio
async def test_record_telemetry_db_failure() -> None:
    """record_telemetry returns ok=False on DB failure."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    conn.close()  # force DB failure
    result = await server._record_telemetry(
        {
            "event": {
                "tool_name": "X",
                "timestamp": 0,
                "duration_ms": 0,
                "result_count": 0,
                "has_cursor": False,
                "page_depth": 1,
                "has_filter": False,
                "error_type": None,
            },
        }
    )
    assert result["ok"] is False
    assert "error" in result


# ---------------------------------------------------------------------------
# get_usage_stats (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_usage_stats_returns_stats() -> None:
    """get_usage_stats returns tool_distribution, total_calls, and latency stats."""
    conn = _make_db_with_entities()
    import time as _time

    now = _time.time()
    _insert_telemetry(conn, tool_name="ListDialogs", timestamp=now, duration_ms=100.0)
    _insert_telemetry(conn, tool_name="ListDialogs", timestamp=now, duration_ms=200.0)
    _insert_telemetry(conn, tool_name="SearchMessages", timestamp=now, duration_ms=50.0)

    server = make_server(conn)
    result = await server._dispatch({"method": "get_usage_stats"})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    tool_distribution = cast(dict[str, int], data["tool_distribution"])
    assert data["total_calls"] == 3
    assert tool_distribution["ListDialogs"] == 2
    assert tool_distribution["SearchMessages"] == 1


@pytest.mark.asyncio
async def test_get_usage_stats_empty_table() -> None:
    """get_usage_stats with empty table returns zeroed stats (not error)."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "get_usage_stats"})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    assert data["total_calls"] == 0
    assert data["tool_distribution"] == {}


@pytest.mark.asyncio
async def test_get_usage_stats_respects_since() -> None:
    """get_usage_stats respects since parameter — only counts recent rows."""
    conn = _make_db_with_entities()
    import time as _time

    old_ts = _time.time() - 90 * 86400  # 90 days ago
    new_ts = _time.time() - 1  # 1 second ago
    _insert_telemetry(conn, tool_name="Old", timestamp=old_ts)
    _insert_telemetry(conn, tool_name="New", timestamp=new_ts)

    server = make_server(conn)
    since = int(_time.time()) - 7 * 86400  # last 7 days
    result = await server._dispatch({"method": "get_usage_stats", "since": since})
    assert result["ok"] is True
    data = cast(dict[str, object], result["data"])
    tool_distribution = cast(dict[str, int], data["tool_distribution"])
    assert data["total_calls"] == 1
    assert "New" in tool_distribution
    assert "Old" not in tool_distribution


# ---------------------------------------------------------------------------
# upsert_entities (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_entities_inserts_rows() -> None:
    """upsert_entities inserts/replaces rows in entities table."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch(
        {
            "method": "upsert_entities",
            "entities": [
                {"id": 100, "type": "user", "name": "Alice", "username": "alice"},
                {"id": 200, "type": "group", "name": "Dev Chat"},
            ],
        }
    )
    assert result["ok"] is True
    assert result["upserted"] == 2
    rows = cast(list[tuple[object, ...]], conn.execute("SELECT id, name FROM entities ORDER BY id").fetchall())
    assert len(rows) == 2
    assert tuple(rows[0]) == (100, "Alice")
    assert tuple(rows[1]) == (200, "Dev Chat")


@pytest.mark.asyncio
async def test_upsert_entities_computes_name_normalized() -> None:
    """upsert_entities computes name_normalized via latinize() for each entity."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    await server._dispatch(
        {
            "method": "upsert_entities",
            "entities": [
                {"id": 300, "type": "user", "name": "Николай"},
            ],
        }
    )
    row = cast(
        tuple[object, ...] | None, conn.execute("SELECT name_normalized FROM entities WHERE id = 300").fetchone()
    )
    assert row is not None
    assert row[0] is not None
    # latinize("Николай") should produce a Latin string
    name = cast(str, row[0])
    assert name == name.lower()
    assert all(c.isalnum() or c == " " for c in name)


@pytest.mark.asyncio
async def test_upsert_entities_empty_list() -> None:
    """upsert_entities with empty list returns ok=True, upserted=0."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "upsert_entities", "entities": []})
    assert result == {"ok": True, "upserted": 0}


@pytest.mark.asyncio
async def test_upsert_entities_replaces_on_conflict() -> None:
    """upsert_entities with same id replaces existing row (INSERT OR REPLACE)."""
    conn = _make_db_with_entities()
    _insert_entity(conn, 100, name="Old Name")
    server = make_server(conn)
    await server._dispatch(
        {
            "method": "upsert_entities",
            "entities": [{"id": 100, "type": "user", "name": "New Name"}],
        }
    )
    row = cast(tuple[object, ...] | None, conn.execute("SELECT name FROM entities WHERE id = 100").fetchone())
    assert row is not None
    assert row[0] == "New Name"


# ---------------------------------------------------------------------------
# resolve_entity (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_entity_exact_name() -> None:
    """resolve_entity with exact name match returns resolved result."""
    conn = _make_db_with_entities()
    import time as _time

    now = int(_time.time())
    _insert_entity(conn, 101, name="Alice Smith", name_normalized="alice smith", updated_at=now)

    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "Alice Smith"})
    data = cast(dict[str, object], result["data"])
    assert result["ok"] is True
    assert data["result"] == "resolved"
    assert data["entity_id"] == 101
    assert data["display_name"] == "Alice Smith"


@pytest.mark.asyncio
async def test_resolve_entity_directory_entry_remains_candidate_when_old() -> None:
    """A stored user name remains a candidate regardless of observation age."""
    conn = _make_db_with_entities()
    now = 2_000_000_000
    ttl = make_daemon_api_policy().user_directory_ttl_seconds
    _insert_entity(
        conn,
        101,
        entity_type="User",
        name="Alice Smith",
        name_normalized="alice smith",
        updated_at=now - ttl,
    )

    with patch("mcp_telegram.daemon_api.time.time", return_value=now):
        result = await make_server(conn)._dispatch({"method": "resolve_entity", "query": "Alice Smith"})

    assert _response_data(result)["result"] == "resolved"
    assert _response_data(result)["entity_id"] == 101


@pytest.mark.asyncio
async def test_resolve_group_directory_entry_remains_candidate_when_old() -> None:
    """A stored group name remains a candidate regardless of observation age."""
    conn = _make_db_with_entities()
    now = 2_000_000_000
    ttl = make_daemon_api_policy().group_directory_ttl_seconds
    _insert_entity(
        conn,
        102,
        entity_type="Channel",
        name="Team Chat",
        name_normalized="team chat",
        updated_at=now - ttl,
    )

    with patch("mcp_telegram.daemon_api.time.time", return_value=now):
        result = await make_server(conn)._dispatch({"method": "resolve_entity", "query": "Team Chat"})

    assert _response_data(result)["result"] == "resolved"
    assert _response_data(result)["entity_id"] == 102


def test_resolver_enrichment_entry_remains_available_when_old() -> None:
    """Stored username and type remain available regardless of observation age."""
    conn = _make_db_with_entities()
    now = 2_000_000_000
    ttl = make_daemon_api_policy().resolver_enrichment_ttl_seconds
    _insert_entity(conn, 101, entity_type="User", username="alice", updated_at=now - ttl)

    with patch("mcp_telegram.daemon_api.time.time", return_value=now):
        assert _ResolverEntityCache(conn).get(101, ttl) == {"username": "alice", "type": "User"}


@pytest.mark.asyncio
async def test_resolve_entity_username_lookup() -> None:
    """resolve_entity with @username query looks up entities by username column."""
    conn = _make_db_with_entities()
    import time as _time

    now = int(_time.time())
    _insert_entity(conn, 102, name="Bob", username="bobby", updated_at=now)

    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "@bobby"})
    data = cast(dict[str, object], result["data"])
    assert result["ok"] is True
    assert data["result"] == "resolved"
    assert data["entity_id"] == 102
    assert data["display_name"] == "Bob"


@pytest.mark.asyncio
async def test_resolve_entity_not_found() -> None:
    """resolve_entity with no match returns not_found result."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "Nobody"})
    assert result["ok"] is True
    assert cast(dict[str, object], result["data"])["result"] == "not_found"


@pytest.mark.asyncio
async def test_resolve_entity_username_not_found() -> None:
    """resolve_entity with @username that doesn't exist returns not_found."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "@nobody"})
    assert result["ok"] is True
    assert cast(dict[str, object], result["data"])["result"] == "not_found"


@pytest.mark.asyncio
async def test_resolve_entity_missing_query() -> None:
    """resolve_entity with empty query returns ok=False, error=missing_query."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": ""})
    assert result["ok"] is False
    assert result["error"] == "missing_query"


@pytest.mark.asyncio
async def test_resolve_entity_fuzzy_candidates() -> None:
    """resolve_entity with fuzzy match returns candidates list."""
    conn = _make_db_with_entities()
    import time as _time

    now = int(_time.time())
    _insert_entity(conn, 201, name="Alex", name_normalized="alex", entity_type="user", updated_at=now)
    _insert_entity(conn, 202, name="Alexa", name_normalized="alexa", entity_type="user", updated_at=now)

    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "Alex"})
    assert result["ok"] is True
    # With two similar single-word matches, resolver returns candidates
    assert cast(dict[str, object], result["data"])["result"] in ("resolved", "candidates")


@pytest.mark.asyncio
async def test_resolve_entity_pascalcase_type_forward_compat() -> None:
    """resolve_entity finds entities written with PascalCase type (new vocabulary)."""
    conn = _make_db_with_entities()
    import time as _time

    now = int(_time.time())
    _insert_entity(conn, 201, entity_type="User", name="Carlos New", name_normalized="carlos new", updated_at=now)

    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "Carlos New"})
    data = cast(dict[str, object], result["data"])
    assert result["ok"] is True
    assert data["result"] == "resolved"
    assert data["entity_id"] == 201


# ---------------------------------------------------------------------------
# dispatch routing for new methods (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_routes_record_telemetry() -> None:
    """_dispatch routes 'record_telemetry' correctly."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch(
        {
            "method": "record_telemetry",
            "event": {
                "tool_name": "X",
                "timestamp": 0,
                "duration_ms": 0,
                "result_count": 0,
                "has_cursor": False,
                "page_depth": 1,
                "has_filter": False,
                "error_type": None,
            },
        }
    )
    assert result.get("error") != "unknown_method"


@pytest.mark.asyncio
async def test_dispatch_routes_get_usage_stats() -> None:
    """_dispatch routes 'get_usage_stats' correctly."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "get_usage_stats"})
    assert result.get("error") != "unknown_method"


@pytest.mark.asyncio
async def test_dispatch_routes_upsert_entities() -> None:
    """_dispatch routes 'upsert_entities' correctly."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "upsert_entities", "entities": []})
    assert result.get("error") != "unknown_method"


@pytest.mark.asyncio
async def test_dispatch_routes_resolve_entity() -> None:
    """_dispatch routes 'resolve_entity' correctly."""
    conn = _make_db_with_entities()
    server = make_server(conn)
    result = await server._dispatch({"method": "resolve_entity", "query": "test"})
    assert result.get("error") != "unknown_method"


# ---------------------------------------------------------------------------
# DaemonConnection convenience wrappers (Plan 33-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_connection_record_telemetry_payload() -> None:
    """DaemonConnection.record_telemetry sends correct JSON payload."""
    from mcp_telegram.daemon_client import DaemonConnection

    reader = asyncio.StreamReader()
    writer = MagicMock()

    sent_data: list[bytes] = []
    writer.write = lambda data: sent_data.append(data)
    writer.drain = AsyncMock()

    conn = DaemonConnection(reader, writer)

    # Feed a response so request() completes
    reader.feed_data(json.dumps({"ok": True}).encode() + b"\n")

    event = {"tool_name": "X", "timestamp": 1.0}
    await conn.record_telemetry(event=event)

    payload = cast(dict[str, object], json.loads(sent_data[0].decode().strip()))
    assert payload["method"] == "record_telemetry"
    assert payload["event"] == event


@pytest.mark.asyncio
async def test_daemon_connection_get_usage_stats_payload() -> None:
    """DaemonConnection.get_usage_stats sends correct JSON payload."""
    from mcp_telegram.daemon_client import DaemonConnection

    reader = asyncio.StreamReader()
    writer = MagicMock()

    sent_data: list[bytes] = []
    writer.write = lambda data: sent_data.append(data)
    writer.drain = AsyncMock()

    conn = DaemonConnection(reader, writer)
    reader.feed_data(json.dumps({"ok": True, "data": {}}).encode() + b"\n")

    await conn.get_usage_stats()

    payload = cast(dict[str, object], json.loads(sent_data[0].decode().strip()))
    assert payload["method"] == "get_usage_stats"
    assert "since" not in payload  # default: no since param


@pytest.mark.asyncio
async def test_daemon_connection_get_usage_stats_with_since() -> None:
    """DaemonConnection.get_usage_stats with since sends the parameter."""
    from mcp_telegram.daemon_client import DaemonConnection

    reader = asyncio.StreamReader()
    writer = MagicMock()

    sent_data: list[bytes] = []
    writer.write = lambda data: sent_data.append(data)
    writer.drain = AsyncMock()

    conn = DaemonConnection(reader, writer)
    reader.feed_data(json.dumps({"ok": True, "data": {}}).encode() + b"\n")

    await conn.get_usage_stats(since=1000)

    payload = cast(dict[str, object], json.loads(sent_data[0].decode().strip()))
    assert payload["since"] == 1000


@pytest.mark.asyncio
async def test_daemon_connection_upsert_entities_payload() -> None:
    """DaemonConnection.upsert_entities sends correct JSON payload."""
    from mcp_telegram.daemon_client import DaemonConnection

    reader = asyncio.StreamReader()
    writer = MagicMock()

    sent_data: list[bytes] = []
    writer.write = lambda data: sent_data.append(data)
    writer.drain = AsyncMock()

    conn = DaemonConnection(reader, writer)
    reader.feed_data(json.dumps({"ok": True, "upserted": 1}).encode() + b"\n")

    entities = [{"id": 1, "type": "user", "name": "A"}]
    await conn.upsert_entities(entities=entities)

    payload = cast(dict[str, object], json.loads(sent_data[0].decode().strip()))
    assert payload["method"] == "upsert_entities"
    assert payload["entities"] == entities


@pytest.mark.asyncio
async def test_daemon_connection_resolve_entity_payload() -> None:
    """DaemonConnection.resolve_entity sends correct JSON payload."""
    from mcp_telegram.daemon_client import DaemonConnection

    reader = asyncio.StreamReader()
    writer = MagicMock()

    sent_data: list[bytes] = []
    writer.write = lambda data: sent_data.append(data)
    writer.drain = AsyncMock()

    conn = DaemonConnection(reader, writer)
    reader.feed_data(json.dumps({"ok": True, "data": {"result": "not_found"}}).encode() + b"\n")

    await conn.resolve_entity(query="Alice")

    payload = cast(dict[str, object], json.loads(sent_data[0].decode().strip()))
    assert payload["method"] == "resolve_entity"
    assert payload["query"] == "Alice"


# ---------------------------------------------------------------------------
# daemon.py startup wiring (Plan 33-01)
# ---------------------------------------------------------------------------


def test_daemon_imports_migrate_legacy_databases() -> None:
    """daemon.py imports migrate_legacy_databases from sync_db."""
    from mcp_telegram import daemon

    assert hasattr(daemon, "migrate_legacy_databases")


# ---------------------------------------------------------------------------
# Phase 35-01: _build_list_messages_query — dynamic SQL builder
# ---------------------------------------------------------------------------


def test_build_list_messages_query_exists() -> None:
    """_build_list_messages_query is owned by reading.sqlite_projection."""
    assert callable(_build_list_messages_query)


def test_build_list_messages_query_basic_shape() -> None:
    """_build_list_messages_query returns (sql, params) with edit_date and topic_title columns."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req())
    assert "edit_date" in sql
    assert "topic_title" in sql or "tm.title" in sql
    assert "topic_metadata" in sql
    assert "message_versions" in sql
    assert params["limit"] == 10
    assert params["dialog_id"] == 1
    assert "self_id" in params  # Phase 39.1-02: always bound


def test_build_list_messages_query_direction_newest() -> None:
    """_build_list_messages_query with direction=newest uses DESC order."""
    sql, _ = _build_list_messages_query(_build_list_messages_query_req(direction="newest"))
    assert "DESC" in sql.upper()


def test_build_list_messages_query_direction_oldest() -> None:
    """_build_list_messages_query with direction=oldest uses ASC order."""
    sql, _ = _build_list_messages_query(_build_list_messages_query_req(direction="oldest"))
    assert "ASC" in sql.upper()


def test_build_list_messages_query_sender_id_filter() -> None:
    """_build_list_messages_query with sender_id filters on effective sender identity."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req(sender_id=42))
    assert ":filter_sender_id" in sql
    assert ":self_id" in sql
    assert 42 in params.values()


def test_build_list_messages_query_topic_filter() -> None:
    """_build_list_messages_query with topic_id adds forum_topic_id filter."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req(topic_id=5))
    assert "forum_topic_id" in sql
    assert 5 in params.values()


def test_build_list_messages_query_unread_filter() -> None:
    """_build_list_messages_query with unread_after_id adds message_id > :unread_after_id clause."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req(unread_after_id=100))
    assert "message_id" in sql
    assert 100 in params.values()


def test_build_list_messages_query_cursor_newest() -> None:
    """_build_list_messages_query with cursor and direction=newest uses message_id < :anchor."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req(anchor_msg_id=500, direction="newest"))
    assert "<" in sql
    assert 500 in params.values()


def test_build_list_messages_query_cursor_oldest() -> None:
    """_build_list_messages_query with cursor and direction=oldest uses message_id > :anchor."""
    sql, params = _build_list_messages_query(_build_list_messages_query_req(anchor_msg_id=500, direction="oldest"))
    assert ">" in sql
    assert 500 in params.values()


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — pagination (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_pagination_sync_db() -> None:
    """list_messages with synced dialog + limit=2 returns 2 msgs and a next_navigation token."""
    DIALOG_ID = 9001
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="msg 101", sent_at=1700000001)
    _insert_message(conn, DIALOG_ID, 102, text="msg 102", sent_at=1700000002)
    _insert_message(conn, DIALOG_ID, 103, text="msg 103", sent_at=1700000003)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 2})

    assert result["ok"] is True, f"Unexpected error: {result}"
    data = result["data"]
    assert len(data["messages"]) == 2
    assert data.get("next_navigation") is not None, "Expected next_navigation token"


@pytest.mark.asyncio
async def test_list_messages_pagination_cursor_continues() -> None:
    """list_messages with navigation token continues from cursor position."""
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    DIALOG_ID = 9002
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="msg 101", sent_at=1700000001)
    _insert_message(conn, DIALOG_ID, 102, text="msg 102", sent_at=1700000002)
    _insert_message(conn, DIALOG_ID, 103, text="msg 103", sent_at=1700000003)
    _insert_message(conn, DIALOG_ID, 104, text="msg 104", sent_at=1700000004)

    # Get first page, cursor at msg 103 (newest-first, so 104 and 103 returned)
    token = encode_history_navigation(103, DIALOG_ID, direction=HistoryDirection.NEWEST, message_state="sent")

    server = make_server(conn)
    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 2, "navigation": token, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    # cursor=103 with direction=newest → message_id < 103 → returns 102, 101
    assert all(cast(int, m["message_id"]) < 103 for m in messages), (
        f"Expected messages before 103, got: {[m['message_id'] for m in messages]}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "expected_ids", "expected_anchor_sent_at"),
    [
        ("oldest", [100, 50], 100),
        ("newest", [50, 100], 200),
    ],
)
async def test_list_messages_pagination_uses_composite_sent_anchor(
    direction: str, expected_ids: list[int], expected_anchor_sent_at: int
) -> None:
    """The sent-time cursor survives message-id/date inversions between pages."""
    from mcp_telegram.pagination import decode_navigation_token

    dialog_id = 9012
    conn = _make_db()
    _insert_synced_dialog(conn, dialog_id, status="synced")
    _insert_message(conn, dialog_id, 100, sent_at=100, text="older date, larger id")
    _insert_message(conn, dialog_id, 50, sent_at=200, text="newer date, smaller id")

    server = make_server(conn)
    first = await server._list_messages(
        {"dialog_id": dialog_id, "direction": direction, "limit": 1, "message_state": "sent"}
    )
    token = first["data"]["next_navigation"]
    assert token is not None
    assert decode_navigation_token(token).sent_at == expected_anchor_sent_at

    second = await server._list_messages(
        {"dialog_id": dialog_id, "direction": direction, "limit": 1, "navigation": token, "message_state": "sent"}
    )

    assert [row["message_id"] for row in first["data"]["messages"] + second["data"]["messages"]] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "anchor_message_id", "expected_ids"),
    [
        ("oldest", 100, [50]),
        ("newest", 50, [100]),
    ],
)
async def test_list_messages_legacy_cursor_looks_up_local_composite_anchor(
    direction: str, anchor_message_id: int, expected_ids: list[int]
) -> None:
    """Legacy sent cursors regain their timestamp from sync.db without a gateway read."""
    dialog_id = 9013
    conn = _make_db()
    _insert_synced_dialog(conn, dialog_id, status="synced")
    _insert_message(conn, dialog_id, 100, sent_at=100, text="older date, larger id")
    _insert_message(conn, dialog_id, 50, sent_at=200, text="newer date, smaller id")
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    token = encode_history_navigation(
        anchor_message_id,
        dialog_id,
        direction=HistoryDirection(direction),
        message_state="sent",
    )

    result = await make_server(conn)._list_messages(
        {"dialog_id": dialog_id, "direction": direction, "limit": 1, "navigation": token, "message_state": "sent"}
    )

    assert [row["message_id"] for row in result["data"]["messages"]] == expected_ids


@pytest.mark.asyncio
async def test_list_messages_pagination_wrong_dialog_error() -> None:
    """list_messages with navigation token for wrong dialog returns error."""
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    DIALOG_ID = 9003
    OTHER_DIALOG = 9099
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="msg 101", sent_at=1700000001)

    # Token for a different dialog
    token = encode_history_navigation(101, OTHER_DIALOG, direction=HistoryDirection.NEWEST, message_state="sent")

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "navigation": token})

    assert result["ok"] is False
    assert "error" in result


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — direction (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_direction_oldest() -> None:
    """list_messages with direction=oldest returns messages ORDER BY message_id ASC."""
    DIALOG_ID = 9010
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="first", sent_at=1700000001)
    _insert_message(conn, DIALOG_ID, 102, text="second", sent_at=1700000002)
    _insert_message(conn, DIALOG_ID, 103, text="third", sent_at=1700000003)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "direction": "oldest"})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    ids = [cast(int, m["message_id"]) for m in messages]
    assert ids == sorted(ids), f"Expected ascending order, got: {ids}"


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["newest", None])
async def test_list_messages_direction_newest(direction: str | None) -> None:
    """list_messages with direction=newest returns messages ORDER BY message_id DESC."""
    DIALOG_ID = 9011
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="first", sent_at=1700000001)
    _insert_message(conn, DIALOG_ID, 102, text="second", sent_at=1700000002)
    _insert_message(conn, DIALOG_ID, 103, text="third", sent_at=1700000003)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "direction": direction})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    ids = [cast(int, m["message_id"]) for m in messages]
    assert ids == sorted(ids, reverse=True), f"Expected descending order, got: {ids}"


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — sender filter (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_sender_filter() -> None:
    """list_messages with sender_id=42 returns only messages from sender_id=42."""
    DIALOG_ID = 9020
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="from alice", sender_id=42)
    _insert_message(conn, DIALOG_ID, 102, text="from bob", sender_id=99)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "sender_id": 42})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["message_id"] == 101
    assert messages[0]["sender_id"] == 42


@pytest.mark.asyncio
async def test_list_messages_sender_name_filter() -> None:
    """Names identify the author even when the stored message label differs."""
    DIALOG_ID = 9021
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _seed_entity_p39(conn, 42, "Alice Example")
    _insert_message(conn, DIALOG_ID, 101, text="from alice", sender_id=42, sender_first_name="Old")
    _insert_message(conn, DIALOG_ID, 102, text="from bob", sender_id=99, sender_first_name="Bob")

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "sender_name": "alice example"})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["message_id"] == 101


@pytest.mark.asyncio
async def test_list_messages_sender_filter_dm_outgoing_effective_sender_id() -> None:
    """DM sender_id filter matches effective sender identity for outgoing rows."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=101,
        sender_id=None,
        sender_first_name=None,
        out=1,
        is_service=0,
    )
    conn.commit()

    server = make_server(conn)
    server.self_id = 99999

    result = await server._list_messages({"dialog_id": 268071163, "limit": 10, "sender_id": 99999})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert [cast(int, message["message_id"]) for message in messages] == [101]
    assert messages[0]["effective_sender_id"] == 99999


@pytest.mark.asyncio
async def test_list_messages_sender_name_filter_dm_outgoing_effective_sender_name() -> None:
    """DM sender_name filter matches resolved effective sender name for outgoing rows."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_entity_p39(conn, entity_id=99999, name="Me")
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=101,
        sender_id=None,
        sender_first_name=None,
        out=1,
        is_service=0,
    )
    conn.commit()

    server = make_server(conn)
    server.self_id = 99999

    result = await server._list_messages({"dialog_id": 268071163, "limit": 10, "sender_name": "me"})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert [cast(int, message["message_id"]) for message in messages] == [101]
    assert messages[0]["sender_first_name"] == "Me"


@pytest.mark.asyncio
async def test_list_messages_sender_filter_dm_incoming_effective_sender_id() -> None:
    """DM sender_id filter matches effective sender identity for incoming rows."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=101,
        sender_id=None,
        sender_first_name=None,
        out=0,
        is_service=0,
    )
    conn.commit()

    server = make_server(conn)
    server.self_id = 99999

    result = await server._list_messages({"dialog_id": 268071163, "limit": 10, "sender_id": 268071163})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert [cast(int, message["message_id"]) for message in messages] == [101]
    assert messages[0]["effective_sender_id"] == 268071163


@pytest.mark.asyncio
async def test_list_messages_sender_name_filter_dm_incoming_effective_sender_name() -> None:
    """DM sender_name filter matches resolved effective sender name for incoming rows."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_entity_p39(conn, entity_id=268071163, name="Peer")
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=101,
        sender_id=None,
        sender_first_name=None,
        out=0,
        is_service=0,
    )
    conn.commit()

    server = make_server(conn)
    server.self_id = 99999

    result = await server._list_messages({"dialog_id": 268071163, "limit": 10, "sender_name": "peer"})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert [cast(int, message["message_id"]) for message in messages] == [101]
    assert messages[0]["sender_first_name"] == "Peer"


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — topic filter (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_topic_filter() -> None:
    """list_messages with topic_id=5 returns only messages with forum_topic_id=5."""
    DIALOG_ID = 9030
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="topic 5 msg", forum_topic_id=5)
    _insert_message(conn, DIALOG_ID, 102, text="topic 7 msg", forum_topic_id=7)
    _insert_message(conn, DIALOG_ID, 103, text="no topic msg", forum_topic_id=None)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "topic_id": 5})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["message_id"] == 101
    assert messages[0]["forum_topic_id"] == 5


@pytest.mark.asyncio
async def test_reinspection_preserves_local_history_horizon(tmp_path: Path) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    _insert_synced_dialog(conn, 9033, status="synced", last_synced_at=1700000000)
    _insert_message(conn, 9033, 101, text="retained", forum_topic_id=5)
    server = make_server(conn)
    sink = MagicMock()
    sink.offer.return_value = True
    server.bind_demand_sink(sink)
    result = await server._dispatch({"method": "mark_dialog_for_sync", "dialog_id": 9033, "enable": True})
    assert cast(dict[str, object], result["data"])["action"] == "queue_full_history"
    server._conn.commit()
    status = await server._get_sync_status({"dialog_id": 9033})
    assert status["data"]["history_sync_state"] == "syncing"
    assert status["data"]["history_depth_state"] == "complete"
    assert status["data"]["history_complete_at"] == 1700000000
    read = await server._list_messages({"dialog_id": 9033, "message_state": "sent", "topic_id": 5})
    assert read["data"]["observation_horizon_at"] == 1700000000
    assert read["data"]["messages"][0]["message_id"] == 101


@pytest.mark.asyncio
async def test_list_messages_known_topic_with_no_local_rows_stays_local_and_unknown() -> None:
    """Topic metadata is not a receipt for old message attribution."""
    dialog_id = 9031
    topic_id = 306001
    conn = _make_db()
    _insert_synced_dialog(conn, dialog_id, status="synced")
    _insert_topic_metadata(conn, dialog_id, topic_id=topic_id, title="Bot topic")
    _insert_message(conn, dialog_id, 100, text="stored without topic", forum_topic_id=None)

    client = _TestClient()
    client.iter_messages = AsyncMock(side_effect=AssertionError("synced topic reads must not acquire Telegram history"))
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": dialog_id, "limit": 10, "topic_id": topic_id, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert result["data"]["source"] == "sync_db"
    assert _response_messages(result) == []
    assert result["data"]["selection_state"] == "unknown"
    assert result["data"]["topic_attribution"]["state"] == "unknown"
    assert result["data"]["topic_attribution"]["unassigned_message_count"] == 1

    _insert_message(conn, dialog_id, 101, text="another unassigned", forum_topic_id=None)
    conn.execute("UPDATE messages SET is_deleted = 1 WHERE dialog_id = ? AND message_id = 100", (dialog_id,))
    conn.commit()
    updated = await server._list_messages(
        {"dialog_id": dialog_id, "limit": 10, "topic_id": topic_id, "message_state": "sent"}
    )
    assert updated["data"]["topic_attribution"] == result["data"]["topic_attribution"]
    conn.execute("UPDATE messages SET is_deleted = 1 WHERE dialog_id = ? AND message_id = 101", (dialog_id,))
    conn.commit()
    updated = await server._list_messages(
        {"dialog_id": dialog_id, "limit": 10, "topic_id": topic_id, "message_state": "sent"}
    )
    assert updated["data"]["topic_attribution"]["unassigned_message_count"] == 0


@pytest.mark.asyncio
async def test_list_messages_unknown_topic_for_synced_dialog_does_not_call_telegram() -> None:
    dialog_id = 9032
    topic_id = 306001
    conn = _make_db()
    _insert_synced_dialog(conn, dialog_id, status="synced")

    async def _unexpected_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        raise AssertionError("unknown dialog/topic pair must remain a local empty result")
        yield

    client = _TestClient()
    client.iter_messages = _unexpected_iter_messages
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": dialog_id, "limit": 10, "topic_id": topic_id, "message_state": "sent"}
    )

    assert result["ok"] is True
    assert result["data"]["source"] == "sync_db"
    assert _response_messages(result) == []
    assert result["data"]["selection_state"] == "unknown"


@pytest.mark.asyncio
async def test_list_messages_unread_filter() -> None:
    """list_messages with unread_after_id=100 returns only messages with message_id > 100."""
    DIALOG_ID = 9040
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 99, text="old msg", sent_at=1700000001)
    _insert_message(conn, DIALOG_ID, 100, text="boundary msg", sent_at=1700000002)
    _insert_message(conn, DIALOG_ID, 101, text="new msg", sent_at=1700000003)
    _insert_message(conn, DIALOG_ID, 102, text="newer msg", sent_at=1700000004)

    server = make_server(conn)
    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 10, "unread_after_id": 100, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    msg_ids = {m["message_id"] for m in messages}
    assert 99 not in msg_ids
    assert 100 not in msg_ids
    assert 101 in msg_ids
    assert 102 in msg_ids


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — edit_date (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_edit_date_sync_db() -> None:
    """sync.db path returns edit_date from message_versions (MAX edit_date per message)."""
    DIALOG_ID = 9050
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="edited msg", sent_at=1700000001)
    _insert_message_version(conn, DIALOG_ID, 101, version=1, edit_date=1700001000)
    _insert_message_version(conn, DIALOG_ID, 101, version=2, edit_date=1700002000)
    _insert_message(conn, DIALOG_ID, 102, text="unedited msg", sent_at=1700000002)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    msgs_by_id = {m["message_id"]: m for m in messages}

    # Edited message should have edit_date = MAX(1700001000, 1700002000) = 1700002000
    assert "edit_date" in msgs_by_id[101], "edit_date key must be present in message dict"
    assert msgs_by_id[101]["edit_date"] == 1700002000

    # Unedited message should have edit_date = None
    assert msgs_by_id[102].get("edit_date") is None


@pytest.mark.asyncio
async def test_list_messages_no_edit_date_is_none() -> None:
    """Messages without edits have edit_date=None in the response."""
    DIALOG_ID = 9051
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="never edited", sent_at=1700000001)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert messages[0]["edit_date"] is None


# ---------------------------------------------------------------------------
# Phase 35-01: list_messages — topic_title label (sync.db)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_topic_label() -> None:
    """sync.db path returns topic_title from LEFT JOIN topic_metadata when forum_topic_id is set."""
    DIALOG_ID = 9060
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_topic_metadata(conn, DIALOG_ID, topic_id=5, title="General Discussion")
    _insert_message(conn, DIALOG_ID, 101, text="topic msg", forum_topic_id=5)
    _insert_message(conn, DIALOG_ID, 102, text="no topic msg", forum_topic_id=None)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    msgs_by_id = {m["message_id"]: m for m in messages}

    assert "topic_title" in msgs_by_id[101], "topic_title key must be present"
    assert msgs_by_id[101]["topic_title"] == "General Discussion"
    assert msgs_by_id[102].get("topic_title") is None


@pytest.mark.asyncio
async def test_list_messages_general_topic_title_fallback() -> None:
    """Telegram's General topic id is readable before topic_metadata is refreshed."""
    DIALOG_ID = 9061
    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    _insert_message(conn, DIALOG_ID, 101, text="general topic msg", forum_topic_id=1)

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10})

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    assert messages[0]["forum_topic_id"] == 1
    assert messages[0]["topic_title"] == "General"


# ---------------------------------------------------------------------------
# list_messages — unenrolled local history: navigation token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_unenrolled_navigation_reads_local_anchor() -> None:
    """Legacy navigation resolves an unenrolled dialog's retained local anchor."""
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    DIALOG_ID = 9070

    captured_kwargs: dict = {}

    async def _fake_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        captured_kwargs.update(kwargs)
        return
        yield  # make it an async generator

    conn = _make_db()
    _insert_message(conn, DIALOG_ID, 199, text="older", sent_at=100)
    _insert_message(conn, DIALOG_ID, 200, text="anchor", sent_at=200)
    client = _TestClient()
    client.iter_messages = _fake_iter_messages
    server = make_server(conn, client)

    token = encode_history_navigation(200, DIALOG_ID, direction=HistoryDirection.NEWEST, message_state="sent")
    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 10, "navigation": token, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert captured_kwargs == {}
    assert [m["message_id"] for m in _response_messages(result)] == [199]


@pytest.mark.asyncio
async def test_list_messages_unenrolled_direction_oldest_is_local() -> None:
    """Oldest ordering applies to retained history without enrollment."""
    DIALOG_ID = 9071

    captured_kwargs: dict = {}

    async def _fake_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        captured_kwargs.update(kwargs)
        return
        yield  # make it an async generator

    conn = _make_db()
    _insert_message(conn, DIALOG_ID, 1, text="older", sent_at=100)
    _insert_message(conn, DIALOG_ID, 2, text="newer", sent_at=200)
    client = _TestClient()
    client.iter_messages = _fake_iter_messages
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 10, "direction": "oldest", "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert captured_kwargs == {}
    assert [m["message_id"] for m in _response_messages(result)] == [1, 2]


# ---------------------------------------------------------------------------
# list_messages — unenrolled local history: sender/topic/unread filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_unenrolled_sender_id_filters_local_rows() -> None:
    """Exact sender filtering does not require history enrollment."""
    DIALOG_ID = 9080

    captured_kwargs: dict = {}

    async def _fake_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        captured_kwargs.update(kwargs)
        return
        yield

    conn = _make_db()
    _insert_message(conn, DIALOG_ID, 1, text="selected", sender_id=42)
    _insert_message(conn, DIALOG_ID, 2, text="excluded", sender_id=43)
    client = _TestClient()
    client.iter_messages = _fake_iter_messages
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 10, "sender_id": 42, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert captured_kwargs == {}
    assert [m["message_id"] for m in _response_messages(result)] == [1]


@pytest.mark.asyncio
async def test_list_messages_unenrolled_topic_id_filters_local_rows() -> None:
    """Exact topic filtering uses retained attribution without an RPC."""
    DIALOG_ID = 9081

    captured_kwargs: dict = {}

    async def _fake_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        captured_kwargs.update(kwargs)
        return
        yield

    conn = _make_db()
    _insert_message(conn, DIALOG_ID, 1, text="selected", forum_topic_id=5)
    _insert_message(conn, DIALOG_ID, 2, text="excluded", forum_topic_id=6)
    client = _TestClient()
    client.iter_messages = _fake_iter_messages
    server = make_server(conn, client)

    result = await server._list_messages({"dialog_id": DIALOG_ID, "limit": 10, "topic_id": 5, "message_state": "sent"})

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert captured_kwargs == {}
    assert [m["message_id"] for m in _response_messages(result)] == [1]


@pytest.mark.asyncio
async def test_list_messages_unenrolled_unread_boundary_filters_local_rows() -> None:
    """An explicit read boundary filters retained history locally."""
    DIALOG_ID = 9082

    captured_kwargs: dict = {}

    async def _fake_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        captured_kwargs.update(kwargs)
        return
        yield

    conn = _make_db()
    _insert_message(conn, DIALOG_ID, 100, text="boundary")
    _insert_message(conn, DIALOG_ID, 101, text="unread")
    client = _TestClient()
    client.iter_messages = _fake_iter_messages
    server = make_server(conn, client)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "limit": 10, "unread_after_id": 100, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    assert captured_kwargs == {}
    assert [m["message_id"] for m in _response_messages(result)] == [101]


# ---------------------------------------------------------------------------
# context_message_id — _list_messages_context_window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_context_window_centred() -> None:
    """context_message_id returns messages centred on anchor (before + anchor + after)."""
    DIALOG_ID = 7001

    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    for mid in range(1, 11):
        _insert_message(conn, DIALOG_ID, mid, text=f"msg {mid}", sent_at=1700000000 + mid)
    server = make_server(conn)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "context_message_id": 5, "context_size": 4, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    ids = [m["message_id"] for m in messages]
    # context_size=4 → two before, the anchor, and one after.
    assert ids == [3, 4, 5, 6]
    assert result["data"]["anchor_message_id"] == 5
    assert result["data"]["source"] == "sync_db"


@pytest.mark.asyncio
async def test_list_messages_context_window_near_start() -> None:
    """context_message_id with anchor near start returns fewer before-messages, no error."""
    DIALOG_ID = 7002

    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    for mid in range(1, 6):
        _insert_message(conn, DIALOG_ID, mid, text=f"msg {mid}", sent_at=1700000000 + mid)
    server = make_server(conn)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "context_message_id": 2, "context_size": 6, "message_state": "sent"}
    )

    assert result["ok"] is True, f"Unexpected error: {result}"
    messages = _response_messages(result)
    ids = [m["message_id"] for m in messages]
    # The requested six-message window is clipped at the beginning of the dialog.
    assert ids == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_list_messages_context_window_missing_archived_anchor() -> None:
    """A missing archived anchor is a local availability error, not a sync demand."""
    DIALOG_ID = 7003

    conn = _make_db()
    # Losing access preserves local history but cannot create a missing anchor.
    _insert_synced_dialog(conn, DIALOG_ID, status="access_lost")
    server = make_server(conn)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "context_message_id": 10, "context_size": 4, "message_state": "sent"}
    )

    assert result["ok"] is False
    assert result["error"] == "local_context_unavailable"
    assert result["context_availability"] == "anchor_missing"


@pytest.mark.asyncio
async def test_list_messages_context_window_reactions_injected() -> None:
    """context_message_id path injects reactions_display from message_reactions table."""
    DIALOG_ID = 7004

    conn = _make_db()
    _insert_synced_dialog(conn, DIALOG_ID, status="synced")
    for mid in [10, 20, 30]:
        _insert_message(conn, DIALOG_ID, mid, text=f"msg {mid}", sent_at=1700000000 + mid)
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (DIALOG_ID, 20, "👍", 3),
    )
    conn.commit()
    server = make_server(conn)

    result = await server._list_messages(
        {"dialog_id": DIALOG_ID, "context_message_id": 20, "context_size": 4, "message_state": "sent"}
    )

    assert result["ok"] is True
    by_id = {cast(int, m["message_id"]): m for m in _response_messages(result)}
    assert "👍" in cast(str, by_id[20]["reactions_display"])
    assert by_id[10]["reactions_display"] == ""
    assert by_id[30]["reactions_display"] == ""


# ---------------------------------------------------------------------------
# Phase 35-01: _msg_to_dict — edit_date from Telethon message
# ---------------------------------------------------------------------------


def test_msg_to_dict_edit_date() -> None:
    """_msg_to_dict includes edit_date as unix timestamp from msg.edit_date."""
    from datetime import datetime

    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 300
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "edited message"
    mock_msg.sender_id = 42
    mock_msg.sender = SimpleNamespace(first_name="Alice")
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reactions = None
    edit_dt = datetime(2023, 11, 14, 12, 0, 0, tzinfo=UTC)
    mock_msg.edit_date = edit_dt

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert "edit_date" in result, "edit_date key must be present in _msg_to_dict output"
    assert result["edit_date"] == int(edit_dt.timestamp())


def test_msg_to_dict_no_edit_date_is_none() -> None:
    """_msg_to_dict returns edit_date=None when msg.edit_date is None."""
    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 301
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "unedited"
    mock_msg.sender_id = None
    mock_msg.sender = None
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reactions = None
    mock_msg.edit_date = None

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert result.get("edit_date") is None


def test_msg_to_dict_uses_sender_title_when_first_name_missing() -> None:
    """_msg_to_dict prefers first_name, then title, then None for sender name."""
    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 302
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "channel message"
    mock_msg.sender_id = 99
    mock_msg.sender = SimpleNamespace(first_name=None, title="Channel title")
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reply_to_msg_id = None
    mock_msg.forum_topic_id = None
    mock_msg.reactions = None
    mock_msg.edit_date = None

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert result["sender_first_name"] == "Channel title"


def test_msg_to_dict_sender_without_name_attrs_returns_none() -> None:
    """_msg_to_dict tolerates sender objects missing first_name/title attributes."""
    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 303
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "no-name sender"
    mock_msg.sender_id = 100
    mock_msg.sender = SimpleNamespace()
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reply_to_msg_id = None
    mock_msg.forum_topic_id = None
    mock_msg.reactions = None
    mock_msg.edit_date = None

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert result["sender_first_name"] is None


# ---------------------------------------------------------------------------
# _decode_history_navigation error paths (M-12)
# ---------------------------------------------------------------------------


def test_decode_nav_returns_tuple_on_no_navigation() -> None:
    """No navigation → returns (None, direction) tuple."""
    result = DaemonAPIServer._decode_history_navigation(None, 123, "newest", "sent", None)
    assert result == (None, "newest")


def test_decode_nav_sentinel_newest() -> None:
    """navigation="newest" → returns (None, "newest")."""
    result = DaemonAPIServer._decode_history_navigation("newest", 123, "oldest", "sent", None)
    assert result == (None, "oldest")


def test_decode_nav_sentinel_oldest() -> None:
    """navigation="oldest" → overrides direction."""
    result = DaemonAPIServer._decode_history_navigation("oldest", 123, "newest", "sent", None)
    assert result == (None, "oldest")


def test_decode_nav_invalid_token_returns_error_dict() -> None:
    """Garbage navigation token → error dict."""
    result = DaemonAPIServer._decode_history_navigation("not-a-valid-token", 123, "newest", "sent", None)
    assert isinstance(result, dict)
    assert result["ok"] is False
    assert result["error"] == "invalid_navigation"


def test_decode_nav_wrong_dialog_returns_error_dict() -> None:
    """Navigation token for different dialog → error dict."""
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    token = encode_history_navigation(100, dialog_id=999, direction=HistoryDirection.NEWEST, message_state="sent")
    result = DaemonAPIServer._decode_history_navigation(token, 123, "newest", "sent", None)
    assert isinstance(result, dict)
    assert result["ok"] is False
    assert "999" in result["message"]


def test_decode_nav_valid_token_returns_anchor() -> None:
    """Valid history token → returns (anchor_msg_id, direction)."""
    from mcp_telegram.pagination import HistoryDirection, encode_history_navigation

    token = encode_history_navigation(42, dialog_id=123, direction=HistoryDirection.NEWEST, message_state="sent")
    result = DaemonAPIServer._decode_history_navigation(token, 123, "oldest", "sent", None)
    assert isinstance(result, tuple)
    anchor, direction = result
    assert anchor == 42
    assert direction == "newest"


def test_decode_nav_search_token_returns_error() -> None:
    """Search navigation token used in history context → error."""
    from mcp_telegram.pagination import encode_search_navigation

    token = encode_search_navigation(20, dialog_id=123, query="test", message_state="sent")
    result = DaemonAPIServer._decode_history_navigation(token, 123, "newest", "sent", None)
    assert isinstance(result, dict)
    assert result["error"] == "invalid_navigation"
    assert "search" in result["message"]


def test_decode_nav_rejects_wrong_message_state() -> None:
    """History navigation cannot cross lifecycle scopes."""
    from mcp_telegram.pagination import encode_history_navigation

    token = encode_history_navigation(42, dialog_id=123, message_state="scheduled")
    result = DaemonAPIServer._decode_history_navigation(token, 123, "newest", "all", None)
    assert isinstance(result, dict)
    assert result["error"] == "invalid_navigation"
    assert "message_state" in result["message"]


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# _compute_sync_coverage unit tests (Plan 36-02, Task 1)
# ---------------------------------------------------------------------------


def test_compute_sync_coverage_normal():
    assert _compute_sync_coverage(1000, 800) == 80


def test_compute_sync_coverage_complete():
    assert _compute_sync_coverage(1000, 1000) == 100


def test_compute_sync_coverage_returns_none_when_local_count_exceeds_total():
    assert _compute_sync_coverage(100, 150) is None


def test_compute_sync_coverage_null_total():
    assert _compute_sync_coverage(None, 500) is None


def test_compute_sync_coverage_zero_total():
    assert _compute_sync_coverage(0, 0) == 100


# ---------------------------------------------------------------------------
# get_sync_status enrichment tests (Plan 36-02, Task 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_sync_status_includes_coverage(tmp_path: Path):
    """get_sync_status returns sync_coverage_pct and access_lost_at."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, total_messages, history_depth_complete) VALUES (?, 'synced', 1000, 1)",
        (-100001,),
    )
    seed_full_history_enrollment(conn, -100001, enabled=True)
    for i in range(800):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 1000, 'msg', 0)",
            (-100001, i + 1),
        )
    conn.commit()
    server = make_server(conn)
    server._conn.commit()
    result = await server._get_sync_status({"dialog_id": -100001})
    assert result["ok"] is True
    assert result["data"]["sync_coverage_pct"] == 80
    assert result["data"]["history_scope"] == "full"
    assert result["data"]["history_depth_state"] == "complete"
    assert result["data"]["history_sync_state"] == "complete_as_of_last_sync"
    assert result["data"]["saved_message_count"] == 800
    assert result["data"]["coverage_state"] == "telegram_total_comparable"
    assert result["data"]["access_lost_at"] is None


@pytest.mark.asyncio
async def test_get_sync_status_keeps_synced_complete_when_total_is_suspect(tmp_path: Path):
    """A bad Telegram total estimate must not make a completed full sync look incomplete."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, total_messages, last_synced_at, last_event_at, history_depth_complete) "
        "VALUES (?, 'synced', 1, 1700000000, 1700001000, 1)",
        (7110815,),
    )
    seed_full_history_enrollment(conn, 7110815, enabled=True)
    for i in range(191):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 1000, 'msg', 0)",
            (7110815, 312233 + i),
        )
    conn.commit()

    server = make_server(conn)
    server._conn.commit()
    result = await server._get_sync_status({"dialog_id": 7110815})

    assert result["ok"] is True
    data = result["data"]
    assert data["sync_coverage_pct"] is None
    assert data["coverage_state"] == "telegram_total_not_comparable"
    assert data["history_scope"] == "full"
    assert data["history_depth_state"] == "complete"
    assert data["history_sync_state"] == "complete_as_of_last_sync"
    assert data["history_complete_at"] == 1700000000
    assert data["local_knowledge_at"] == 1700001000
    assert data["saved_message_count"] == 191


@pytest.mark.asyncio
async def test_get_sync_status_access_lost_with_coverage(tmp_path: Path):
    """access_lost dialog shows frozen coverage with access_lost_at."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, total_messages, access_lost_at) "
        "VALUES (?, 'access_lost', 500, 1700000000)",
        (-100002,),
    )
    seed_full_history_enrollment(conn, -100002, enabled=False)
    for i in range(400):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 1000, 'msg', 0)",
            (-100002, i + 1),
        )
    conn.commit()
    server = make_server(conn)
    server._conn.commit()
    result = await server._get_sync_status({"dialog_id": -100002})
    assert result["data"]["sync_coverage_pct"] == 80
    assert result["data"]["access_lost_at"] == 1700000000


@pytest.mark.asyncio
async def test_get_sync_status_access_lost_null_total_has_archived_count(tmp_path: Path):
    """access_lost + total_messages=NULL returns archived_message_count with local count."""
    conn = _make_db(db_path=tmp_path / "sync.db")
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, total_messages, access_lost_at) "
        "VALUES (?, 'access_lost', NULL, 1700000000)",
        (-100009,),
    )
    seed_full_history_enrollment(conn, -100009, enabled=False)
    for i in range(150):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 1000, 'msg', 0)",
            (-100009, i + 1),
        )
    conn.commit()
    server = make_server(conn)
    server._conn.commit()
    result = await server._get_sync_status({"dialog_id": -100009})
    assert result["data"]["sync_coverage_pct"] is None
    assert result["data"]["access_lost_at"] == 1700000000
    assert result["data"]["archived_message_count"] == 150


# ---------------------------------------------------------------------------
# list_dialogs enrichment tests (Plan 36-02, Task 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_read_model_fields_match_between_sync_status_and_dialog_catalog(tmp_path: Path) -> None:
    conn = _make_db_with_dialogs(db_path=tmp_path / "sync.db")
    dialog_id = 5000
    _seed_dialog_row(conn, dialog_id, name="Parity Dialog", type_="User")
    _insert_synced_dialog(
        conn,
        dialog_id,
        status="synced",
        enrollment_enabled=True,
        last_synced_at=90,
        last_event_at=95,
        total_messages=10,
    )
    conn.execute(
        "UPDATE synced_dialogs SET last_delta_checked_at = 80 WHERE dialog_id = ?",
        (dialog_id,),
    )
    conn.executemany(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 90, 'msg', 0)",
        [(dialog_id, message_id) for message_id in range(1, 6)],
    )
    conn.commit()
    server = make_server(conn)

    with (
        patch("mcp_telegram.daemon_api.time.time", return_value=100),
        patch("mcp_telegram.reading.service.time.time", return_value=100),
    ):
        sync_response = await server._get_sync_status({"dialog_id": dialog_id})
        dialogs_response = await server._list_dialogs({})

    sync_data = cast(dict[str, object], sync_response["data"])
    dialogs = cast(list[dict[str, object]], cast(dict[str, object], dialogs_response["data"])["dialogs"])
    dialog_data = next(dialog for dialog in dialogs if dialog["id"] == dialog_id)
    assert sync_data["history_sync_state"] == dialog_data["history_sync_state"]
    shared_fields = {
        "enrollment_enabled",
        "last_synced_at",
        "last_event_at",
        "last_delta_checked_at",
        "saved_message_count",
        "total_messages",
        "is_syncing",
        "realtime_history",
        "history_scope",
        "history_depth_state",
        "history_sync_state",
        "history_complete_at",
        "sync_coverage_pct",
        "coverage_state",
        "local_knowledge_at",
        "local_knowledge_age_seconds",
        "observed_at",
        "action",
    }
    sync_wire = {field: sync_data[field] for field in shared_fields}
    dialog_wire = {field: dialog_data[field] for field in shared_fields}
    assert sync_wire == dialog_wire


@pytest.mark.asyncio
async def test_list_dialogs_includes_coverage():
    """list_dialogs includes sync_coverage_pct and access_lost_at per dialog (SQL path)."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 5001, name="Test Dialog", type_="User")
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, total_messages, history_depth_complete) VALUES (?, 'synced', 100, 1)",
        (5001,),
    )
    seed_full_history_enrollment(conn, 5001, enabled=True)
    for i in range(50):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted) VALUES (?, ?, 1000, 'msg', 0)",
            (5001, i + 1),
        )
    conn.commit()

    mock_client = _TestClient()
    mock_client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))

    server = make_server(conn, mock_client)
    result = await server._list_dialogs({})
    assert result["ok"] is True
    dialogs = result["data"]["dialogs"]
    assert len(dialogs) == 1
    assert dialogs[0]["sync_coverage_pct"] == 50
    assert dialogs[0]["saved_message_count"] == 50
    assert dialogs[0]["history_scope"] == "full"
    assert dialogs[0]["history_depth_state"] == "complete"
    assert dialogs[0]["history_sync_state"] == "complete_as_of_last_sync"
    assert dialogs[0]["coverage_state"] == "telegram_total_comparable"
    assert dialogs[0]["access_lost_at"] is None
    assert dialogs[0]["type"] == "user"
    cast(MagicMock, mock_client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_classifies_forum() -> None:
    """list_dialogs returns the canonical forum type from the dialog identity bundle."""
    conn = _make_db_with_dialogs()
    # Forum type is stored directly in the dialogs.type column by the bootstrap sweep.
    _seed_dialog_row(conn, 6001, name="Forum Group", type_="Forum")

    mock_client = _TestClient()
    mock_client.iter_dialogs = MagicMock(side_effect=AssertionError("SQL path must not call iter_dialogs"))

    server = make_server(conn, mock_client)
    result = await server._list_dialogs({})
    assert result["ok"] is True
    dialogs = result["data"]["dialogs"]
    assert len(dialogs) == 1
    assert dialogs[0]["type"] == "forum"
    cast(MagicMock, mock_client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_list_dialogs_marks_only_canonical_self_id() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 6002, name="Self", type_="User")
    _seed_dialog_row(conn, 6003, name="Ordinary DM", type_="User")
    _seed_dialog_row(conn, 6004, name="Bot", type_="Bot")
    server = make_server(conn)
    server.self_id = 6002

    result = await server._list_dialogs({})
    rows = {row["id"]: row for row in result["data"]["dialogs"]}

    assert rows[6002]["is_self"] is True
    assert rows[6003]["is_self"] is False
    assert rows[6004]["is_self"] is False


@pytest.mark.asyncio
async def test_list_messages_empty_self_dialog_is_marked() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 777, name="Saved Messages", type_="User")
    server = make_server(conn)
    server.self_id = 777

    result = await server._list_messages({"dialog_id": 777, "limit": 10})

    assert result["ok"] is True
    assert result["data"]["messages"] == []
    assert result["data"]["is_self"] is True


# ---------------------------------------------------------------------------
# list_messages access_lost routing tests (Plan 36-02, Task 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_access_lost_returns_archived():
    """list_messages on access_lost dialog reads from sync.db with dialog_access=archived."""
    conn = _make_db()
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at, total_messages, "
        "last_synced_at, last_event_at) "
        "VALUES (?, 'access_lost', 1700000000, 500, 1699990000, 1699999000)",
        (6001,),
    )
    seed_full_history_enrollment(conn, 6001, enabled=False)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
        "sender_first_name, is_deleted) VALUES (?, 1, 1000, 'archived msg', 42, 'Alice', 0)",
        (6001,),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 6001, "limit": 10, "message_state": "sent"})
    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "archived"
    assert result["data"]["source"] == "sync_db"
    assert result["data"]["access_lost_at"] == 1700000000
    assert result["data"]["last_synced_at"] == 1699990000
    assert result["data"]["last_event_at"] == 1699999000
    assert len(_response_messages(result)) == 1


@pytest.mark.asyncio
async def test_list_messages_access_lost_null_total_has_archived_count():
    """access_lost + total_messages=NULL in list_messages returns archived_message_count."""
    conn = _make_db()
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at, total_messages) "
        "VALUES (?, 'access_lost', 1700000000, NULL)",
        (6010,),
    )
    seed_full_history_enrollment(conn, 6010, enabled=False)
    for i in range(75):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
            "sender_first_name, is_deleted) VALUES (?, ?, 1000, 'msg', 42, 'Alice', 0)",
            (6010, i + 1),
        )
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 6010, "limit": 10})
    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "archived"
    assert result["data"]["sync_coverage_pct"] is None
    assert result["data"]["archived_message_count"] == 75


@pytest.mark.asyncio
async def test_list_messages_access_lost_sync_coverage_pct() -> None:
    """access_lost dialog with known total_messages returns correct sync_coverage_pct."""
    conn = _make_db()
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at, total_messages, "
        "last_synced_at, last_event_at) VALUES (?, 'access_lost', 1700000000, 100, 1699990000, 1699999000)",
        (6020,),
    )
    seed_full_history_enrollment(conn, 6020, enabled=False)
    for i in range(25):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
            "sender_first_name, is_deleted) VALUES (?, ?, 1000, 'msg', 42, 'Alice', 0)",
            (6020, i + 1),
        )
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 6020, "limit": 10})

    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "archived"
    assert result["data"]["access_lost_at"] == 1700000000
    assert result["data"]["last_synced_at"] == 1699990000
    assert result["data"]["last_event_at"] == 1699999000
    assert result["data"]["sync_coverage_pct"] == 25  # 25/100


@pytest.mark.asyncio
async def test_list_messages_synced_does_not_claim_current_access():
    """Historical synchronization does not establish current Telegram access."""
    conn = _make_db()
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (6002,),
    )
    seed_full_history_enrollment(conn, 6002, enabled=True)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
        "sender_first_name, is_deleted) VALUES (?, 1, 1000, 'live msg', 42, 'Alice', 0)",
        (6002,),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 6002, "limit": 10})
    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "unknown"


# ---------------------------------------------------------------------------
# search_messages access metadata tests (Plan 36-02, Task 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_messages_access_lost_returns_full_metadata():
    """search_messages on access_lost dialog returns dialog_access=archived with full metadata."""
    conn = _make_db(with_fts=True)
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at, total_messages, "
        "last_synced_at, last_event_at) "
        "VALUES (?, 'access_lost', 1700000000, 500, 1699990000, 1699999000)",
        (-100003,),
    )
    seed_full_history_enrollment(conn, -100003, enabled=False)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
        "sender_first_name, is_deleted) VALUES (?, 1, 1000, 'test content', 42, 'Alice', 0)",
        (-100003,),
    )
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn.execute(INSERT_FTS_SQL, (-100003, 1, stem_text("test content")))
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"dialog_id": -100003, "query": "test"})
    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "archived"
    assert result["data"]["access_lost_at"] == 1700000000
    assert result["data"]["last_synced_at"] == 1699990000
    assert result["data"]["last_event_at"] == 1699999000
    assert result["data"]["sync_coverage_pct"] is not None


@pytest.mark.asyncio
async def test_search_messages_access_lost_null_total_has_archived_count():
    """search_messages on access_lost + total_messages=NULL returns archived_message_count."""
    conn = _make_db(with_fts=True)
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, access_lost_at, total_messages) "
        "VALUES (?, 'access_lost', 1700000000, NULL)",
        (-100011,),
    )
    seed_full_history_enrollment(conn, -100011, enabled=False)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
        "sender_first_name, is_deleted) VALUES (?, 1, 1000, 'test content', 42, 'Alice', 0)",
        (-100011,),
    )
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn.execute(INSERT_FTS_SQL, (-100011, 1, stem_text("test content")))
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"dialog_id": -100011, "query": "test"})
    assert result["ok"] is True
    assert result["data"]["dialog_access"] == "archived"
    assert result["data"]["sync_coverage_pct"] is None
    assert result["data"]["archived_message_count"] == 1


@pytest.mark.asyncio
async def test_search_messages_global_omits_dialog_access():
    """Global search omits dialog_access since results span multiple dialogs."""
    conn = _make_db(with_fts=True, with_entities=True)
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (-100004,),
    )
    seed_full_history_enrollment(conn, -100004, enabled=True)
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, sender_id, "
        "sender_first_name, is_deleted) VALUES (?, 1, 1000, 'global test', 42, 'Alice', 0)",
        (-100004,),
    )
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn.execute(INSERT_FTS_SQL, (-100004, 1, stem_text("global test")))
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"query": "global"})
    assert result["ok"] is True
    assert "dialog_access" not in result["data"]


# ---------------------------------------------------------------------------
# _fetch_reaction_counts tests (Plan 37-02, Task 3)
# ---------------------------------------------------------------------------


def test_fetch_reaction_counts_empty_list() -> None:
    """_fetch_reaction_counts returns {} for empty message_ids without hitting DB."""
    conn = _make_db()
    result = fetch_reaction_counts(conn, dialog_id=1, message_ids=[])
    assert result == {}


def test_fetch_reaction_counts_returns_grouped_by_message() -> None:
    """_fetch_reaction_counts groups reactions by message_id in DESC count order."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 10)
    _insert_message(conn, 1, 20)
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 10, "👍", 3),
    )
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 10, "❤️", 1),
    )
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 20, "👍", 1),
    )
    conn.commit()

    result = fetch_reaction_counts(conn, dialog_id=1, message_ids=[10, 20])

    assert 10 in result
    assert 20 in result
    # msg 10: thumbsup(3) before heart(1) by count DESC
    assert result[10][0] == ("👍", 3)
    assert result[10][1] == ("❤️", 1)
    assert result[20] == [("👍", 1)]


def test_fetch_reaction_counts_missing_messages_omitted() -> None:
    """_fetch_reaction_counts omits message_ids that have no reactions."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 10)
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 10, "👍", 2),
    )
    conn.commit()

    result = fetch_reaction_counts(conn, dialog_id=1, message_ids=[10, 99])

    assert 10 in result
    assert 99 not in result


# ---------------------------------------------------------------------------
# list_messages reactions injection tests (Plan 37-02, Task 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_from_db_includes_reactions_display() -> None:
    """list_messages injects reactions_display from message_reactions table."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 100, text="Hello")
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 100, "👍", 3),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 1, "limit": 10})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 1
    msg = messages[0]
    assert "reactions_display" in msg
    assert "reactions" not in msg  # bare reactions key must not exist
    reactions_display = cast(str, msg["reactions_display"])
    assert "👍" in reactions_display
    assert "\u00d7" in reactions_display  # × (U+00D7)


@pytest.mark.asyncio
async def test_list_messages_from_db_no_reactions_empty_display() -> None:
    """list_messages sets reactions_display='' for messages with no reactions."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 101, text="No reactions")
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 1, "limit": 10})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert messages[0]["reactions_display"] == ""


# ---------------------------------------------------------------------------
# search_messages reactions injection tests (Plan 37-02, Task 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scoped_search_includes_reactions_display() -> None:
    """Scoped search injects reactions_display from message_reactions."""
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn = _make_db(with_fts=True)
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 200, text="fire message")
    conn.execute(INSERT_FTS_SQL, (1, 200, stem_text("fire message")))
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 200, "🔥", 5),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._search_messages({"query": "fire", "dialog_id": 1})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 1
    assert "reactions_display" in messages[0]
    assert "🔥" in cast(str, messages[0]["reactions_display"])


@pytest.mark.asyncio
async def test_global_search_includes_reactions_display_and_unavailable_facts() -> None:
    """Global search projects aggregate reactions and preserves unavailable facts."""
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn = _make_db(with_fts=True, with_entities=True)
    _insert_synced_dialog(conn, 5)
    _insert_message(conn, 5, 300, text="global search test")
    conn.execute(INSERT_FTS_SQL, (5, 300, stem_text("global search test")))
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (5, 300, "❤️", 2),
    )
    conn.commit()

    server = make_server(conn)
    # No dialog_id => global mode
    result = await server._search_messages({"query": "global"})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 1
    # Cached aggregate reactions are safe to project even across dialogs.
    assert "reactions_display" in messages[0]
    assert messages[0]["reactions_display"] == "[❤️×2]"
    # Legacy/test databases without v28 fact tables remain a successful read.
    assert messages[0]["reaction_events"] == ()
    assert messages[0]["reaction_events_status"] == "unavailable"
    assert messages[0]["read_at"] is None


@pytest.mark.asyncio
async def test_global_search_projects_cached_reaction_events_and_read_at() -> None:
    """Global search includes daemon-owned event and read-date facts."""
    from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

    conn = _make_db(with_fts=True, with_entities=True)
    _insert_synced_dialog(conn, 5)
    _insert_message(conn, 5, 301, text="global cached facts")
    conn.execute(INSERT_FTS_SQL, (5, 301, stem_text("global cached facts")))
    conn.executescript(
        """
        CREATE TABLE message_reaction_aggregate_state (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            can_see_list INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        );
        CREATE TABLE message_reaction_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            reactor_id INTEGER,
            emoji TEXT NOT NULL,
            reacted_at INTEGER,
            fetched_at INTEGER NOT NULL,
            detail_generation INTEGER NOT NULL DEFAULT 1,
            page_ordinal INTEGER NOT NULL DEFAULT 0,
            display_generation INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE message_reaction_event_status (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            checked_at INTEGER NOT NULL,
            status TEXT NOT NULL,
            returned_count INTEGER NOT NULL DEFAULT 0,
            aggregate_generation INTEGER NOT NULL DEFAULT 1,
            detail_generation INTEGER NOT NULL DEFAULT 1,
            display_generation INTEGER NOT NULL DEFAULT 1,
            published_generation INTEGER NOT NULL DEFAULT 1,
            staged_count INTEGER NOT NULL DEFAULT 0,
            next_offset TEXT,
            next_attempt_at INTEGER,
            failure_kind TEXT,
            PRIMARY KEY (dialog_id, message_id)
        );
        CREATE TABLE IF NOT EXISTS message_read_facts (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            read_at INTEGER,
            checked_at INTEGER NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL CHECK (reason IN (
                'resolved', 'date_omitted', 'message_not_read_yet', 'flood_wait',
                'transient', 'message_too_old', 'privacy_restricted',
                'not_mutual_contact', 'invalid_target', 'access_lost'
            )),
            next_attempt_at INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        );
        INSERT INTO message_reaction_events
            (dialog_id, message_id, reactor_id, emoji, reacted_at, fetched_at)
        VALUES (5, 301, 42, '🔥', 1700000100, 1700000200);
        INSERT INTO message_reaction_event_status
            (dialog_id, message_id, checked_at, status, returned_count)
        VALUES (5, 301, 1700000200, 'complete', 1);
        INSERT INTO message_read_facts
            (dialog_id, message_id, read_at, checked_at, status, reason, next_attempt_at)
        VALUES (5, 301, 1700000300, 1700000400, 'complete', 'resolved', NULL);
        """
    )
    conn.commit()

    result = await make_server(conn)._search_messages({"query": "cached"})

    assert result["ok"] is True
    messages = _response_messages(result)
    assert len(messages) == 1
    assert messages[0]["read_at"] == 1700000300
    assert messages[0]["reaction_events"] == ({"reactor_id": 42, "emoji": "🔥", "reacted_at": 1700000100},)
    assert messages[0]["reaction_events_status"] == "complete"


# ---------------------------------------------------------------------------
# _msg_to_dict reactions_display tests (Plan 37-02, Task 3)
# ---------------------------------------------------------------------------


def test_msg_to_dict_formats_reactions_display() -> None:
    """_msg_to_dict extracts reactions from Telethon message and formats display string."""
    mock_reaction = MagicMock()
    mock_reaction.emoticon = "👍"
    mock_rc = MagicMock()
    mock_rc.reaction = mock_reaction
    mock_rc.count = 3

    mock_reactions_obj = MagicMock()
    mock_reactions_obj.results = [mock_rc]

    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 999
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "hello"
    mock_msg.sender_id = 42
    mock_msg.sender = None
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reply_to_msg_id = None
    mock_msg.forum_topic_id = None
    mock_msg.reactions = mock_reactions_obj
    mock_msg.edit_date = None

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert "reactions_display" in result
    assert "reactions" not in result  # bare 'reactions' key must not exist
    reactions_display = cast(str, result["reactions_display"])
    assert "👍" in reactions_display
    assert "\u00d7" in reactions_display  # × U+00D7


def test_msg_to_dict_no_reactions_returns_empty_display() -> None:
    """_msg_to_dict returns reactions_display='' when msg.reactions is None."""
    mock_msg = MagicMock(rich_message=None)
    mock_msg.id = 1
    mock_msg.date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg.message = "no reactions"
    mock_msg.sender_id = None
    mock_msg.sender = None
    mock_msg.media = None
    mock_msg.reply_to = None
    mock_msg.reply_to_msg_id = None
    mock_msg.forum_topic_id = None
    mock_msg.reactions = None
    mock_msg.edit_date = None

    result = message_to_dict(cast(_MessageLike, mock_msg))

    assert result["reactions_display"] == ""
    assert "reactions" not in result


@pytest.mark.asyncio
async def test_no_remaining_reactions_key_in_responses() -> None:
    """Integration: list_messages response dict has only reactions_display, no bare 'reactions'."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 50, text="clean response test")
    conn.commit()

    server = make_server(conn)
    result = await server._list_messages({"dialog_id": 1, "limit": 10})

    assert result["ok"] is True
    for msg in _response_messages(result):
        assert "reactions" not in msg, f"bare 'reactions' key found: {msg}"
        assert "reactions_display" in msg


# ---------------------------------------------------------------------------
# format_reaction_counts and _format_reactions tests (Plan 37-02, Task 3)
# ---------------------------------------------------------------------------


def test_format_reactions_with_preformatted_display() -> None:
    """_format_reactions returns reactions_display from ReadMessage unchanged."""
    from mcp_telegram.formatter import _format_reactions
    from mcp_telegram.models import ReadMessage

    msg = ReadMessage(message_id=1, sent_at=0, dialog_id=0, reactions_display="[👍×3 ❤️×1]")
    assert _format_reactions(msg) == "[👍×3 ❤️×1]"


def test_format_reactions_with_preformatted_empty_string() -> None:
    """_format_reactions returns '' when reactions_display is empty."""
    from mcp_telegram.formatter import _format_reactions
    from mcp_telegram.models import ReadMessage

    msg = ReadMessage(message_id=1, sent_at=0, dialog_id=0, reactions_display="")
    assert _format_reactions(msg) == ""


def test_format_reactions_with_none_reactions() -> None:
    """_format_reactions returns '' when reactions_display is empty (default)."""
    from mcp_telegram.formatter import _format_reactions
    from mcp_telegram.models import ReadMessage

    msg = ReadMessage(message_id=1, sent_at=0, dialog_id=0)
    assert _format_reactions(msg) == ""


def test_format_reaction_counts_emoji_glyphs_with_multiplication_sign() -> None:
    """format_reaction_counts uses actual emoji glyphs with × (U+00D7), shows ×1 for count=1."""
    from mcp_telegram.formatter import format_reaction_counts

    result = format_reaction_counts([("👍", 3), ("❤️", 1)])

    # Must start/end with brackets
    assert result.startswith("[")
    assert result.endswith("]")
    # Must contain × (U+00D7), NOT lowercase x
    assert "\u00d7" in result
    assert "👍\u00d73" in result
    # count=1 must be shown (×1 not omitted)
    assert "❤️\u00d71" in result


def test_format_reaction_counts_single_reaction_shows_count() -> None:
    """format_reaction_counts shows ×1 for count=1, never omits it."""
    from mcp_telegram.formatter import format_reaction_counts

    result = format_reaction_counts([("❤️", 1)])

    assert result == "[❤️\u00d71]"


def test_format_reaction_counts_empty_returns_empty() -> None:
    """format_reaction_counts returns '' for empty input."""
    from mcp_telegram.formatter import format_reaction_counts

    assert format_reaction_counts([]) == ""


def test_format_reaction_counts_sort_order_with_tied_counts() -> None:
    """Tied counts are broken by emoji Unicode code point (Priority Action #5)."""
    from mcp_telegram.formatter import format_reaction_counts

    # fire (🔥 U+1F525) and thumbsup (👍 U+1F44D): both count=3
    # heart (❤️ U+2764): count=1
    # Unicode order: 👍 (U+1F44D) < 🔥 (U+1F525), so 👍 comes first in tie
    result = format_reaction_counts([("❤️", 1), ("👍", 3), ("🔥", 3)])

    inner = result[1:-1]  # strip brackets
    parts = inner.split(" ")
    assert len(parts) == 3
    # count=3 entries come first
    assert "\u00d73" in parts[0]
    assert "\u00d73" in parts[1]
    # count=1 entry is last
    assert "\u00d71" in parts[2]
    # Within count=3 tie: 👍 (lower code point) before 🔥
    assert "👍" in parts[0]
    assert "🔥" in parts[1]


# ---------------------------------------------------------------------------
# Analytics query tests: SCHEMA-02 (entities), SCHEMA-03 (forwards)
# (Plan 37-02, Task 3 -- proving Priority Action #1 read paths work)
# ---------------------------------------------------------------------------


def _make_db_with_normalized_tables() -> sqlite3.Connection:
    """Return in-memory DB with messages + message_entities + message_forwards."""
    conn = _make_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_entities (
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            offset      INTEGER NOT NULL,
            length      INTEGER NOT NULL,
            type        TEXT NOT NULL,
            value       TEXT,
            PRIMARY KEY (dialog_id, message_id, offset, length, type)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_forwards (
            dialog_id           INTEGER NOT NULL,
            message_id          INTEGER NOT NULL,
            fwd_from_peer_id    INTEGER,
            fwd_from_name       TEXT,
            fwd_date            INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.commit()
    return conn


def test_entity_read_path_mention_query() -> None:
    """Analytics: entity mention/hashtag query returns populated value column (Priority Action #1)."""
    conn = _make_db_with_normalized_tables()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 1)
    _insert_message(conn, 1, 2)
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 1, 0, 6, "mention", "@alice"),
    )
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 2, 0, 7, "hashtag", "#python"),
    )
    conn.commit()

    rows = cast(
        list[tuple[object, ...]],
        conn.execute(
            "SELECT type, value, COUNT(*) as cnt FROM message_entities "
            "WHERE dialog_id = ? GROUP BY type, value ORDER BY cnt DESC",
            (1,),
        ).fetchall(),
    )

    assert len(rows) == 2
    values = {cast(str, row[1]) for row in rows}
    assert "@alice" in values
    assert "#python" in values
    # All values populated (not NULL) -- proves Priority Action #1
    for row in rows:
        assert row[1] is not None


def test_entity_read_path_hashtag_frequency() -> None:
    """Analytics: hashtag frequency query works with populated value column (Priority Action #1)."""
    conn = _make_db_with_normalized_tables()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 1)
    _insert_message(conn, 1, 2)
    _insert_message(conn, 1, 3)
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 1, 0, 7, "hashtag", "#python"),
    )
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 2, 0, 5, "hashtag", "#rust"),
    )
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 3, 0, 7, "hashtag", "#python"),
    )
    conn.commit()

    rows = conn.execute(
        "SELECT me.value, COUNT(*) as cnt FROM message_entities me "
        "WHERE me.dialog_id = ? AND me.type = 'hashtag' "
        "GROUP BY me.value ORDER BY cnt DESC",
        (1,),
    ).fetchall()

    assert rows[0] == ("#python", 2)
    assert rows[1] == ("#rust", 1)


def test_forward_read_path_source_ranking() -> None:
    """Analytics: forward source ranking query works (SCHEMA-03 read path)."""
    conn = _make_db_with_normalized_tables()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 1)
    _insert_message(conn, 1, 2)
    _insert_message(conn, 1, 3)
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 1, 100, "Channel A"),
    )
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 2, 100, "Channel A"),
    )
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 3, 200, "Channel B"),
    )
    conn.commit()

    rows = conn.execute(
        "SELECT fwd_from_peer_id, fwd_from_name, COUNT(*) as cnt "
        "FROM message_forwards WHERE dialog_id = ? AND fwd_from_peer_id IS NOT NULL "
        "GROUP BY fwd_from_peer_id ORDER BY cnt DESC",
        (1,),
    ).fetchall()

    assert rows[0][0] == 100
    assert rows[0][1] == "Channel A"
    assert rows[0][2] == 2
    assert rows[1][0] == 200


def test_forward_read_path_includes_private_forwards() -> None:
    """Analytics: forwards with NULL peer_id return fwd_from_name (private/hidden sender)."""
    conn = _make_db_with_normalized_tables()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 1)
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 1, None, "Hidden User"),
    )
    conn.commit()

    rows = conn.execute(
        "SELECT fwd_from_peer_id, fwd_from_name FROM message_forwards WHERE dialog_id = ?",
        (1,),
    ).fetchall()

    assert len(rows) == 1
    assert rows[0][0] is None  # peer_id is NULL
    assert rows[0][1] == "Hidden User"  # display name is populated


def test_reaction_analytics_most_reacted_messages() -> None:
    """Analytics: SUM-based reaction ranking works without Python-level JSON parsing (phase goal)."""
    conn = _make_db()
    _insert_synced_dialog(conn, 1)
    _insert_message(conn, 1, 1)
    _insert_message(conn, 1, 2)
    _insert_message(conn, 1, 3)
    # msg 1: 3 thumbsup + 2 heart = 5 total
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 1, "👍", 3),
    )
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 1, "❤️", 2),
    )
    # msg 2: 1 heart = 1 total
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 2, "❤️", 1),
    )
    conn.commit()

    rows = conn.execute(
        "SELECT message_id, SUM(count) as total_reactions "
        "FROM message_reactions WHERE dialog_id = ? "
        "GROUP BY message_id ORDER BY total_reactions DESC LIMIT 5",
        (1,),
    ).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == 1  # msg 1 has highest reactions
    assert rows[0][1] == 5
    assert rows[1][0] == 2
    assert rows[1][1] == 1


# Deferred cleanup items from Phase 37 (concrete removal criteria):
# - Remove _PreformattedReactions shim in _adapters.py
#   Criterion: when reaction_names_map is removed from MessageLike protocol in models.py
# - Remove reaction_names_map infrastructure in models.py/formatter.py
#   Criterion: when on-demand Telethon path is fully migrated to daemon-only reads


# ---------------------------------------------------------------------------
# _get_dialog_stats (260416-frw)
# ---------------------------------------------------------------------------


def _make_db_for_dialog_stats() -> sqlite3.Connection:
    """Return in-memory DB with all tables needed by _get_dialog_stats."""
    return _make_db_with_normalized_tables()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 5])
@pytest.mark.parametrize(
    ("status", "coverage", "horizon"),
    [
        (None, "unknown", None),
        ("not_synced", "unknown", None),
        ("own_only", "partial", None),
        ("pending", "partial", None),
        ("failed", "partial", None),
        ("syncing", "partial", None),
        ("synced", "complete_as_of", 1),
        ("access_lost", "partial", None),
    ],
)
async def test_get_dialog_stats_retained_aggregates_ignore_enrollment(
    status: str | None, coverage: str, horizon: int | None, limit: int
) -> None:
    """The same retained facts survive every sync state and an old observation horizon."""
    conn = _make_db_for_dialog_stats()
    if status is not None:
        _insert_synced_dialog(conn, 1, status=status, last_synced_at=1)
    _insert_message(conn, 1, 1)
    _insert_message(conn, 1, 2)
    _insert_message(conn, 1, 3)

    # Reactions: thumbsup appears on msg1 (3) and msg2 (1) = total 4; heart on msg1 = 2
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 1, "👍", 3),
    )
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 2, "👍", 1),
    )
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 1, "❤️", 2),
    )

    # Mentions: @alice once
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 1, 0, 6, "mention", "@alice"),
    )

    # Hashtags: #python twice, #rust once
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 1, 10, 7, "hashtag", "#python"),
    )
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 2, 0, 7, "hashtag", "#python"),
    )
    conn.execute(
        "INSERT INTO message_entities (dialog_id, message_id, offset, length, type, value) VALUES (?, ?, ?, ?, ?, ?)",
        (1, 3, 0, 5, "hashtag", "#rust"),
    )

    # Forwards: Channel A twice, Channel B once
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 1, 100, "Channel A"),
    )
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 2, 100, "Channel A"),
    )
    conn.execute(
        "INSERT INTO message_forwards (dialog_id, message_id, fwd_from_peer_id, fwd_from_name) VALUES (?, ?, ?, ?)",
        (1, 3, 200, "Channel B"),
    )
    conn.commit()

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("stats must stay local"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("stats must stay local"))
    server = make_server(conn, client)
    conn.execute("PRAGMA query_only=ON")
    result = await server._get_dialog_stats({"dialog_id": 1, "limit": limit})

    assert result["ok"] is True, f"Expected ok=True, got {result}"
    data = result["data"]
    assert data["dialog_id"] == 1

    assert data["top_reactions"] == [{"emoji": "👍", "count": 4}, {"emoji": "❤️", "count": 2}][:limit]
    assert data["top_mentions"] == [{"value": "@alice", "count": 1}]
    assert data["top_hashtags"] == [{"value": "#python", "count": 2}, {"value": "#rust", "count": 1}][:limit]
    assert (
        data["top_forwards"]
        == [
            {"peer_id": 100, "name": "Channel A", "count": 2},
            {"peer_id": 200, "name": "Channel B", "count": 1},
        ][:limit]
    )
    assert data["history_sync_state"] == history_sync_state(status)
    assert data["coverage"] == coverage
    assert data["observation_horizon_at"] == horizon
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()
    client.assert_not_called()


@pytest.mark.asyncio
async def test_get_dialog_stats_unknown_exact_id_returns_empty_unknown() -> None:
    """A valid exact id needs neither a local directory entry nor sync enrollment."""
    conn = _make_db_for_dialog_stats()
    server = make_server(conn)
    conn.execute("PRAGMA query_only=ON")
    result = await server._get_dialog_stats({"dialog_id": 999})

    assert result == {
        "ok": True,
        "data": {
            "dialog_id": 999,
            "history_sync_state": "not_synced",
            "coverage": "unknown",
            "observation_horizon_at": None,
            "directory_coverage": read_dialog_directory_coverage(conn).to_wire(),
            "top_reactions": [],
            "top_mentions": [],
            "top_hashtags": [],
            "top_forwards": [],
        },
    }


@pytest.mark.asyncio
async def test_get_dialog_stats_empty_synced() -> None:
    """_get_dialog_stats with synced but empty dialog returns ok=True with all lists empty."""
    conn = _make_db_for_dialog_stats()
    _insert_synced_dialog(conn, 1, status="synced")
    server = make_server(conn)

    result = await server._get_dialog_stats({"dialog_id": 1})

    assert result["ok"] is True
    data = result["data"]
    assert data["top_reactions"] == []
    assert data["top_mentions"] == []
    assert data["top_hashtags"] == []
    assert data["top_forwards"] == []
    assert data["coverage"] == "partial"
    assert data["observation_horizon_at"] is None


@pytest.mark.asyncio
async def test_get_dialog_stats_access_lost_allowed() -> None:
    """_get_dialog_stats allows access_lost status — archived analytics remain useful."""
    conn = _make_db_for_dialog_stats()
    _insert_synced_dialog(conn, 1, status="access_lost")
    _insert_message(conn, 1, 1)
    conn.execute(
        "INSERT INTO message_reactions (dialog_id, message_id, emoji, count) VALUES (?, ?, ?, ?)",
        (1, 1, "👍", 5),
    )
    conn.commit()

    server = make_server(conn)
    result = await server._get_dialog_stats({"dialog_id": 1})

    assert result["ok"] is True
    assert result["data"]["top_reactions"][0]["emoji"] == "👍"


@pytest.mark.asyncio
async def test_get_dialog_stats_resolves_fuzzy_dialog_name() -> None:
    """_get_dialog_stats resolves a natural name from canonical local rows."""
    conn = _make_db_for_dialog_stats()
    _insert_synced_dialog(conn, 1, status="synced")
    conn.execute("INSERT INTO dialogs (dialog_id, name, type) VALUES (1, 'Chat Foo', 'user')")
    conn.execute("INSERT INTO dialogs (dialog_id, name, type) VALUES (2, 'Other', 'user')")
    _publish_test_dialog_directory(conn)
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("natural names must not use exact get_entity"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("natural names must stay local"))
    server = make_server(conn, client)
    result = await server._get_dialog_stats({"dialog": "Chat Foo"})

    assert result["ok"] is True
    assert result["data"]["dialog_id"] == 1
    assert result["data"]["directory_coverage"] == read_dialog_directory_coverage(conn).to_wire()
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


# - Simplify _format_reactions to only handle count-only display path
#   Criterion: same as above


# ---------------------------------------------------------------------------
# Phase 39-01: entity-as-SoT for sender rendering
# Tests for LEFT JOIN entities + COALESCE in all five SELECT constants,
# structured log counter, and related invariants.
# ---------------------------------------------------------------------------


def _seed_entity_p39(conn: sqlite3.Connection, entity_id: int, name: str, entity_type: str = "User") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO entities "
        "(id, type, name, username, name_normalized, updated_at) "
        "VALUES (?, ?, ?, NULL, ?, ?)",
        (entity_id, entity_type, name, name.lower(), 0),
    )


def _seed_message_p39(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    sender_id: int | None,
    sender_first_name: str | None,
    **kwargs: Unpack[_SeedMessageP39Kwargs],
) -> None:
    text = kwargs.get("text", "hi")
    out = kwargs.get("out", 0)
    is_service = kwargs.get("is_service", 0)
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, is_deleted, out, is_service) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (dialog_id, message_id, 1_700_000_000 + message_id, text, sender_id, sender_first_name, out, is_service),
    )


def _seed_synced_dialog_p39(conn: sqlite3.Connection, dialog_id: int, read_inbox_max_id: int | None = None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO synced_dialogs (dialog_id, status, read_inbox_max_id) VALUES (?, 'synced', ?)",
        (dialog_id, read_inbox_max_id),
    )


# --- Task 1: JOIN + COALESCE behavioral tests ---


@pytest.mark.asyncio
async def test_list_messages_uses_entity_name_when_sender_first_name_is_null() -> None:
    """DM row with sender_first_name=NULL but entities row yields entities.name."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555)
    _seed_entity_p39(conn, entity_id=123, name="Konstantin")
    _seed_message_p39(conn, dialog_id=555, message_id=1, sender_id=123, sender_first_name=None)
    conn.commit()
    server = make_server(conn)
    resp = await server._list_messages({"dialog_id": 555, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["sender_first_name"] == "Konstantin"


@pytest.mark.asyncio
async def test_list_messages_falls_back_to_denormalized_column_when_no_entity() -> None:
    """No entities row → COALESCE falls back to messages.sender_first_name."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555)
    _seed_message_p39(conn, dialog_id=555, message_id=1, sender_id=124, sender_first_name="Old Name")
    conn.commit()
    server = make_server(conn)
    resp = await server._list_messages({"dialog_id": 555, "limit": 10})
    assert _response_messages(resp)[0]["sender_first_name"] == "Old Name"


@pytest.mark.asyncio
async def test_list_messages_returns_none_when_both_sources_missing() -> None:
    """Both entities and sender_first_name NULL → result is None (no crash)."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555)
    _seed_message_p39(conn, dialog_id=555, message_id=1, sender_id=125, sender_first_name=None)
    conn.commit()
    server = make_server(conn)
    resp = await server._list_messages({"dialog_id": 555, "limit": 10})
    assert _response_messages(resp)[0]["sender_first_name"] is None


@pytest.mark.asyncio
async def test_list_messages_entity_name_wins_over_stale_column() -> None:
    """entities.name wins over non-NULL but stale sender_first_name."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555)
    _seed_entity_p39(conn, entity_id=126, name="New")
    _seed_message_p39(conn, dialog_id=555, message_id=1, sender_id=126, sender_first_name="Old")
    conn.commit()
    server = make_server(conn)
    resp = await server._list_messages({"dialog_id": 555, "limit": 10})
    assert _response_messages(resp)[0]["sender_first_name"] == "New"


@pytest.mark.asyncio
async def test_list_unread_messages_uses_entity_name() -> None:
    """_FETCH_UNREAD_MESSAGES_SQL: NULL sender_first_name resolved via entities JOIN."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555, read_inbox_max_id=0)
    # dialog entity (needed by _COLLECT_UNREAD_DIALOGS_WITH_COUNTS_SQL)
    _seed_entity_p39(conn, entity_id=555, name="Test Dialog")
    # sender entity (resolved via _FETCH_UNREAD_MESSAGES_SQL JOIN)
    _seed_entity_p39(conn, entity_id=123, name="Konstantin")
    _seed_message_p39(conn, dialog_id=555, message_id=10, sender_id=123, sender_first_name=None)
    conn.commit()
    server = make_server(conn)
    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )
    assert result["ok"] is True
    groups = _response_groups(result)
    dialog_group = next((g for g in groups if g["dialog_id"] == 555), None)
    assert dialog_group is not None
    messages = cast(list[dict[str, object]], dialog_group["messages"])
    assert len(messages) == 1
    assert messages[0]["sender_first_name"] == "Konstantin"


@pytest.mark.asyncio
async def test_list_unread_messages_preserves_media_only_content_and_filters_service() -> None:
    """Unread rows retain media-only content while service rows stay excluded."""
    conn = _make_db()
    _seed_unread_state(conn, dialog_id=556, read_inbox_max_id=0, entity_type="User", entity_name="Media sender")
    conn.executemany(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, sender_first_name, media_kind, media_payload, out, is_service) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (556, 10, 1_700_000_010, None, 123, "Media sender", "photo", "{}", 0, 0),
            (556, 11, 1_700_000_011, None, 123, "Media sender", "photo", "{}", 0, 1),
        ],
    )
    conn.commit()

    server = make_server(conn)
    result = await server._dispatch(
        {
            "method": "get_inbox",
            "limit": 100,
            "group_size_threshold": 100,
        }
    )

    assert result["ok"] is True
    groups = _response_groups(result)
    assert len(groups) == 1
    messages = _group_messages(groups[0])
    assert [message["message_id"] for message in messages] == [10]
    assert messages[0]["text"] is None
    assert messages[0]["media_description"] == "[фото]"
    assert messages[0]["content_kind"] == "media_description"


# --- Task 1: SQL invariant tests (MANDATORY, no skip) ---


def test_fts_sql_invariants_mandatory() -> None:
    """MANDATORY — no skip clause. Locks FTS SQL-string contract (Phase 39.1-02 aliases)."""
    from mcp_telegram.reading import sqlite_projection as d

    # _SELECT_FTS_SQL: dual sender entity JOINs (e_raw + e_eff) for effective_sender_id lookup
    assert "LEFT JOIN entities e_raw ON e_raw.id = m.sender_id" in d._SELECT_FTS_SQL, (
        "_SELECT_FTS_SQL missing LEFT JOIN entities e_raw"
    )
    assert "LEFT JOIN entities e_eff" in d._SELECT_FTS_SQL, "_SELECT_FTS_SQL missing LEFT JOIN entities e_eff"
    assert "COALESCE(e_raw.name, e_eff.name, m.sender_first_name)" in d._SELECT_FTS_SQL, (
        "_SELECT_FTS_SQL missing triple COALESCE(e_raw.name, e_eff.name, m.sender_first_name)"
    )
    # _SELECT_FTS_ALL_SQL: sender entities only; dialog identity comes from its owner bundle.
    assert "LEFT JOIN entities e_raw ON e_raw.id = m.sender_id" in d._SELECT_FTS_ALL_SQL, (
        "_SELECT_FTS_ALL_SQL missing LEFT JOIN entities e_raw"
    )
    assert "entities de" not in d._SELECT_FTS_ALL_SQL, (
        "_SELECT_FTS_ALL_SQL must not source dialog identity from entities"
    )
    assert "COALESCE(e_raw.name, e_eff.name, m.sender_first_name)" in d._SELECT_FTS_ALL_SQL, (
        "_SELECT_FTS_ALL_SQL must use triple COALESCE(e_raw.name, e_eff.name, m.sender_first_name)"
    )


def test_all_sql_constants_contain_entity_join_and_coalesce() -> None:
    from mcp_telegram.reading import sqlite_projection as d

    for name in (
        "_SELECT_MESSAGES_SQL",
        "_SELECT_FTS_SQL",
        "_SELECT_FTS_ALL_SQL",
        "_FETCH_UNREAD_MESSAGES_SQL",
        "_LIST_MESSAGES_BASE_SQL",
    ):
        sql = cast(str, getattr(d, name))
        assert "LEFT JOIN entities" in sql, f"{name} missing LEFT JOIN entities"
        assert "COALESCE(" in sql, f"{name} missing COALESCE"
        # Phase 39.1-02: every read-path SELECT projects effective_sender_id
        assert "effective_sender_id" in sql, f"{name} missing effective_sender_id projection"
        assert ":self_id" in sql, f"{name} missing :self_id parameter binding"


# --- Task 2: structured log counter tests ---


@pytest.mark.asyncio
async def test_list_messages_emits_structured_log_on_sync_db_success(caplog: pytest.LogCaptureFixture) -> None:
    """sync.db success path emits exactly one list_messages rendered log with correct counters."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=555)
    _seed_entity_p39(conn, entity_id=100, name="Resolved")
    # Row 1: sender resolved via entity (sender_id=100, entity exists)
    _seed_message_p39(conn, 555, 1, sender_id=100, sender_first_name="Resolved")
    # Row 2: sender_id present but no entity row → unresolved_entity_rows
    _seed_message_p39(conn, 555, 2, sender_id=999, sender_first_name=None)
    # Row 3: sender_id is NULL → null_sender_rows
    _seed_message_p39(conn, 555, 3, sender_id=None, sender_first_name=None)
    conn.commit()
    server = make_server(conn)
    caplog.clear()
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        resp = await server._list_messages({"dialog_id": 555, "limit": 50})
    assert resp["ok"] is True
    records = [r for r in caplog.records if r.message == "list_messages rendered"]
    assert len(records) == 1, f"Expected 1 log record, got: {[r.message for r in caplog.records]}"
    rec = cast(_RenderedListMessagesLogRecord, records[0])
    assert rec.dialog_id == 555
    assert rec.rows == 3
    assert rec.null_sender_rows == 1
    assert rec.unresolved_entity_rows == 1


def test_slow_successful_request_completion_is_logged_as_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Slow successful calls remain visible after ordinary completion logs are compacted."""
    server = make_server()
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        server._log_request_completion("list_dialogs", "request-1", {"ok": True}, duration_s=1.001)

    records = [record for record in caplog.records if "daemon_api_slow_request" in record.getMessage()]
    assert len(records) == 1
    assert records[0].levelname == "WARNING"
    assert "method=list_dialogs" in records[0].getMessage()
    assert "ok=True" in records[0].getMessage()
    assert "threshold_s=1.000" in records[0].getMessage()


@pytest.mark.asyncio
async def test_list_messages_logs_zero_counters_when_empty(caplog: pytest.LogCaptureFixture) -> None:
    """Empty synced dialog emits log with zero counters."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=777)
    conn.commit()
    server = make_server(conn)
    caplog.clear()
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        await server._list_messages({"dialog_id": 777, "limit": 50})
    records = [r for r in caplog.records if r.message == "list_messages rendered"]
    assert len(records) == 1
    rec = cast(_RenderedListMessagesLogRecord, records[0])
    assert rec.rows == 0
    assert rec.null_sender_rows == 0
    assert rec.unresolved_entity_rows == 0


@pytest.mark.asyncio
async def test_unenrolled_local_history_emits_counter(caplog: pytest.LogCaptureFixture) -> None:
    """Unenrolled reads use the same local projection observability."""
    conn = _make_db()
    # No sync enrollment; no remote fallback is permitted.
    server = make_server(conn)

    # Mock telegram client to return empty list (avoid real API call)
    iter_calls: list[object] = []

    async def _empty_iter_messages(*args: object, **kwargs: object):  # type: ignore[misc]
        iter_calls.append(args)
        return
        yield  # make it an async generator

    server._client.iter_messages = _empty_iter_messages
    caplog.clear()
    with caplog.at_level("INFO", logger="mcp_telegram.daemon_api"):
        await server._list_messages({"dialog_id": 999_999_999, "limit": 10, "message_state": "sent"})
    records = [r for r in caplog.records if r.message == "list_messages rendered"]
    assert iter_calls == []
    assert len(records) == 1


# ---------------------------------------------------------------------------
# Phase 39.1-02: effective_sender_id SQL projection tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_effective_sender_dm_outgoing() -> None:
    """DM outgoing (sender_id=NULL, out=1) resolves effective_sender_id to self_id."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=1,
        sender_id=None,
        sender_first_name=None,
        out=1,
        is_service=0,
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 99999
    resp = await server._list_messages({"dialog_id": 268071163, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["effective_sender_id"] == 99999


@pytest.mark.asyncio
async def test_list_messages_effective_sender_dm_incoming() -> None:
    """DM incoming (sender_id=NULL, out=0) resolves effective_sender_id to dialog_id (peer)."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=1,
        sender_id=None,
        sender_first_name=None,
        out=0,
        is_service=0,
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 99999
    resp = await server._list_messages({"dialog_id": 268071163, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["effective_sender_id"] == 268071163


@pytest.mark.asyncio
async def test_list_messages_effective_sender_service_message_is_null() -> None:
    """Service message (is_service=1, sender_id=NULL) keeps effective_sender_id=NULL."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=1,
        sender_id=None,
        sender_first_name=None,
        out=0,
        is_service=1,
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 99999
    resp = await server._list_messages({"dialog_id": 268071163, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["effective_sender_id"] is None
    assert _response_messages(resp)[0]["is_service"] == 1


@pytest.mark.asyncio
async def test_list_messages_effective_sender_group_unknown_is_null() -> None:
    """Group unknown sender (dialog_id<0, sender_id=NULL, is_service=0) stays NULL."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=-100123)
    _seed_message_p39(
        conn,
        dialog_id=-100123,
        message_id=1,
        sender_id=None,
        sender_first_name=None,
        out=0,
        is_service=0,
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 99999
    resp = await server._list_messages({"dialog_id": -100123, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["effective_sender_id"] is None


def test_msg_to_dict_telethon_fallback_computes_effective_sender() -> None:
    """_msg_to_dict: DM outgoing with sender_id=None, out=True resolves effective_sender_id=self_id."""
    from types import SimpleNamespace

    # Minimal telethon-ish mock
    mock_date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg = SimpleNamespace(
        id=42,
        date=mock_date,
        message="hi",
        sender_id=None,
        sender=None,
        media=None,
        reactions=None,
        reply_to=None,
        reply_to_msg_id=None,
        forum_topic_id=None,
        edit_date=None,
        out=True,
    )
    result = message_to_dict(cast(_MessageLike, mock_msg), dialog_id=268071163, self_id=99999)
    assert result["effective_sender_id"] == 99999
    assert result["is_service"] == 0
    assert result["out"] == 1


def test_msg_to_dict_telethon_fallback_dm_incoming() -> None:
    """_msg_to_dict: DM incoming (out=False, sender_id=None) resolves to dialog_id (peer)."""
    from types import SimpleNamespace

    mock_date = SimpleNamespace(timestamp=lambda: 1700000000.0)
    mock_msg = SimpleNamespace(
        id=42,
        date=mock_date,
        message="hi",
        sender_id=None,
        sender=None,
        media=None,
        reactions=None,
        reply_to=None,
        reply_to_msg_id=None,
        forum_topic_id=None,
        edit_date=None,
        out=False,
    )
    result = message_to_dict(cast(_MessageLike, mock_msg), dialog_id=268071163, self_id=99999)
    assert result["effective_sender_id"] == 268071163
    assert result["is_service"] == 0


@pytest.mark.asyncio
async def test_list_messages_dm_outgoing_resolves_sender_first_name_via_e_eff() -> None:
    """DM outgoing: e_eff JOIN on effective_sender_id=self_id resolves self's name."""
    conn = _make_db()
    _seed_synced_dialog_p39(conn, dialog_id=268071163)
    _seed_entity_p39(conn, entity_id=99999, name="Me")
    _seed_message_p39(
        conn,
        dialog_id=268071163,
        message_id=1,
        sender_id=None,
        sender_first_name=None,
        out=1,
        is_service=0,
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 99999
    resp = await server._list_messages({"dialog_id": 268071163, "limit": 10})
    assert resp["ok"] is True
    assert _response_messages(resp)[0]["sender_first_name"] == "Me"


# --- Archived dotMD source-export dispatch ---------------------------


@pytest.mark.asyncio
async def test_archived_dotmd_source_export_methods_are_not_registered() -> None:
    server = make_server()

    handlers = server._dispatch_handlers()
    assert {
        "describe_source",
        "export_source_changes",
        "read_source_unit_window",
    }.isdisjoint(handlers)

    for method in ("describe_source", "export_source_changes", "read_source_unit_window"):
        assert await server._dispatch({"method": method}) == {"ok": False, "error": "unknown_method"}


@pytest.mark.asyncio
async def test_archived_dotmd_dispatch_does_not_affect_active_daemon_api() -> None:
    server = make_server()

    result = await server._dispatch({"method": "resolve_entity", "query": "not present"})

    assert result["ok"] is True
    assert result.get("error") != "unknown_method"


# --- Phase 999.1: get_my_recent_activity ----------------------------


@pytest.mark.asyncio
async def test_get_my_recent_activity_never_run() -> None:
    """An empty local archive has no more matches."""
    server = make_server(_make_db_with_activity())
    req = {"method": "get_my_recent_activity", "since_hours": 168, "limit": 100}
    resp = await server._dispatch(req)
    assert resp["ok"] is True
    data = _activity_data(resp)
    assert data["comments"] == []
    assert data["has_more_local_matches"] is False
    assert "scan_status" not in data and "scanned_at" not in data


@pytest.mark.asyncio
async def test_recent_activity_explicit_historical_bound_does_not_apply_default_window() -> None:
    server = make_server(_make_db_with_activity())
    with server._conn:
        server._conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 1, 1704067200, 'old', 1, 0, 0)"
        )
    request = {"method": "get_my_recent_activity", "dialog_kinds": ["all"], "sent_after": "2024-01-01T00:00:00Z"}
    response = await server._dispatch(request)
    assert [row["text"] for row in cast(list[dict[str, object]], _activity_data(response)["comments"])] == ["old"]
    response = await server._dispatch({**request, "since_hours": 168})
    assert _activity_data(response)["comments"] == []
    response = await server._dispatch(
        {**request, "sent_after": "2024-01-01T01:00:00+01:00", "sent_before": "2024-01-01T00:00:00Z"}
    )
    assert len(cast(list[dict[str, object]], _activity_data(response)["comments"])) == 1
    response = await server._dispatch({**request, "sent_after": "2024-01-01T00:00:00.1Z"})
    assert _activity_data(response)["comments"] == []
    response = await server._dispatch({**request, "sent_before": "2023-12-31T23:59:59Z"})
    assert response["error"] == "invalid_time_bound"


@pytest.mark.asyncio
async def test_get_my_recent_activity_filters_by_since_hours() -> None:
    """since_hours=1 returns only the recent row."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 1, ?, 'recent', 1, 0, 0)",
            (now - 60,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 2, ?, 'old', 1, 0, 0)",
            (now - 999_999,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")
    resp = await server._dispatch({"method": "get_my_recent_activity", "since_hours": 1, "dialog_kinds": ["all"]})
    texts = [c["text"] for c in cast(list[dict[str, object]], _activity_data(resp)["comments"])]
    assert texts == ["recent"]
    assert _activity_data(resp)["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_projects_media_only_content() -> None:
    """Media-only own messages retain a usable primary content value."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "CREATE TABLE message_entities ("
            "dialog_id INTEGER, message_id INTEGER, offset INTEGER, length INTEGER, type TEXT, value TEXT)"
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, media_kind, media_payload, out, is_service, is_deleted) "
            "VALUES (42, 1, ?, NULL, 'photo', '{}', 1, 0, 0)",
            (now - 60,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 2, ?, 'site', 1, 0, 0)",
            (now - 30,),
        )
        server._conn.execute("INSERT INTO message_entities VALUES (42, 2, 0, 4, 'text_url', 'https://example.com')")
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["all"]})
    comments = cast(list[dict[str, object]], _activity_data(resp)["comments"])
    assert comments[0]["text"] is None
    assert comments[0]["media_description"] == "[фото]"
    assert comments[1]["text"] == "[site](https://example.com)"


@pytest.mark.asyncio
async def test_get_my_recent_activity_returns_latest_page_chronologically() -> None:
    """The daemon selects the latest N own messages but presents them oldest-to-newest."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        for message_id, age_seconds in ((1, 300), (2, 200), (3, 100)):
            server._conn.execute(
                "INSERT INTO messages "
                "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
                "VALUES (42, ?, ?, ?, 1, 0, 0)",
                (message_id, now - age_seconds, f"mine-{message_id}"),
            )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch(
        {"method": "get_my_recent_activity", "since_hours": 1, "limit": 2, "dialog_kinds": ["all"]}
    )

    assert [comment["message_id"] for comment in cast(list[dict[str, object]], _activity_data(resp)["comments"])] == [
        2,
        3,
    ]
    assert _activity_data(resp)["has_more_local_matches"] is True
    exact = await server._dispatch(
        {"method": "get_my_recent_activity", "since_hours": 1, "limit": 3, "dialog_kinds": ["all"]}
    )
    assert _activity_data(exact)["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_filters_by_time_and_text() -> None:
    """sent_after/sent_before and text_query should narrow the own-message rows."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (42, 'My Group', 'supergroup')"
        )
        server._conn.executemany(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, ?, ?, ?, 1, 0, 0)",
            [
                (1, now - 3600, "keep alpha"),
                (2, now - 1800, "skip beta"),
                (3, now - 600, "keep gamma"),
            ],
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch(
        {
            "method": "get_my_recent_activity",
            "dialog_kinds": ["all"],
            "sent_after": "2024-01-01T00:00:00Z",
            "sent_before": "2099-01-01T00:00:00Z",
            "text_query": "keep",
        }
    )
    comments = cast(list[dict[str, object]], _activity_data(resp)["comments"])
    assert [comment["message_id"] for comment in comments] == [1, 3]
    assert [comment["text"] for comment in comments] == ["keep alpha", "keep gamma"]


@pytest.mark.asyncio
@pytest.mark.parametrize("file_backed", [False, True])
async def test_get_my_recent_activity_matches_unicode_text_before_limit(tmp_path: Path, file_backed: bool) -> None:
    conn = _make_db_with_activity()
    now = int(time.time())
    conn.executemany(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
        "VALUES (42, ?, ?, ?, 1, 0, 0)",
        [(1, now - 30, "ПРИВЕТ %_ World"), (2, now - 20, None), (3, now - 10, "другое")],
    )
    conn.commit()
    server = make_server(conn)
    if file_backed:
        db_path = tmp_path / "sync.db"
        file_conn = sqlite3.connect(db_path)
        conn.backup(file_conn)
        file_conn.close()
        server._sync_db_path = db_path

    for query in ("привет", "ПриВеТ", "WORLD", "%_"):
        resp = await server._dispatch(
            {"method": "get_my_recent_activity", "dialog_kinds": ["all"], "text_query": query, "limit": 1}
        )
        comments = cast(list[dict[str, object]], _activity_data(resp)["comments"])
        assert [comment["message_id"] for comment in comments] == [1]
        assert _activity_data(resp)["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_filters_kinds_time_and_text_together() -> None:
    """dialog_kinds + time bounds + text_query must combine on the same row set."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    before = datetime.fromtimestamp(now - 4000, tz=UTC).isoformat().replace("+00:00", "Z")
    after = datetime.fromtimestamp(now - 100, tz=UTC).isoformat().replace("+00:00", "Z")
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (42, 'My Group', 'supergroup')"
        )
        server._conn.execute("INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (99, 'DM', 'user')")
        server._conn.executemany(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (?, ?, ?, ?, 1, 0, 0)",
            [
                (42, 1, now - 3000, "keep group row"),
                (42, 2, now - 3000, "skip group row"),
                (99, 3, now - 3000, "keep dm row"),
            ],
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch(
        {
            "method": "get_my_recent_activity",
            "dialog_kinds": ["group"],
            "limit": 1,
            "sent_after": before,
            "sent_before": after,
            "text_query": "keep",
        }
    )
    comments = cast(list[dict[str, object]], _activity_data(resp)["comments"])
    assert [comment["message_id"] for comment in comments] == [1]
    assert [comment["dialog_id"] for comment in comments] == [42]
    assert [comment["text"] for comment in comments] == ["keep group row"]
    assert _activity_data(resp)["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_joins_dialog_name() -> None:
    """dialog_name/type/category/reply_count are populated for own-message activity."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO entities (id, type, name, username, name_normalized, updated_at) "
            "VALUES (42, 'group', 'My Group', NULL, 'my group', ?)",
            (now,),
        )
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (42, 'My Group', 'supergroup')"
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted, reply_count) "
            "VALUES (42, 1, ?, 'hi', 1, 0, 0, 4)",
            (now - 60,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")
    resp = await server._dispatch({"method": "get_my_recent_activity"})
    comment = cast(dict[str, object], cast(list[dict[str, object]], _activity_data(resp)["comments"])[0])
    assert comment["dialog_name"] == "My Group"
    assert comment["dialog_type"] == "supergroup"
    assert comment["dialog_category"] == "group"
    assert comment["reply_count"] == 4


@pytest.mark.asyncio
async def test_get_my_recent_activity_prefers_dialogs_name_for_own_only() -> None:
    """When entities is absent, dialogs.name should populate dialog_name for own_only peers."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (999, 'Resolved Dialog', 'supergroup')"
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (999, 1, ?, 'x', 1, 0, 0)",
            (now - 60,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")
    resp = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["all"]})
    assert (
        cast(dict[str, object], cast(list[dict[str, object]], _activity_data(resp)["comments"])[0])["dialog_name"]
        == "Resolved Dialog"
    )


@pytest.mark.asyncio
async def test_get_my_recent_activity_counts_local_direct_replies() -> None:
    """reply_count includes local messages that directly reply to the own message."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO entities (id, type, name, username, name_normalized, updated_at) "
            "VALUES (42, 'group', 'My Group', NULL, 'my group', ?)",
            (now,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted, reply_count) "
            "VALUES (42, 10, ?, 'mine', 1, 0, 0, 0)",
            (now - 60,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted, reply_to_msg_id) "
            "VALUES (42, 11, ?, 'reply', 0, 0, 0, 10)",
            (now - 30,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch({"method": "get_my_recent_activity"})

    first_comment = cast(dict[str, object], cast(list[dict[str, object]], _activity_data(resp)["comments"])[0])
    assert first_comment["message_id"] == 10
    assert first_comment["reply_count"] == 1


@pytest.mark.asyncio
async def test_get_my_recent_activity_falls_back_to_str_dialog_id() -> None:
    """When no entities row exists, dialog_name falls back to str(dialog_id)."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (999, 1, ?, 'x', 1, 0, 0)",
            (now - 60,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")
    resp = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["all"]})
    assert (
        cast(dict[str, object], cast(list[dict[str, object]], _activity_data(resp)["comments"])[0])["dialog_name"]
        == "999"
    )


@pytest.mark.asyncio
async def test_get_my_recent_activity_default_filters_dms_before_limit() -> None:
    """Default filtering handles many newer DMs before SQL LIMIT, including historical forums."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (-1001, 'Group', 'supergroup')"
        )
        server._conn.execute(
            "INSERT INTO entities (id,type,name,username,name_normalized,updated_at) "
            "VALUES (-1001,'User','Stale DM Type',NULL,'stale dm type',?)",
            (now,),
        )
        server._conn.executemany(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (?, 1, ?, 'newer-dm', 1, 0, 0)",
            [
                (
                    10000 + i,
                    now - i,
                )
                for i in range(1001)
            ],
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (-1001, 2, ?, 'group-older', 1, 0, 0)",
            (now - 2000,),
        )
        server._conn.execute(
            "INSERT INTO topic_metadata (dialog_id,topic_id,title,is_general,is_deleted,updated_at) "
            "VALUES (-1002,1,'General',1,0,?)",
            (now,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (-1002, 3, ?, 'historical-forum', 1, 0, 0)",
            (now - 3000,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    sql = []
    server._conn.set_trace_callback(sql.append)
    resp = await server._dispatch({"method": "get_my_recent_activity", "since_hours": 1, "limit": 2})
    server._conn.set_trace_callback(None)
    assert _activity_data(resp)["dialog_kinds"] == ["group", "forum"]
    assert [
        (c["dialog_id"], c["dialog_category"], c["text"])
        for c in cast(list[dict[str, object]], _activity_data(resp)["comments"])
    ] == [(-1002, "forum", "historical-forum"), (-1001, "group", "group-older")]
    assert any("json_each(" in statement and "LIMIT 3" in statement for statement in sql)

    empty = await server._dispatch(
        {"method": "get_my_recent_activity", "since_hours": 1, "limit": 2, "dialog_kinds": ["channel"]}
    )
    empty_data = _activity_data(empty)
    assert empty_data["comments"] == []
    assert empty_data["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_forum_kind_uses_topic_metadata() -> None:
    """A supergroup with topic metadata is filterable as forum."""
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        server._conn.execute(
            "INSERT OR REPLACE INTO dialogs (dialog_id, name, type) VALUES (-1002, 'Forum', 'supergroup')"
        )
        server._conn.execute(
            "INSERT INTO topic_metadata "
            "(dialog_id, topic_id, title, is_general, is_deleted, updated_at) "
            "VALUES (-1002, 1, 'General', 1, 0, ?)",
            (now,),
        )
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (-1002, 1, ?, 'forum-message', 1, 0, 0)",
            (now - 60,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")

    resp = await server._dispatch({"method": "get_my_recent_activity", "since_hours": 1, "dialog_kinds": ["forum"]})
    assert [
        (c["dialog_id"], c["dialog_category"], c["text"])
        for c in cast(list[dict[str, object]], _activity_data(resp)["comments"])
    ] == [(-1002, "forum", "forum-message")]


@pytest.mark.asyncio
async def test_get_my_recent_activity_rejects_invalid_dialog_kinds() -> None:
    """Invalid dialog_kinds returns a daemon-level recoverable error."""
    server = make_server(_make_db_with_activity())
    resp = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["spaceship"]})
    assert resp["ok"] is False
    assert resp["error"] == "invalid_dialog_kinds"
    assert "dialog_kinds entries" in cast(str, resp["message"])


@pytest.mark.asyncio
async def test_get_my_recent_activity_rejects_invalid_time_and_text_bounds() -> None:
    """Invalid time bounds and non-string text_query should be rejected before SQL."""
    server = make_server(_make_db_with_activity())
    resp = await server._dispatch(
        {
            "method": "get_my_recent_activity",
            "sent_after": 123,
            "sent_before": "not-a-timestamp",
            "text_query": 456,
        }
    )
    assert resp["ok"] is False
    assert resp["error"] in {"invalid_time_bound", "invalid_text_query"}


def test_parse_recent_activity_request_rejects_invalid_sent_before() -> None:
    from mcp_telegram.daemon_activity_stats import _parse_recent_activity_request

    parsed, error = _parse_recent_activity_request({"sent_before": 123})
    assert parsed is None
    assert error == {"ok": False, "error": "invalid_time_bound", "message": "sent_before is invalid"}


def test_parse_recent_activity_request_accepts_z_and_naive_bounds_and_blank_text_query() -> None:
    from mcp_telegram.daemon_activity_stats import _parse_recent_activity_request

    parsed, error = _parse_recent_activity_request(
        {
            "sent_after": "2026-01-01T00:00:00Z",
            "sent_before": "2026-01-02T00:00:00",
            "text_query": "   ",
        }
    )
    assert error is None
    assert parsed is not None
    assert parsed.sent_after_ts is not None
    assert parsed.sent_before_ts is not None
    assert parsed.text_query is None


def test_parse_recent_activity_request_rejects_non_string_text_query() -> None:
    from mcp_telegram.daemon_activity_stats import _parse_recent_activity_request

    parsed, error = _parse_recent_activity_request({"text_query": 123})
    assert parsed is None
    assert error == {"ok": False, "error": "invalid_text_query", "message": "text_query must be a string"}


def test_parse_recent_activity_request_normalizes_dialog_kinds_aliases() -> None:
    from mcp_telegram.daemon_activity_stats import _parse_recent_activity_request

    parsed, error = _parse_recent_activity_request({"dialog_kinds": ["dm", "forums", "unknown"]})
    assert error is None
    assert parsed is not None
    assert parsed.dialog_kinds == ["user", "bot", "forum", "unknown"]


def test_build_recent_activity_rows_query_wraps_filters() -> None:
    from mcp_telegram.daemon_activity_stats import _build_recent_activity_rows_query, _where_clause

    sql = _build_recent_activity_rows_query("m.out = 1", "dialog_kind IN (?)")
    assert "WHERE m.out = 1" in sql
    assert "WHERE dialog_kind IN (?)" in sql
    assert "messages replies INDEXED BY idx_messages_reply" in sql
    assert "GROUP BY dialog_id, reply_to_msg_id" not in sql
    assert _build_recent_activity_rows_query("", "").startswith("WITH typed_activity AS (SELECT")
    assert _where_clause("m.out = 1") == "WHERE m.out = 1"
    assert _where_clause("") == ""


@pytest.mark.asyncio
async def test_get_my_recent_activity_clamps_since_hours() -> None:
    """Wildly out-of-range since_hours must not crash — clamped to 8760."""
    server = make_server(_make_db_with_activity())
    # Request wildly out-of-range since_hours — must not crash or error out
    resp = await server._dispatch({"method": "get_my_recent_activity", "since_hours": 999_999})
    assert resp["ok"] is True
    assert _activity_data(resp)["has_more_local_matches"] is False


@pytest.mark.asyncio
async def test_get_my_recent_activity_filters_incoming_messages() -> None:
    """All three predicate filters are load-bearing: out=1 AND is_service=0 AND is_deleted=0.

    Cross-AI review (2026-04-24) HIGH finding: `WHERE m.out = 1` alone
    is too broad after unification because the unified messages table
    also holds is_service=1 rows (group join/leave events) and
    is_deleted=1 rows (tombstones) that activity_comments never stored.
    This test seeds all four combinations and asserts the tool returns
    ONLY the (out=1, is_service=0, is_deleted=0) row.
    """
    server = make_server(_make_db_with_activity())
    now = int(time.time())
    with server._conn:
        # KEEP: outgoing, non-service, non-deleted.
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 1, ?, 'mine', 1, 0, 0)",
            (now - 60,),
        )
        # DROP: out=0 (incoming from full sync).
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 2, ?, 'theirs', 0, 0, 0)",
            (now - 120,),
        )
        # DROP: out=1 but is_service=1 (e.g. 'You created this group').
        #   activity_comments never stored service rows — the read path
        #   must not start surfacing them after unification.
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 3, ?, 'you-created-group', 1, 1, 0)",
            (now - 180,),
        )
        # DROP: out=1 but is_deleted=1 (tombstone for a message the user
        #   deleted). Same rationale — must not leak via the read path.
        server._conn.execute(
            "INSERT INTO messages "
            "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
            "VALUES (42, 4, ?, 'ghost', 1, 0, 1)",
            (now - 240,),
        )
        server._conn.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
        server._conn.execute(f"UPDATE activity_sync_state SET value='{now}' WHERE key='last_sync_at'")
    resp = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["all"]})
    texts = sorted(cast(str, c["text"]) for c in cast(list[dict[str, object]], _activity_data(resp)["comments"]))
    assert texts == ["mine"], (
        f"Expected exactly the (out=1, is_service=0, is_deleted=0) row 'mine'; "
        f"got {texts}. Did the SQL predicate omit is_service/is_deleted filters?"
    )


def test_search_messages_finds_migrated_own_message() -> None:
    """Historical own messages become searchable when migration 85 completes."""
    from mcp_telegram.sync_db import _apply_migration_85

    conn = _make_db_with_activity()
    # _make_db() creates messages_fts only with with_fts=True (default False).
    # Recreate the missing historical index before the final migration.
    from mcp_telegram.fts import MESSAGES_FTS_DDL

    conn.execute(MESSAGES_FTS_DDL)
    conn.commit()

    # Seed an out=1 row as if v15 migration had just placed it there.
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
        "VALUES (42, 7, 1700000000, 'unique-search-needle alpha', 1, 0, 0)",
    )
    conn.commit()

    conn.execute("DELETE FROM schema_version WHERE version=85")
    conn.commit()
    assert _apply_migration_85(conn, 84) == 85

    # Now the row must be findable via FTS MATCH.
    # messages_fts stores dialog_id and message_id as UNINDEXED columns;
    # messages uses WITHOUT ROWID so we join on the natural PK pair.
    # FTS5 MATCH must target stemmed_text column and use the stemmed query form
    # (same as daemon_api._search_messages via stem_query()).
    from mcp_telegram.fts import stem_query

    stemmed = stem_query("unique-search-needle")
    hits = conn.execute(
        "SELECT m.dialog_id, m.message_id, m.text "
        "FROM messages_fts fts "
        "JOIN messages m ON m.dialog_id = fts.dialog_id AND m.message_id = fts.message_id "
        "WHERE fts.stemmed_text MATCH ? AND m.out = 1",
        (stemmed,),
    ).fetchall()
    assert len(hits) == 1, f"D-5 violated: migrated own message must be FTS-searchable after migration 85. Hits: {hits}"
    assert hits[0] == (42, 7, "unique-search-needle alpha")


# ---------------------------------------------------------------------------
# _resolve_dialog_name — step 2.5 dialogs snapshot table (Phase 46 D-04)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_dialog_name_dialogs_snapshot_exact_match() -> None:
    """Step 2.5 resolves dialog by exact name from dialogs table; iter_dialogs not called."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 12345, name="Project Foo", type_="user")

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError("force fallthrough from step 1"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("step 2.5 must hit; iter_dialogs forbidden"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(required_dialog_selector(dialog="Project Foo"))

    assert result == 12345
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_dialogs_snapshot_substring_is_suggestion_only() -> None:
    """A unique approximate match suggests an id but does not auto-select it."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 777, name="Acme Corp Discussion", type_="supergroup")
    _publish_test_dialog_directory(conn)

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("forbidden"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(
        required_dialog_selector(dialog="acme corp"),
    )

    assert isinstance(result, dict)
    assert result["error"] == "dialog_not_found"
    assert cast(dict[str, object], result["suggestion"])["entity_id"] == 777
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_fuzzy_suggestion_reports_incomplete_coverage() -> None:
    """A fuzzy suggestion never claims absence while local directory coverage is incomplete."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 778, name="Acme Corp Discussion", type_="supergroup")

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("forbidden"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(required_dialog_selector(dialog="acme corp"))

    assert isinstance(result, dict)
    assert result["error"] == "dialog_directory_incomplete"
    assert cast(dict[str, object], result["suggestion"])["entity_id"] == 778
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_retains_exact_omitted_identity() -> None:
    """An exact retained name remains usable after omission from the latest directory."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 999, name="Old Group", type_="supergroup")
    _mark_directory_omitted(conn, 999)

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_messages = MagicMock(side_effect=AssertionError("hidden selector must not read messages"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("hidden selector must stay local"))

    server = make_server(conn, client)
    result = await server._dispatch({"method": "list_messages", "dialog": "Old Group"})

    assert result["ok"] is True
    assert cast(dict[str, object], result["data"])["dialog_id"] == 999
    cast(MagicMock, client.iter_dialogs).assert_not_called()
    cast(MagicMock, client.iter_messages).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_dialogs_snapshot_matches_access_lost() -> None:
    """Access-lost archives remain resolvable by cached dialog name."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1001, name="Lost Group", type_="supergroup")
    _insert_synced_dialog(conn, 1001, status="access_lost", access_lost_at=1700000000)

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("cached archive should resolve without Telegram"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(required_dialog_selector(dialog="Lost Group"))

    assert result == 1001
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_combines_entities_and_dialogs_before_fail_closed_decision() -> None:
    """Entity-only rows do not expand the canonical natural-name directory."""
    conn = _make_db_with_dialogs()
    conn.execute(
        "INSERT INTO entities (id, type, name, name_normalized, updated_at) VALUES (?, ?, ?, ?, ?)",
        (111, "user", "Same Name", "same name", 1700000000),
    )
    conn.commit()
    _seed_dialog_row(conn, 222, name="Same Name", type_="user")

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("forbidden"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(required_dialog_selector(dialog="Same Name"))

    assert result == 222
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.asyncio
async def test_resolve_dialog_name_dialogs_snapshot_case_insensitive() -> None:
    """Step 2.5 is case-insensitive — 'PROJECT FOO' matches 'Project Foo'."""
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 555, name="Project Foo", type_="user")

    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError(""))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("forbidden"))

    server = make_server(conn, client)
    result = await server._resolve_dialog_id(required_dialog_selector(dialog="PROJECT FOO"))

    assert result == 555
    cast(MagicMock, client.iter_dialogs).assert_not_called()


@pytest.mark.parametrize("method", ["list_messages", "search_messages", "list_topics", "get_dialog_stats"])
@pytest.mark.parametrize("dialog_id", [True, False, 0])
async def test_raw_dialog_selector_rejects_boolean_and_zero_ids(method: str, dialog_id: object) -> None:
    server = make_server(_make_db_with_dialogs(with_fts=method == "search_messages"))
    request: dict[str, object] = {"method": method, "dialog_id": dialog_id}
    if method == "search_messages":
        request["query"] = "needle"

    result = await server._dispatch(request)

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"


@pytest.mark.parametrize("method", ["list_messages", "search_messages", "list_topics", "get_dialog_stats"])
@pytest.mark.parametrize("dialog", ["0", "+0", "-0"])
async def test_raw_dialog_selector_rejects_zero_strings(method: str, dialog: str) -> None:
    server = make_server(_make_db_with_dialogs(with_fts=method == "search_messages"))
    request: dict[str, object] = {"method": method, "dialog": dialog}
    if method == "search_messages":
        request["query"] = "needle"

    result = await server._dispatch(request)

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"


@pytest.mark.parametrize("method", ["list_messages", "list_topics", "get_dialog_stats"])
async def test_raw_required_dialog_selector_preserves_missing_error(method: str) -> None:
    result = await make_server(_make_db_with_dialogs())._dispatch({"method": method})

    assert result["ok"] is False
    assert result["error"] == "missing_dialog"


@pytest.mark.parametrize("method", ["list_messages", "search_messages", "list_topics", "get_dialog_stats"])
async def test_raw_dialog_selector_rejects_conflicting_fields(method: str) -> None:
    server = make_server(_make_db_with_dialogs(with_fts=method == "search_messages"))
    request: dict[str, object] = {"method": method, "dialog_id": 42, "dialog": "Other Chat"}
    if method == "search_messages":
        request["query"] = "needle"

    result = await server._dispatch(request)

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"


async def test_duplicate_exact_dialog_names_fail_closed_with_deterministic_ids_and_no_read() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 101, name="Twin Project", type_="user")
    _seed_dialog_row(conn, 202, name="Twin Project", type_="supergroup")
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=ValueError("not found"))
    client.iter_dialogs = MagicMock(side_effect=_empty_dialogs)
    client.iter_messages = MagicMock(side_effect=AssertionError("ambiguous selector must not read messages"))
    server = make_server(conn, client)

    first = await server._dispatch({"method": "list_messages", "dialog": "Twin Project"})
    second = await server._dispatch({"method": "list_messages", "dialog": "Twin Project"})

    assert first["ok"] is False
    assert first["error"] == "ambiguous_dialog"
    assert first["candidates"] == second["candidates"]
    candidates = cast(list[dict[str, object]], first["candidates"])
    assert {candidate["entity_id"] for candidate in candidates} == {101, 202}
    assert {candidate["entity_id"]: candidate["entity_type"] for candidate in candidates} == {
        101: "user",
        202: "supergroup",
    }
    assert {candidate["disambiguation_hint"] for candidate in candidates} == {
        '2 entities match "Twin Project": supergroup, user. Specify @username or numeric id.'
    }
    assert first["required_action"] == (
        "Retry with an exact dialog id from structuredContent.error.details.candidates."
    )
    cast(MagicMock, client.iter_messages).assert_not_called()


async def test_multiple_substring_dialog_matches_fail_closed_before_stats_query() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 303, name="Alpha Project")
    _seed_dialog_row(conn, 404, name="Beta Project")
    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=_empty_dialogs)
    server = make_server(conn, client)

    result = await server._dispatch({"method": "get_dialog_stats", "dialog": "Project"})

    assert result["ok"] is False
    assert result["error"] == "ambiguous_dialog"
    candidates = cast(list[dict[str, object]], result["candidates"])
    assert {candidate["entity_id"] for candidate in candidates} == {303, 404}


async def test_search_messages_local_ambiguity_skips_slow_telegram_enumeration() -> None:
    """A local ambiguous selector fails before the search path can acquire Telegram state."""
    conn = _make_db_with_dialogs(with_fts=True)
    _seed_dialog_row(conn, 303, name="Alpha Project")
    _seed_dialog_row(conn, 404, name="Beta Project")
    client = _TestClient()
    client.iter_dialogs = MagicMock(side_effect=AssertionError("local ambiguity must not enumerate Telegram"))
    client.iter_messages = MagicMock(side_effect=AssertionError("ambiguous selector must not read Telegram messages"))
    server = make_server(conn, client)

    result = await asyncio.wait_for(
        server._dispatch({"method": "search_messages", "dialog": "Project", "query": "needle"}),
        timeout=0.1,
    )

    assert result["ok"] is False
    assert result["error"] == "ambiguous_dialog"
    assert {candidate["entity_id"] for candidate in cast(list[dict[str, object]], result["candidates"])} == {303, 404}
    cast(MagicMock, client.iter_dialogs).assert_not_called()
    cast(MagicMock, client.iter_messages).assert_not_called()


async def test_unique_exact_name_precedes_nearby_substring_and_exact_id_bypasses_lookup() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 505, name="Project")
    _seed_dialog_row(conn, 606, name="Project Archive")
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("local exact match must not require Telegram"))
    server = make_server(conn, client)

    assert await server._resolve_dialog_id(required_dialog_selector(exact_id=707)) == 707
    assert await server._resolve_dialog_id(required_dialog_selector(dialog="Project")) == 505


async def test_list_topics_dialog_resolution_remains_local_only() -> None:
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("list_topics must not resolve remotely"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("list_topics must not enumerate Telegram dialogs"))
    server = make_server(_make_db_with_dialogs(), client)

    result = await server._dispatch({"method": "list_topics", "dialog": "Remote Only"})

    assert result["ok"] is False
    assert result["error"] == "dialog_directory_incomplete"
    cast(AsyncMock, client.get_entity).assert_not_awaited()
    cast(MagicMock, client.iter_dialogs).assert_not_called()


async def test_dialog_username_selector_ignores_entity_cache_for_canonical_bundles() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 1303, name="Shared User", type_="user")
    _seed_dialog_row(conn, 1404, name="Shared Group", type_="supergroup")
    conn.executemany(
        "INSERT INTO entities (id, type, name, username, name_normalized, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1303, "User", "Shared User", "shared", "shared user", 1_700_000_000),
            (1404, "Channel", "Shared Group", "shared", "shared group", 1_700_000_000),
        ],
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("ambiguous local username must fail closed"))
    server = make_server(conn, client)

    result = await server._resolve_dialog_id(required_dialog_selector(dialog="@shared"))

    assert isinstance(result, dict)
    assert result["error"] == "dialog_directory_incomplete"
    cast(AsyncMock, client.get_entity).assert_not_awaited()


# ---------------------------------------------------------------------------
# Task 03 (Plan 53-05): Account-trace scope-remap tests
#
# These tests assert the six sub-points (a)-(f) from the plan specification:
#   (a) linked discussion group enrolled as own_only in synced_dialogs and
#       present in activity_dialog_state
#   (b) candidate set includes linked supergroup with author_search strategy
#       and coverage no longer signature_only/unsupported
#   (c) query-side proof: channel-scoped trace evidence CONTAINS own-messages
#       stored under linked_chat_id
#   (d) built SQL uses m.dialog_id IN (...)
#   (e) authorship-bounded (from_id = target_user_id equivalent)
#   (f) pagination second-page carries scope_dialog_ids in the token and
#       rebuilds the IN(...) scope WITHOUT a live GetFullChannel call
#   (g) no-discussion-group channel: unchanged scalar behavior
# ---------------------------------------------------------------------------


def _make_trace_db() -> sqlite3.Connection:
    """Minimal in-memory DB for account-trace scope-remap tests.

    Includes all tables required by:
    - build_evidence_query                  (messages, dialogs, entities, topic_metadata)
    - _trace_candidate_dialogs             (synced_dialogs, dialogs, trace_coverage_fragments,
                                            entity_details)
    - enroll_activity_dialog               (activity_dialog_state, synced_dialogs)
    """
    conn = _register_sqlite_connection(sqlite3.connect(":memory:"))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE synced_dialogs (
            dialog_id           INTEGER PRIMARY KEY,
            status              TEXT NOT NULL DEFAULT 'not_synced',
            history_depth_complete INTEGER NOT NULL DEFAULT 0,
            last_synced_at      INTEGER,
            last_event_at       INTEGER,
            sync_progress       INTEGER DEFAULT 0,
            total_messages      INTEGER,
            access_lost_at      INTEGER,
            read_inbox_max_id   INTEGER,
            read_outbox_max_id  INTEGER
        );
        CREATE TABLE full_history_enrollment (
            dialog_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),

            updated_at INTEGER NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE messages (
            dialog_id       INTEGER NOT NULL,
            message_id      INTEGER NOT NULL,
            sent_at         INTEGER NOT NULL,
            text            TEXT,
            sender_id       INTEGER,
            sender_first_name TEXT,
            media_kind TEXT,
            media_payload TEXT,
            reply_to_msg_id INTEGER,
            reply_count     INTEGER NOT NULL DEFAULT 0,
            forum_topic_id  INTEGER,
            is_deleted      INTEGER NOT NULL DEFAULT 0,
            deleted_at      INTEGER,
            edit_date       INTEGER,
            out             INTEGER NOT NULL DEFAULT 0,
            is_service      INTEGER NOT NULL DEFAULT 0,
            post_author     TEXT,
            formatting_entities TEXT,
            rich_message TEXT,
            formatting_text TEXT,
            service_action TEXT,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID;

        CREATE TABLE dialogs (
            dialog_id               INTEGER PRIMARY KEY,
            name                    TEXT,
            type                    TEXT,
            archived                INTEGER NOT NULL DEFAULT 0,
            pinned                  INTEGER NOT NULL DEFAULT 0,
            members                 INTEGER,
            created                 INTEGER,
            last_message_at         INTEGER,
            top_message_id          INTEGER,
            snapshot_at             INTEGER,
            needs_refresh           INTEGER NOT NULL DEFAULT 0,
            unread_mentions_count   INTEGER NOT NULL DEFAULT 0,
            unread_reactions_count  INTEGER NOT NULL DEFAULT 0,
            draft_text              TEXT,
            username                TEXT,
            identity_observed_at    INTEGER,
            identity_complete       INTEGER NOT NULL DEFAULT 0,
            identity_source         TEXT
        );

        CREATE TABLE entities (
            id              INTEGER PRIMARY KEY,
            type            TEXT NOT NULL,
            name            TEXT,
            username        TEXT,
            name_normalized TEXT,
            updated_at      INTEGER NOT NULL
        );

        CREATE TABLE entity_details (
            entity_id   INTEGER PRIMARY KEY,
            detail_json TEXT NOT NULL,
            fetched_at  INTEGER NOT NULL
        );

        CREATE TABLE topic_metadata (
            observation_order INTEGER NOT NULL DEFAULT 0,
            dialog_id   INTEGER NOT NULL,
            topic_id    INTEGER NOT NULL,
            title       TEXT NOT NULL,
            top_message_id  INTEGER,
            is_general      INTEGER NOT NULL DEFAULT 0,
            is_deleted      INTEGER NOT NULL DEFAULT 0,
            inaccessible_error TEXT,
            inaccessible_at INTEGER,
            updated_at  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (dialog_id, topic_id)
        );

        CREATE TABLE message_versions (
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            version     INTEGER NOT NULL,
            old_text    TEXT,
            edit_date   INTEGER,
            PRIMARY KEY (dialog_id, message_id, version)
        ) WITHOUT ROWID;

        CREATE TABLE message_forwards (
            dialog_id           INTEGER NOT NULL,
            message_id          INTEGER NOT NULL,
            fwd_from_peer_id    INTEGER,
            fwd_from_name       TEXT,
            fwd_date            INTEGER,
            fwd_channel_post    INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID;

        CREATE TABLE trace_coverage_fragments (
            target_user_id INTEGER NOT NULL,
            dialog_id      INTEGER NOT NULL,
            topic_id       INTEGER NOT NULL DEFAULT 0,
            coverage_kind  TEXT NOT NULL,
            status         TEXT NOT NULL,
            fetched_at     INTEGER,
            checkpoint     TEXT,
            last_error     TEXT,
            next_retry_at  INTEGER,
            created_at     INTEGER NOT NULL,
            updated_at     INTEGER NOT NULL,
            PRIMARY KEY (target_user_id, dialog_id, topic_id, coverage_kind)
        ) WITHOUT ROWID;

        CREATE TABLE activity_dialog_state (
            dialog_id           INTEGER PRIMARY KEY,
            source              TEXT NOT NULL,
            last_activity_at    INTEGER,
            hot_cursor          INTEGER,
            hot_last_sync_at    INTEGER,
            hot_next_retry_at   INTEGER,
            hot_next_due_at     INTEGER,
            hot_empty_streak    INTEGER NOT NULL DEFAULT 0 CHECK (hot_empty_streak >= 0),
            hot_last_error      TEXT,
            cold_offset_id      INTEGER,
            cold_status         TEXT NOT NULL DEFAULT 'pending',
            cold_next_retry_at  INTEGER,
            cold_last_error     TEXT,
            created_at          INTEGER NOT NULL,
            updated_at          INTEGER NOT NULL
        ) WITHOUT ROWID;
        """
    )
    _install_message_observation_schema(conn)
    conn.commit()
    return conn


# Channel + linked-chat constants used across all scope-remap tests.
_CHANNEL_ID = -1001000000100
_LINKED_CHAT_ID = -1001000000200
_TARGET_USER_ID = 9999


def _seed_channel_with_linked_chat(conn: sqlite3.Connection) -> None:
    """Seed a broadcast channel + its linked discussion group as synced dialogs.

    The trace tests that consume this fixture call pure-SQL builders such as
    `build_evidence_query` and pass `linked_chat_map` directly —
    they do NOT invoke `resolve_linked_chat_id`, so no `entity_details` row or
    `dialogs.linked_chat_*` column needs to be populated here. The fixture's
    only job is to make the two peers exist as `dialogs`/`synced_dialogs` rows
    so SQL joins find them and `_trace_strategy_for_dialog` classifies them.

    Phase 54 (schema v24) made `dialogs.linked_chat_id` / `linked_chat_resolved_at`
    the authoritative cache and stripped `linked_chat_id` out of
    `entity_details.detail_json`. Do not re-introduce that seed here.
    """
    # NOTE: use the LOWERCASE type casing the live `dialogs` table actually stores
    # ('channel', 'supergroup') — NOT the capitalized values. A prior version of this
    # fixture seeded "Channel"/"Group", which masked a real case-sensitivity bug:
    # _trace_strategy_for_dialog matched capitalized "Channel" only, so live channels
    # (lowercase) classified as `unsupported` and the channel→linked-group scope
    # expansion never fired in production.
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type) VALUES (?, ?, ?)",
        (_CHANNEL_ID, "Test Channel", "channel"),
    )
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (_CHANNEL_ID,),
    )
    seed_full_history_enrollment(conn, _CHANNEL_ID, enabled=True)
    # Linked discussion group type so _trace_strategy_for_dialog returns author_search.
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type) VALUES (?, ?, ?)",
        (_LINKED_CHAT_ID, "Test Discussion Group", "supergroup"),
    )
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (_LINKED_CHAT_ID,),
    )
    seed_full_history_enrollment(conn, _LINKED_CHAT_ID, enabled=True)
    conn.commit()


def _insert_own_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    sender_id: int,
    sent_at: int = 1700000001,
) -> None:
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, out, is_deleted, is_service) "
        "VALUES (?, ?, ?, 'hello', ?, 1, 0, 0)",
        (dialog_id, message_id, sent_at, sender_id),
    )
    conn.commit()


# -------- (0) Strategy classifier case-insensitivity (regression) --------


def test_trace_strategy_for_dialog_is_case_insensitive() -> None:
    """Live `dialogs.type` is lowercase — the classifier must not require capitals.

    Regression: a broadcast channel stored as lowercase 'channel' was classified as
    `unsupported`, which disabled the channel→linked-discussion-group scope expansion
    (phase 53 D-06) for every real channel.
    """
    from mcp_telegram.daemon_account_trace import _trace_strategy_for_dialog

    s = _trace_strategy_for_dialog
    # lowercase (the casing the dialogs table actually stores)
    assert s("channel", status="synced") == "signature_only"
    assert s("supergroup", status="synced") == "author_search"
    assert s("group", status="synced") == "author_search"
    assert s("user", status="synced") == "dialog_scan"
    assert s("bot", status="synced") == "dialog_scan"
    # capitalized legacy values (entities table) still map identically
    assert s("Channel", status="synced") == "signature_only"
    assert s("Group", status="synced") == "author_search"
    assert s("User", status="synced") == "dialog_scan"
    # precedence guards unchanged
    assert s("channel", status="access_lost") == "access_lost"
    # genuinely unknown type still unsupported
    assert s("unknown", status="synced") == "unsupported"


# -------- (a) Enrollment --------


def test_linked_group_enrolled_in_activity_dialog_state() -> None:
    """(a) enroll_activity_dialog writes activity_dialog_state + synced_dialogs."""
    from mcp_telegram.activity_peer_sweep import enroll_activity_dialog

    conn = _make_trace_db()
    _seed_channel_with_linked_chat(conn)

    # The shared fixture pre-seeds the linked group as a fully 'synced' dialog
    # for the candidate/query tests. Sub-point (a) is about NET-NEW enrollment,
    # where enroll_activity_dialog is the first writer for this peer — so remove
    # the pre-seeded synced_dialogs row first. (enroll uses INSERT OR IGNORE and
    # deliberately never downgrades an existing 'synced'/'active' row to
    # 'own_only' — see enroll_activity_dialog docstring; the non-downgrade path
    # is asserted separately below.)
    conn.execute("DELETE FROM synced_dialogs WHERE dialog_id = ?", (_LINKED_CHAT_ID,))
    conn.commit()

    enroll_activity_dialog(conn, _LINKED_CHAT_ID, source="linked_chat")

    # activity_dialog_state row must exist
    row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT source FROM activity_dialog_state WHERE dialog_id = ?",
            (_LINKED_CHAT_ID,),
        ).fetchone(),
    )
    assert row is not None, "linked group not in activity_dialog_state"
    assert cast(tuple[object, ...], row)[0] == "linked_chat"

    # synced_dialogs must have own_only status (net-new enrollment)
    sd_row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT status FROM synced_dialogs WHERE dialog_id = ?",
            (_LINKED_CHAT_ID,),
        ).fetchone(),
    )
    assert sd_row is not None, "linked group not in synced_dialogs"
    assert cast(tuple[object, ...], sd_row)[0] == "own_only"

    # Non-downgrade guard: re-enrolling a peer already 'synced' must NOT
    # demote it to 'own_only' (coverage must never shrink).
    conn.execute(
        "UPDATE synced_dialogs SET status = 'synced' WHERE dialog_id = ?",
        (_LINKED_CHAT_ID,),
    )
    conn.commit()
    enroll_activity_dialog(conn, _LINKED_CHAT_ID, source="linked_chat")
    sd_row2 = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT status FROM synced_dialogs WHERE dialog_id = ?",
            (_LINKED_CHAT_ID,),
        ).fetchone(),
    )
    assert sd_row2 is not None
    assert cast(tuple[object, ...], sd_row2)[0] == "synced", "enrollment must not downgrade a synced dialog"


# -------- (b) Candidate set expansion --------


def test_trace_candidate_includes_linked_group_as_author_search() -> None:
    """(b) _trace_candidate_dialogs adds linked supergroup as author_search candidate."""
    from mcp_telegram.daemon_account_trace import (
        _trace_candidate_dialogs,
        _TraceCandidateBuildRequest,
    )

    conn = _make_trace_db()
    _seed_channel_with_linked_chat(conn)

    linked_chat_map = {_CHANNEL_ID: _LINKED_CHAT_ID}
    candidates = _trace_candidate_dialogs(
        _TraceCandidateBuildRequest(
            conn=conn,
            target_user_id=_TARGET_USER_ID,
            observed_rows=[],
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=[_CHANNEL_ID, _LINKED_CHAT_ID],
            linked_chat_map=linked_chat_map,
        )
    )

    strategies = {c["dialog_id"]: c["strategy"] for c in candidates}

    # The broadcast channel itself is still in the list (signature_only).
    assert _CHANNEL_ID in strategies, "channel not in candidates"
    assert strategies[_CHANNEL_ID] == "signature_only"

    # The linked discussion group must be added as author_search.
    assert _LINKED_CHAT_ID in strategies, "linked group not added to candidates"
    assert strategies[_LINKED_CHAT_ID] == "author_search", (
        f"expected author_search for linked group, got {strategies[_LINKED_CHAT_ID]!r}"
    )

    # Both candidates come from the resolved exact scope.
    origins = {c["dialog_id"]: c["origin"] for c in candidates}
    assert origins[_LINKED_CHAT_ID] == "exact_dialog"

    unscoped = _trace_candidate_dialogs(
        _TraceCandidateBuildRequest(
            conn=conn,
            target_user_id=_TARGET_USER_ID,
            observed_rows=[],
            linked_chat_map=linked_chat_map,
        )
    )
    assert any(c["dialog_id"] == _LINKED_CHAT_ID and c["strategy"] == "author_search" for c in unscoped)


# -------- (c) Query-side proof: evidence contains linked-chat messages --------


def test_trace_query_returns_messages_under_linked_chat_id() -> None:
    """(c) A channel-scoped trace with scope_dialog_ids=[channel, linked] returns
    messages stored under linked_chat_id — not just the channel's dialog_id.
    """
    from mcp_telegram.account_trace_sqlite import TraceMessageQueryRequest, build_evidence_query

    conn = _make_trace_db()
    _seed_channel_with_linked_chat(conn)

    # Message is stored under the LINKED CHAT, not the channel.
    _insert_own_message(conn, _LINKED_CHAT_ID, message_id=42, sender_id=_TARGET_USER_ID)

    scope_dialog_ids = [_CHANNEL_ID, _LINKED_CHAT_ID]
    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=_TARGET_USER_ID,
            self_id=_TARGET_USER_ID,
            limit=50,
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=scope_dialog_ids,
        )
    )

    rows = cast(list[dict[str, object]], conn.execute(sql, params).fetchall())
    message_ids = [cast(int, r["message_id"]) for r in rows]
    assert 42 in message_ids, (
        f"own-message stored under linked_chat_id not returned by channel-scoped trace; rows={message_ids}"
    )


# -------- (d) SQL uses IN(...) --------


def test_trace_query_uses_in_filter_for_scope_dialog_ids() -> None:
    """(d) When scope_dialog_ids is set, the built SQL contains 'IN' not '= :exact_dialog_id'."""
    from mcp_telegram.account_trace_sqlite import TraceMessageQueryRequest, build_evidence_query

    scope_dialog_ids = [_CHANNEL_ID, _LINKED_CHAT_ID]
    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=_TARGET_USER_ID,
            self_id=_TARGET_USER_ID,
            limit=50,
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=scope_dialog_ids,
        )
    )

    # SQL must use IN(...) parameterized form.
    assert "IN (" in sql, f"expected 'IN (' in SQL; got:\n{sql}"
    assert ":scope_0" in sql
    assert ":scope_1" in sql

    # Must NOT use the scalar filter when scope_dialog_ids is set.
    assert "= :exact_dialog_id" not in sql, (
        "scalar m.dialog_id = :exact_dialog_id must be absent when scope_dialog_ids is set"
    )

    # Both ids bound as named params.
    assert params["scope_0"] == _CHANNEL_ID
    assert params["scope_1"] == _LINKED_CHAT_ID


# -------- (e) Authorship is bounded (from_id predicate present) --------


def test_trace_query_authorship_predicate_unchanged() -> None:
    """(e) scope_dialog_ids does not widen authorship — target_user_id still filters sender."""
    from mcp_telegram.account_trace_sqlite import TraceMessageQueryRequest, build_evidence_query

    conn = _make_trace_db()
    _seed_channel_with_linked_chat(conn)

    # Insert an own-message and a foreign-sender message under the linked chat.
    _insert_own_message(conn, _LINKED_CHAT_ID, message_id=10, sender_id=_TARGET_USER_ID)
    conn.execute(
        "INSERT INTO messages "
        "(dialog_id, message_id, sent_at, text, sender_id, out, is_deleted, is_service) "
        "VALUES (?, ?, ?, 'other', ?, 0, 0, 0)",
        (_LINKED_CHAT_ID, 11, 1700000002, 12345),
    )
    conn.commit()

    scope_dialog_ids = [_CHANNEL_ID, _LINKED_CHAT_ID]
    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=_TARGET_USER_ID,
            self_id=_TARGET_USER_ID,
            limit=50,
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=scope_dialog_ids,
        )
    )

    rows = cast(list[dict[str, object]], conn.execute(sql, params).fetchall())
    returned_ids = {cast(int, r["message_id"]) for r in rows}

    # Own message (sender_id == _TARGET_USER_ID) must be present.
    assert 10 in returned_ids, "own message missing from result"
    # Foreign sender must be absent (authorship filter still applies).
    assert 11 not in returned_ids, "foreign-sender message returned — authorship widened unexpectedly"


# -------- (f) Pagination: second page carries scope_dialog_ids in token --------


def test_trace_navigation_token_carries_scope_dialog_ids() -> None:
    """(f) encode → decode round-trip preserves scope_dialog_ids without a live API call."""
    from mcp_telegram.pagination import (
        AccountTraceNavigationContext,
        AccountTraceNavigationRequest,
        decode_account_trace_navigation,
        encode_account_trace_navigation,
    )

    scope_dialog_ids = [_CHANNEL_ID, _LINKED_CHAT_ID]
    token = encode_account_trace_navigation(
        AccountTraceNavigationRequest(
            target_user_id=_TARGET_USER_ID,
            sent_at=1700000001,
            dialog_id=_LINKED_CHAT_ID,
            message_id=42,
            group_by="timeline",
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=scope_dialog_ids,
        )
    )

    # Decode — no live API call possible (pure token decode).
    decoded = decode_account_trace_navigation(
        token,
        AccountTraceNavigationContext(
            expected_target_user_id=_TARGET_USER_ID,
            expected_group_by="timeline",
            expected_exact_dialog_id=_CHANNEL_ID,
        ),
    )

    assert decoded.scope_dialog_ids == scope_dialog_ids, (
        f"scope_dialog_ids not preserved across encode/decode: {decoded.scope_dialog_ids!r}"
    )
    assert decoded.exact_dialog_id == _CHANNEL_ID

    # Feeding the decoded scope back into the query builder must produce IN(...).
    from mcp_telegram.account_trace_sqlite import TraceMessageQueryRequest, build_evidence_query

    conn = _make_trace_db()
    _seed_channel_with_linked_chat(conn)
    _insert_own_message(conn, _LINKED_CHAT_ID, message_id=43, sender_id=_TARGET_USER_ID)

    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=_TARGET_USER_ID,
            self_id=_TARGET_USER_ID,
            limit=50,
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=decoded.scope_dialog_ids,
        )
    )

    assert "IN (" in sql, "second-page query does not use IN(...) from token-carried scope"
    rows = cast(list[dict[str, object]], conn.execute(sql, params).fetchall())
    assert any(cast(int, r["message_id"]) == 43 for r in rows), (
        "second-page query misses linked-chat message — scope not restored from token"
    )


# -------- (g) No-discussion-group channel: scalar behavior unchanged --------


def test_trace_query_scalar_filter_when_no_scope_dialog_ids() -> None:
    """(g) When scope_dialog_ids is absent, the scalar m.dialog_id = :exact_dialog_id is used."""
    from mcp_telegram.account_trace_sqlite import TraceMessageQueryRequest, build_evidence_query

    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=_TARGET_USER_ID,
            self_id=_TARGET_USER_ID,
            limit=50,
            exact_dialog_id=_CHANNEL_ID,
            scope_dialog_ids=None,
        )
    )

    assert "= :exact_dialog_id" in sql, "scalar filter missing when scope_dialog_ids=None"
    assert "IN (" not in sql, "IN(...) filter must be absent when scope_dialog_ids=None"
    assert params["exact_dialog_id"] == _CHANNEL_ID


def test_trace_candidate_no_discussion_group_stays_signature_only() -> None:
    """(g) A channel with no linked_chat_map entry stays signature_only; no expansion."""
    from mcp_telegram.daemon_account_trace import (
        _trace_candidate_dialogs,
        _TraceCandidateBuildRequest,
    )

    conn = _make_trace_db()
    # Register a plain broadcast channel — no linked chat.
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type) VALUES (?, ?, ?)",
        (_CHANNEL_ID, "Bare Channel", "Channel"),
    )
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (_CHANNEL_ID,),
    )
    seed_full_history_enrollment(conn, _CHANNEL_ID, enabled=True)
    conn.commit()

    # Pass an EMPTY linked_chat_map (no discussion group resolved).
    candidates = _trace_candidate_dialogs(
        _TraceCandidateBuildRequest(
            conn=conn,
            target_user_id=_TARGET_USER_ID,
            observed_rows=[],
            exact_dialog_id=_CHANNEL_ID,
            linked_chat_map={},
        )
    )

    dialog_ids = {c["dialog_id"] for c in candidates}
    strategies = {c["dialog_id"]: c["strategy"] for c in candidates}

    assert _CHANNEL_ID in dialog_ids, "channel missing from candidates"
    assert strategies[_CHANNEL_ID] == "signature_only", (
        f"bare channel strategy should be signature_only, got {strategies[_CHANNEL_ID]!r}"
    )
    # No linked-chat candidate must appear.
    assert _LINKED_CHAT_ID not in dialog_ids, "linked group appeared in candidates despite no discussion group"


@pytest.mark.asyncio
async def test_telemetry_enqueue_preserves_foreign_transaction_without_committing() -> None:
    conn = _make_db_with_entities()
    conn.execute("INSERT INTO daemon_state(key,value) VALUES ('foreign', 'pending')")
    server = make_server(conn)
    sink = MagicMock()
    server.bind_runtime_observation_sink(cast(RuntimeObservationSink, sink))
    assert await server._record_telemetry({"event": {"tool_name": "Current"}}) == {"ok": True}
    sink.record.assert_called_once()
    assert conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM runtime_observations").fetchone()[0] == 0
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM daemon_state WHERE key='foreign'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_telemetry_enqueue_preserves_runtime_guard() -> None:
    conn = _make_db_with_entities()
    conn.commit()
    enable_runtime_writes(conn)
    server = make_server(conn)
    sink = MagicMock()
    server.bind_runtime_observation_sink(cast(RuntimeObservationSink, sink))
    assert await server._record_telemetry({"event": {"tool_name": "Current"}}) == {"ok": True}
    sink.record.assert_called_once()
    assert not conn.in_transaction
    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM runtime_observations").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,foreground", [("get_entity_info", True), ("list_messages", True), ("mark_dialog_for_sync", False)]
)
@pytest.mark.parametrize("disconnect", ["eof", "reset"])
async def test_client_eof_cancels_only_owned_foreground_work(method: str, foreground: bool, disconnect: str) -> None:
    server = make_server()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()
    committed: list[str] = []

    async def dispatch(req: dict) -> dict:
        started.set()
        try:
            await release.wait()
            committed.append(method)
            return {"ok": True}
        finally:
            finished.set()

    server._dispatch = dispatch  # type: ignore[method-assign]
    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps({"method": method}).encode() + b"\n")
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    task = asyncio.create_task(server.handle_client(reader, writer))
    await started.wait()
    if disconnect == "eof":
        reader.feed_eof()
    else:
        reader.set_exception(ConnectionResetError("client reset"))
    if foreground:
        await asyncio.wait_for(task, 0.5)
        assert committed == []
        writer.write.assert_not_called()
    else:
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 0.5)
        assert committed == [method]
        writer.write.assert_called()
    assert finished.is_set()


@pytest.mark.asyncio
async def test_client_prefetch_preserves_next_request() -> None:
    server = make_server()
    seen: list[int] = []

    async def dispatch(req: dict) -> dict:
        await asyncio.sleep(0)
        seen.append(req["sequence"])
        return {"ok": True}

    server._dispatch = dispatch  # type: ignore[method-assign]
    reader = asyncio.StreamReader()
    for sequence in (1, 2):
        reader.feed_data(json.dumps({"method": "get_me", "sequence": sequence}).encode() + b"\n")

    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    task = asyncio.create_task(server.handle_client(reader, writer))
    async with asyncio.timeout(0.5):
        while writer.write.call_count < 2:
            await asyncio.sleep(0)
    reader.feed_eof()
    await task
    assert seen == [1, 2]
    assert writer.write.call_count == 2


@pytest.mark.asyncio
async def test_client_eof_keeps_dispatched_raw_rpc_lease_and_prevents_followup() -> None:
    from mcp_telegram.telegram_rpc_consumers import RpcServiceClass
    from tests.test_telegram_rpc import (
        _call,
        _gate,
        _pending_owned_states,
        _RawFutureSender,
        _set_sender,
        _TestRequest,
        _wait_for,
    )

    server = make_server()
    gate = _gate()
    sender = _RawFutureSender()
    _set_sender(gate, sender)

    async def dispatch(req: dict) -> dict:
        await _call(gate, _TestRequest("first"))
        await _call(gate, _TestRequest("followup"))
        return {"ok": True}

    server._dispatch = dispatch  # type: ignore[method-assign]
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"method":"get_entity_info"}\n')
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    task = asyncio.create_task(server.handle_client(reader, writer))
    await _wait_for(lambda: sender.calls == 1)
    reader.feed_eof()
    await asyncio.wait_for(task, 0.5)
    raw_future = sender.futures[0]
    assert not raw_future.done()
    assert gate._admission_scheduler.active_depths()[RpcServiceClass.INTERACTIVE] == 1
    assert sender.calls == 1
    raw_future.set_result("late completion")
    await _wait_for(lambda: not _pending_owned_states(gate))
    await _wait_for(lambda: gate._admission_scheduler.active_depths() == dict.fromkeys(RpcServiceClass, 0))
    assert gate._admission_scheduler.active_depths() == dict.fromkeys(RpcServiceClass, 0)
    writer.write.assert_not_called()
    await gate.close_rpc_scheduler()


@pytest.mark.asyncio
async def test_directory_audit_fences_scope_change_and_overwrites_private_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = make_server()
    scope = TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 99)
    server.self_id = 42
    await server._publish_auth_scope(scope)
    entered = asyncio.Event()
    release = asyncio.Event()
    seen: list[DirectoryRequest | DirectoryRejectedRequest] = []

    async def read(req: DirectoryRequest | DirectoryRejectedRequest) -> dict[str, object]:
        seen.append(req)
        entered.set()
        await release.wait()
        return {"ok": True, "data": {"dialogs": []}}

    service = server._get_reading_service()
    monkeypatch.setattr(service, "list_dialogs", read)
    task = asyncio.create_task(server._list_dialogs({"navigation": "start", "verified_account_id": 7}))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await server._publish_auth_scope(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    release.set()
    result = await task
    assert seen[0].context.account_id == 42
    assert result["error"] == "account_unverified"
    assert "data" not in result


@pytest.mark.asyncio
async def test_sync_status_reports_local_account_and_selected_channel_delivery(tmp_path: Path) -> None:
    conn = _make_db(db_path=tmp_path / "sync.db")
    dialog_id = -1001234567890
    conn.execute("INSERT INTO dialogs (dialog_id, type) VALUES (?, ?)", (dialog_id, "channel"))
    server = make_server(conn)
    calls: list[int | None] = []

    def snapshot(channel_id: int | None) -> dict[str, object]:
        calls.append(channel_id)
        return {
            "observed_at_ms": 123000,
            "account": {"gap_state": "none_observed", "catch_up_state": "not_due", "reason": "not_due"},
            "channel": {
                "gap_state": "observed",
                "catch_up_state": "blocked",
                "reason": "eligibility",
                "eligible_in_seconds": 5.0,
            },
            "intake_queue_depth": 2,
            "pending_channels": 1,
        }

    server._message_delivery_snapshot = snapshot
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": dialog_id})
    assert calls == [1234567890]
    data = cast(dict[str, object], result["data"])
    assert data["message_delivery"] == {
        "observed_at_ms": 123000,
        "account": {
            "continuity": "no_gap_observed",
            "catch_up": {"scope": "account", "state": "not_due", "reason": "not_due"},
        },
        "channel": {
            "continuity": "gap_observed",
            "catch_up": {"scope": "channel", "state": "blocked", "reason": "eligibility", "eligible_in_seconds": 5.0},
        },
        "intake_queue_depth": 2,
        "pending_channels": 1,
    }
    assert "sync_status" not in data
    assert "synced" not in data


@pytest.mark.asyncio
async def test_sync_status_uses_unverified_real_gate_snapshot(wire: _WireHarness, tmp_path: Path) -> None:
    server = make_server(_make_db(db_path=tmp_path / "status.db"))
    server._message_delivery_snapshot = wire[0].message_delivery_snapshot
    server._conn.commit()
    result = await server._dispatch({"method": "get_sync_status", "dialog_id": 12345})
    data = cast(dict[str, object], result["data"])
    delivery = cast(dict[str, object], data["message_delivery"])
    assert delivery["account"] == {
        "continuity": "unknown",
        "catch_up": {"scope": "account", "state": "unknown", "reason": "owner_unavailable"},
    }
    assert "intake_queue_depth" not in delivery
    assert "pending_channels" not in delivery


@pytest.mark.asyncio
async def test_recent_activity_context_respects_window_topic_and_reply_identity(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    server = make_server(_register_sqlite_connection(sqlite3.connect(db_path)))
    now = int(time.time())
    rows = [
        (-42, 1, now - 4000, "old parent", 7, 0, None, None, 10),
        (-42, 2, now - 100, "own", None, 1, 1, None, 10),
        (-42, 3, now - 90, "reply", 8, 0, 2, None, 10),
        (-42, 4, now - 80, "other topic", 9, 0, None, None, 11),
        (-42, 5, now - 70, "foreign reply", 9, 0, 2, 123, 10),
        (-42, 6, now - 60, "unknown sender", None, 0, 2, None, 11),
        (-42, 7, now + 30, "late reply", 8, 0, 2, None, 10),
        (-42, 8, now - 50, "explicit same peer", 8, 0, 2, 42, 11),
        (43, 1, now - 100, "different chat", 9, 0, None, None, 10),
    ]
    server._conn.executemany(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,out,reply_to_msg_id,reply_to_peer_id,forum_topic_id) VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    server._conn.commit()
    request = {
        "method": "get_my_recent_activity",
        "dialog_kinds": ["all"],
        "since_hours": 1,
        "sent_before": datetime.fromtimestamp(now, UTC).isoformat(),
        "context": 1,
    }
    compact = await server._dispatch({k: v for k, v in request.items() if k != "context"})
    assert "context" not in cast(list[dict[str, object]], _activity_data(compact)["comments"])[0]
    assert cast(list[dict[str, object]], _activity_data(compact)["comments"])[0]["reply_count"] == 3
    server._conn.execute("UPDATE messages SET reply_count = 9 WHERE dialog_id = -42 AND message_id = 2")
    server._conn.commit()
    response = await server._dispatch(request)
    comment = cast(list[dict[str, object]], _activity_data(response)["comments"])[0]
    assert comment["reply_count"] == 9
    assert [(x["message_id"], x["relations"]) for x in cast(list[dict[str, object]], comment["context"])] == [
        (3, ["reply", "after"])
    ]
    assert cast(list[dict[str, object]], comment["context"])[0]["text"] == "reply"
    response = await server._dispatch({**request, "context": 0, "include_replies_outside_window": True})
    comment = cast(list[dict[str, object]], _activity_data(response)["comments"])[0]
    assert [(x["message_id"], x["relations"]) for x in cast(list[dict[str, object]], comment["context"])] == [
        (1, ["parent"]),
        (3, ["reply"]),
        (7, ["reply"]),
    ]
    assert cast(list[dict[str, object]], comment["context"])[0]["sender_id"] == 7
    assert comment["context_truncated"] is False


@pytest.mark.asyncio
async def test_recent_activity_context_limits_and_missing_parent(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    server = make_server(_register_sqlite_connection(sqlite3.connect(db_path)))
    now = int(time.time())
    server._conn.execute(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,out,reply_to_msg_id,forum_topic_id) VALUES (42, 1, ?, ?, 1, 9999, 10)",
        (now - 1000, "own"),
    )
    server._conn.executemany(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,out,forum_topic_id) VALUES (42, ?, ?, ?, 0, 11)",
        [(i, now - 1000 + i, "other topic") for i in range(2, 504)],
    )
    server._conn.execute(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,out,reply_to_msg_id,forum_topic_id) VALUES (42, 504, ?, ?, 0, 1, 11)",
        (now - 400, "dm reply"),
    )
    server._conn.commit()
    req = {
        "method": "get_my_recent_activity",
        "dialog_kinds": ["all"],
        "context": 1,
        "include_replies_outside_window": True,
    }
    response = await server._dispatch(req)
    comment = cast(list[dict[str, object]], _activity_data(response)["comments"])[0]
    assert comment["context_truncated"] is True
    assert _activity_data(response)["has_more_local_matches"] is False
    assert [(x["message_id"], x["available"]) for x in cast(list[dict[str, object]], comment["context"])] == [
        (9999, False),
        (504, True),
    ]
    assert cast(list[dict[str, object]], comment["context"])[0]["sent_at"] is None
    assert cast(list[dict[str, object]], comment["context"])[0]["out"] is None
    assert cast(list[dict[str, object]], comment["context"])[1]["sender_id"] == 42
    assert (await server._dispatch({**req, "context": 21}))["error"] == "invalid_context"
    assert (await server._dispatch({**req, "include_replies_outside_window": 1}))["error"] == "invalid_context"


@pytest.mark.asyncio
async def test_recent_activity_context_cap_marks_uninspected_blocks(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    server = make_server(_register_sqlite_connection(sqlite3.connect(db_path)))
    now = int(time.time())
    server._conn.executemany(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,out,reply_to_msg_id) VALUES (?,?,?,?,?,?,?)",
        [(42, 1, now - 100, "first", None, 1, None), (42, 2, now - 90, "second", None, 1, None)]
        + [(42, i, now - 80, "reply", 42, 0, 1) for i in range(3, 504)],
    )
    server._conn.commit()
    response = await server._dispatch({"method": "get_my_recent_activity", "dialog_kinds": ["all"], "context": 0})
    first, second = cast(list[dict[str, object]], _activity_data(response)["comments"])
    assert len(cast(list[dict[str, object]], first["context"])) == 500
    assert first["context_truncated"] is True
    assert second["context"] == [] and second["context_truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,foreground",
    [
        ("manage_draft", False),
        ("manage_scheduled_message", False),
        ("manage_folder", False),
        ("manage_contact_note", False),
        ("manage_contact", False),
        ("get_me", True),
    ],
)
async def test_native_routes_unix_disconnect(tmp_path: Path, method: str, foreground: bool) -> None:
    from mcp_telegram.telegram_demand import MissingTelegramDemandContextError

    server = make_server()
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    completed: list[str] = []

    async def handler(req: dict) -> dict:
        assert req["method"] == method
        if foreground:
            assert current_rpc_scope().source == TelegramRpcSource.MCP_INTERACTIVE
        else:
            with pytest.raises(MissingTelegramDemandContextError):
                current_rpc_scope()
        started.set()
        try:
            await release.wait()
            completed.append(method)
            return {"ok": True}
        finally:
            finished.set()

    setattr(server, f"_{method}", handler)
    socket_path = tmp_path / "daemon.sock"
    async with await asyncio.start_unix_server(server.handle_client, path=socket_path):
        _, writer = await asyncio.open_unix_connection(str(socket_path))
        writer.write(json.dumps({"method": method}).encode() + b"\n")
        await writer.drain()
        await asyncio.wait_for(started.wait(), 1)
        writer.close()
        await writer.wait_closed()
        if foreground:
            await asyncio.wait_for(finished.wait(), 1)
            assert completed == []
        else:
            assert not finished.is_set()
            release.set()
            await asyncio.wait_for(finished.wait(), 1)
            assert completed == [method]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,source",
    [("export_chat", TelegramRpcSource.CHAT_EXPORT), ("logout_account", TelegramRpcSource.OPERATOR_LOGOUT)],
)
async def test_native_routes_special_dispatch_rpc_source(method: str, source: TelegramRpcSource) -> None:
    server = make_server()

    async def handler(req: dict) -> dict:
        assert current_rpc_scope().source == source
        return {"ok": True}

    setattr(server, f"_{method}", handler)
    assert await server._dispatch({"method": method}) == {"ok": True}
