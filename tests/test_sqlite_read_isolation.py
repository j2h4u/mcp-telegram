"""File-backed inbox/activity projections leave the daemon writer and loop free."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine, Iterator, Mapping
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

from mcp_telegram import daemon_activity_stats, daemon_api
from mcp_telegram.daemon_api import DaemonAPIServer
from mcp_telegram.reading import service as reading_service
from mcp_telegram.runtime_observations import RuntimeObservationSink
from test_daemon_api import _make_db_with_activity, _seed_unread_dialog, _seed_unread_state, make_server


class _TimingSink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def record(self, **kwargs: object) -> None:
        self.events.append(kwargs)


@pytest.fixture
def archive(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection, Path]]:
    source = _make_db_with_activity()
    now = int(time.time())
    for dialog_id, kind, members in ((101, "user", None), (-102, "supergroup", 20), (-103, "channel", None)):
        _seed_unread_state(source, dialog_id, 0, entity_type=kind)
        _seed_unread_dialog(source, dialog_id, name=f"Peer {dialog_id}", type_=kind, members=members)
        source.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at,text,sender_id,out,is_service,is_deleted) "
            "VALUES (?,?,?,?,?,?,0,0)",
            [(dialog_id, 1, now - 30, "incoming", dialog_id, 0), (dialog_id, 2, now - 20, "own", 999, 1)],
        )
    _seed_unread_state(source, 104, None, entity_type="user")
    _seed_unread_dialog(source, 104, name="Pending", type_="user")
    source.execute("UPDATE activity_sync_state SET value='1' WHERE key='backfill_complete'")
    source.commit()
    path = tmp_path / "sync.db"
    writer = sqlite3.connect(path)
    source.backup(writer)
    writer.execute("PRAGMA journal_mode=WAL")
    try:
        yield source, writer, path
    finally:
        source.close()
        writer.close()


def _operation(
    server: DaemonAPIServer, method: str
) -> Callable[[dict[str, object]], Coroutine[None, None, Mapping[str, object]]]:
    if method == "get_inbox":
        return server._list_unread_messages
    return server._get_activity_stats_service().get_my_recent_activity


def _projection_target(method: str) -> tuple[ModuleType, type, str]:
    if method == "get_inbox":
        return reading_service, reading_service.ReadingService, "_list_unread_messages_sync"
    return daemon_activity_stats, daemon_activity_stats.DaemonActivityStatsService, "_recent_activity_sync"


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("get_inbox", {"limit": 1, "dialogs_per_page": 1}),
        ("get_inbox", {"page": 2, "dialogs_per_page": 1}),
        ("get_inbox", {"include_dialog_types": ["channel"]}),
        ("get_inbox", {"include_dialog_types": ["user"], "since_utc": "2000-01-01T00:00:00Z"}),
        ("get_my_recent_activity", {"limit": 1}),
        ("get_my_recent_activity", {"dialog_kinds": ["all"]}),
        ("get_my_recent_activity", {"dialog_kinds": ["user"], "text_query": "own"}),
    ],
)
async def test_file_read_matches_memory_without_writer_connection(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], method: str, arguments: dict
) -> None:
    source, writer, _path = archive
    expected = await _operation(make_server(source), method)(arguments)
    operation = _operation(make_server(writer), method)
    writer.close()
    assert await operation(arguments) == expected


@pytest.mark.parametrize("method", ["get_inbox", "get_my_recent_activity"])
async def test_memory_projection_does_not_spawn_reader(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, _writer, _path = archive

    async def unexpected_reader(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("in-memory projection must stay on its connection")

    monkeypatch.setattr(asyncio, "to_thread", unexpected_reader)
    result = await _operation(make_server(source), method)({})
    assert result["ok"] is True


@pytest.mark.parametrize("method", ["get_inbox", "get_my_recent_activity"])
async def test_reader_failure_closes_readonly_snapshot(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source, writer, _path = archive
    _module, service_type, projection_name = _projection_target(method)
    readers: list[sqlite3.Connection] = []

    def fail_projection(conn: sqlite3.Connection, _request: object) -> dict:
        readers.append(conn)
        assert conn.in_transaction
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM messages")
        raise RuntimeError("projection failed")

    monkeypatch.setattr(service_type, projection_name, staticmethod(fail_projection))
    with pytest.raises(RuntimeError, match="projection failed"):
        await _operation(make_server(writer), method)({})
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = readers[0].in_transaction


@pytest.mark.parametrize("method", ["get_inbox", "get_my_recent_activity"])
async def test_projection_uses_one_snapshot_while_daemon_writes(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, writer, _path = archive
    expected = await _operation(make_server(source), method)({})
    server = make_server(writer)
    _module, service_type, projection_name = _projection_target(method)
    inbox_projection = server._get_reading_service()._list_unread_messages_sync
    activity_projection = server._get_activity_stats_service()._recent_activity_sync
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def project_snapshot(conn: sqlite3.Connection, request: object) -> Mapping[str, object]:
        conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        if isinstance(request, daemon_activity_stats._RecentActivityRequest):
            return activity_projection(conn, request)
        assert isinstance(request, reading_service.InboxRequest)
        return inbox_projection(conn, request)

    monkeypatch.setattr(service_type, projection_name, staticmethod(project_snapshot))
    task = asyncio.create_task(_operation(server, method)({}))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        writer.execute("UPDATE messages SET text='concurrent change'")
        writer.commit()
        release.set()
        assert await task == expected
    finally:
        release.set()
        if not task.done():
            await task


@pytest.mark.parametrize("method", ["get_inbox", "get_my_recent_activity"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_slow_reader_keeps_loop_responsive_and_closes_after_cancellation(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path],
    method: str,
    cancel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _source, writer, path = archive
    module, service_type, projection_name = _projection_target(method)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    closed = threading.Event()
    loop_thread = threading.get_ident()

    class TrackedConnection(sqlite3.Connection):
        def close(self) -> None:
            super().close()
            closed.set()

    def reader(db_path: Path) -> sqlite3.Connection:
        assert db_path == path
        assert threading.get_ident() != loop_thread
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, factory=TrackedConnection)

    def slow_projection(conn: sqlite3.Connection, _request: object) -> dict:
        assert conn.in_transaction
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        return {"ok": True}

    monkeypatch.setattr(module, "open_sync_db_reader", reader)
    monkeypatch.setattr(service_type, projection_name, staticmethod(slow_projection))
    task = asyncio.create_task(_operation(make_server(writer), method)({}))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0)
        assert not task.done()
        assert not closed.is_set()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.set()
        if not cancel:
            assert await task == {"ok": True}
        assert await asyncio.to_thread(closed.wait, 2)
    finally:
        release.set()
        if not task.done():
            await task


def test_activity_peer_discovery_searches_recent_own_index(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path],
) -> None:
    _source, writer, _path = archive
    writer.execute(
        "CREATE INDEX idx_messages_own_activity_sent ON messages(sent_at DESC,dialog_id DESC,message_id DESC) "
        "WHERE out=1 AND is_service=0 AND is_deleted=0"
    )
    writer.execute(
        "CREATE INDEX idx_messages_dialog_summary ON messages(dialog_id,is_deleted,is_service,out,message_id)"
    )
    plans: list[str] = []

    def collect_plan(statement: str) -> None:
        if statement.startswith("SELECT DISTINCT m.dialog_id"):
            rows = cast(list[tuple[int, int, int, str]], writer.execute("EXPLAIN QUERY PLAN " + statement).fetchall())
            plans.extend(row[3] for row in rows)

    writer.set_trace_callback(collect_plan)
    try:
        ids = daemon_activity_stats._matching_activity_dialog_ids(
            writer,
            "m.out=1 AND m.is_service=0 AND m.is_deleted=0 AND m.sent_at>=?",
            [int(time.time()) - 3600],
        )
    finally:
        writer.set_trace_callback(None)
    assert set(ids) == {101, -102, -103}
    # Newer SQLite reports the same search as USING COVERING INDEX.
    assert any(plan.startswith("SEARCH m") and "idx_messages_own_activity_sent (sent_at>?)" in plan for plan in plans)
    assert not any("SCAN m" in plan for plan in plans)


@pytest.mark.asyncio
async def test_inbox_persists_worker_boundaries_and_final_projection(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path],
) -> None:
    import json

    from mcp_telegram.runtime_observations import MAX_PAYLOAD_BYTES

    _source, writer, _path = archive
    server = make_server(writer)
    sink = _TimingSink()
    server._runtime_observation_sink = cast(RuntimeObservationSink, sink)
    response, _, _ = await server._handle_client_line(
        json.dumps({"method": "get_inbox", "preview_chars": 32, "request_id": "dbab88a7"}).encode(), "", None
    )
    assert response["ok"] is True
    assert len(sink.events) == 1
    observation = sink.events[0]
    payload = cast(dict[str, object], observation["payload"])
    assert observation["kind"] == "daemon.request_timing"
    assert payload["route_attempted"] == "local_inbox"
    assert payload["served_source"] == "local"
    assert payload["request_id"] == "dbab88a7"
    assert payload["measured_required_phase_count"] == payload["required_phase_count"] == 2
    assert cast(float, payload["response_shape_ms"]) >= 0
    nested = cast(dict[str, dict[str, float]], payload["nested_phases"])["local_projection"]
    assert set(nested) == {
        "executor_queue_ms",
        "reader_open_ms",
        "dialog_selection_ms",
        "message_projection_ms",
        "pending_read_positions_ms",
    }
    assert all(value >= 0 for value in nested.values())
    assert sum(nested.values()) <= cast(float, payload["local_projection_ms"])
    assert len(json.dumps(payload, separators=(",", ":")).encode()) <= MAX_PAYLOAD_BYTES


async def test_list_dialogs_records_reader_and_projection_phases(tmp_path: Path) -> None:
    from mcp_telegram.request_timing import timing_context
    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = sqlite3.connect(path)
    writer.execute("INSERT INTO dialogs(dialog_id,type) VALUES (101,'user')")
    writer.commit()
    service = make_server(writer)._get_reading_service()
    with timing_context("a" * 32) as timing:
        assert timing is not None
        result = await service.list_dialogs(
            service.directory_request({}, account_id=None, folder_snapshot_stale_after_seconds=900)
        )
        assert result["ok"] is True
        phases = cast(dict[str, dict[str, float]], timing.payload()["nested_phases"])["local_projection"]
        assert set(phases) == {"executor_queue_ms", "reader_open_ms", "dialog_selection_ms", "message_projection_ms"}
        assert all(value >= 0 for value in phases.values())
        assert sum(phases.values()) <= cast(float, timing.payload()["local_projection_ms"])
    writer.close()


async def test_cancelled_list_dialogs_exposes_started_projection_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_telegram.request_timing import timing_context
    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = sqlite3.connect(path)
    service = make_server(writer)._get_reading_service()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = reading_service.read_dialog_directory_coverage
    original_reader = service._list_dialogs_from_reader

    def reader(path: Path, req: reading_service.DirectoryRequest | reading_service.DirectoryRejectedRequest) -> dict:
        try:
            return original_reader(path, req)
        finally:
            finished.set()

    def blocked(conn: sqlite3.Connection) -> object:
        entered.set()
        assert release.wait(5)
        return original(conn)

    monkeypatch.setattr(reading_service, "read_dialog_directory_coverage", blocked)
    monkeypatch.setattr(service, "_list_dialogs_from_reader", reader)
    try:
        with timing_context("b" * 32) as timing:
            assert timing is not None
            task = asyncio.create_task(
                service.list_dialogs(
                    service.directory_request({}, account_id=None, folder_snapshot_stale_after_seconds=900)
                )
            )
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            phases = cast(dict[str, dict[str, float]], timing.payload()["nested_phases"])["local_projection"]
            assert set(phases) == {"executor_queue_ms", "reader_open_ms", "dialog_selection_ms"}
            assert phases["dialog_selection_ms"] == 0
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_inbox_worker_failure_or_cancellation_persists_partial_timing(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from mcp_telegram.request_timing import current_timing

    _source, writer, _path = archive
    server = make_server(writer)
    sink = _TimingSink()
    server._runtime_observation_sink = cast(RuntimeObservationSink, sink)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def fail_projection(_conn: sqlite3.Connection, _req: object) -> dict:
        assert current_timing() is not None
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=5)
            raise ValueError("controlled projection failure")
        finally:
            finished.set()

    monkeypatch.setattr(reading_service.ReadingService, "_list_unread_messages_sync", staticmethod(fail_projection))
    task = asyncio.create_task(
        server._handle_client_line(json.dumps({"method": "get_inbox", "preview_chars": 32}).encode(), "", None)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            response, _, _ = await task
            assert response["ok"] is False
        assert len(sink.events) == 1
        observation = sink.events[0]
        assert observation["outcome"] == ("cancelled" if cancel else "tool_error")
        payload = cast(dict[str, object], observation["payload"])
        assert payload["measured_required_phase_count"] == 1 < cast(int, payload["required_phase_count"]) == 2
        assert payload["response_shape_ms"] is None
        assert payload["unattributed_ms"] is None
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        if not task.done():
            await task


@pytest.mark.asyncio
async def test_inbox_executor_wait_uses_submission_time_and_propagates_context(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path],
) -> None:
    from mcp_telegram.request_timing import timing_context

    _source, writer, path = archive
    service = make_server(writer)._get_reading_service()
    with timing_context("1" * 32) as timing:
        assert timing is not None
        request = service.decode_inbox({})
        assert isinstance(request, reading_service.InboxRequest)
        await asyncio.to_thread(service._list_unread_messages_from_reader, path, request, time.monotonic() - 1)
        queue_ms = timing.nested_phases["local_projection"]["executor_queue"]
        assert queue_ms >= 1000
        assert timing._active_phases == []


@pytest.fixture
def draft_archive(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    from mcp_telegram.config import DraftRecoveryConfig
    from mcp_telegram.drafts.sqlite_projection import SQLiteDraftProjection
    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = sqlite3.connect(path)
    SQLiteDraftProjection(writer, DraftRecoveryConfig()).bind_account(42)
    try:
        yield writer
    finally:
        writer.close()


class _CoverageHolds:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = [threading.Event() for _ in range(4)]
        self.releases = [threading.Event() for _ in range(4)]
        self.calls = 0
        self.lock = threading.Lock()
        self.original = daemon_api.read_dialog_directory_coverage
        monkeypatch.setattr(daemon_api, "read_dialog_directory_coverage", self.read)

    def read(self, conn: sqlite3.Connection) -> object:
        with self.lock:
            index = self.calls
            self.calls += 1
        assert index < 4
        self.entered[index].set()
        assert self.releases[index].wait(10)
        return self.original(conn)


def _observe_waiting_reader(server: DaemonAPIServer, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    waiting = asyncio.Event()
    acquire = server._selector_read_slots.acquire

    async def observed_acquire() -> bool:
        if server._selector_read_slots.locked():
            waiting.set()
        return await acquire()

    monkeypatch.setattr(server._selector_read_slots, "acquire", observed_acquire)
    return waiting


async def _exact_request(server: DaemonAPIServer, method: str) -> dict:
    response, _, _ = await server._handle_client_line(
        json.dumps({"method": method, "dialog_id": 101}).encode(), "", None
    )
    return response


async def test_exact_selector_admission_and_cancellation(
    draft_archive: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server(draft_archive)
    server.self_id = 42
    sink = _TimingSink()
    server._runtime_observation_sink = cast(RuntimeObservationSink, sink)
    holds = _CoverageHolds(monkeypatch)
    waiting = _observe_waiting_reader(server, monkeypatch)

    tasks: list[asyncio.Task[dict]] = []
    try:
        for index in range(3):
            tasks.append(asyncio.create_task(_exact_request(server, "list_messages")))
            assert await asyncio.to_thread(holds.entered[index].wait, 3)
        draft = await asyncio.wait_for(_exact_request(server, "get_draft"), 3)
        assert draft["ok"] is True, draft
        tasks.append(asyncio.create_task(_exact_request(server, "list_messages")))
        assert await asyncio.to_thread(holds.entered[3].wait, 3)

        queued = asyncio.create_task(_exact_request(server, "list_messages"))
        tasks.append(queued)
        await asyncio.wait_for(waiting.wait(), 3)
        assert not queued.done()
        assert (await asyncio.wait_for(_exact_request(server, "get_account_protection"), 3))["ok"] is True
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        queued_timing = cast(dict[str, object], cast(dict[str, object], sink.events[-1]["payload"])["selector"])
        assert queued_timing["active_stage"] == "slot_wait"
        assert queued_timing["cancelled"] is True

        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        waiting.clear()
        next_draft = asyncio.create_task(_exact_request(server, "get_draft"))
        tasks.append(next_draft)
        await asyncio.wait_for(waiting.wait(), 3)
        assert not next_draft.done()
        holds.releases[0].set()
        assert (await asyncio.wait_for(next_draft, 3))["ok"] is True
        assert holds.calls == 4
    finally:
        for event in holds.releases:
            event.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*server._selector_read_tasks, return_exceptions=True)


async def test_cancelled_selector_observation_is_frozen_after_worker_finishes(
    archive: tuple[sqlite3.Connection, sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _source, writer, _path = archive
    server = make_server(writer)
    sink = _TimingSink()
    server._runtime_observation_sink = cast(RuntimeObservationSink, sink)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = daemon_api.read_dialog_directory_coverage

    def blocked_coverage(conn: sqlite3.Connection) -> object:
        entered.set()
        try:
            assert release.wait(10)
            return original(conn)
        finally:
            finished.set()

    monkeypatch.setattr(daemon_api, "read_dialog_directory_coverage", blocked_coverage)
    task = asyncio.create_task(server._handle_client_line(b'{"method":"list_messages","dialog_id":101}', "", None))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(sink.events) == 1
        snapshot = copy.deepcopy(sink.events[0])
        selector = cast(dict[str, object], cast(dict[str, object], snapshot["payload"])["selector"])
        assert selector["active_stage"] == "dialog_selection"
        assert selector["cancelled"] is True
        release.set()
        assert await asyncio.to_thread(finished.wait, 3)
        await asyncio.gather(*server._selector_read_tasks)
        assert sink.events[0] == snapshot
    finally:
        release.set()
        if not task.done():
            await task
