"""Regression tests for canonical local dialog resolution."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from mcp_telegram.daemon_api import ResolvedDialogId, _ResolverEntityCache
from mcp_telegram.dialog_directory_coverage import DialogDirectoryCoverage
from mcp_telegram.dialog_selector import required_dialog_selector
from test_daemon_api import _make_db_with_dialogs, _seed_dialog_row, _TestClient, make_server


@pytest.mark.asyncio
async def test_entity_username_collision_returns_local_candidates() -> None:
    conn = _make_db_with_dialogs()
    conn.executemany(
        "INSERT INTO entities (id,type,name,username,updated_at) VALUES (?,?,?,?,?)",
        [(11, "User", "First", "Shared", 1), (12, "User", "Second", "shared", 1)],
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("lookup must stay local"))
    server = make_server(conn, client)

    for query in ("@SHARED", "https://t.me/shared"):
        response = await server._resolve_entity({"query": query})
        assert response["data"]["result"] == "candidates"
        assert [(match["entity_id"], match["display_name"]) for match in response["data"]["matches"]] == [
            (11, "First"),
            (12, "Second"),
        ]
    assert _ResolverEntityCache(conn).get_by_username("shared") is None
    client.get_entity.assert_not_awaited()

    conn.execute("DELETE FROM entities WHERE id = 12")
    conn.commit()
    assert (await server._resolve_entity({"query": "@SHARED"}))["data"] == {
        "result": "resolved",
        "entity_id": 11,
        "display_name": "First",
    }
    assert _ResolverEntityCache(conn).get_by_username("shared") == (11, "First")


def test_resolved_dialog_id_survives_dataclass_asdict() -> None:
    coverage = DialogDirectoryCoverage("complete", 7, 1_700_000_000, 1, "complete", True, True)
    resolved = ResolvedDialogId(9004, coverage)

    @dataclasses.dataclass
    class Fragment:
        dialog_id: int

    copied = dataclasses.asdict(Fragment(resolved))

    assert copied["dialog_id"] == 9004
    assert isinstance(copied["dialog_id"], ResolvedDialogId)
    assert copied["dialog_id"].coverage == coverage


@pytest.mark.asyncio
async def test_bare_name_miss_never_enumerates_telegram_or_entity_cache_only() -> None:
    conn = _make_db_with_dialogs()
    conn.execute(
        "INSERT INTO entities (id,type,name,name_normalized,updated_at) VALUES (?,?,?,?,?)",
        (9001, "User", "Entity Only", "entity only", 1_700_000_000),
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("bare natural names must stay local"))
    client.iter_dialogs = MagicMock(side_effect=AssertionError("bare natural names must not enumerate dialogs"))

    result = await make_server(conn, client)._resolve_dialog_id(required_dialog_selector(dialog="Entity Only"))

    assert isinstance(result, dict)
    assert result["error"] == "dialog_directory_incomplete"
    client.get_entity.assert_not_awaited()
    client.iter_dialogs.assert_not_called()


@pytest.mark.asyncio
async def test_material_canonical_identity_does_not_fill_name_from_entity_cache() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 9002)
    conn.execute("UPDATE dialogs SET name=NULL WHERE dialog_id=9002")
    conn.execute("UPDATE dialogs SET identity_complete=0,identity_observed_at=NULL WHERE dialog_id=9002")
    conn.execute(
        "INSERT INTO entities (id,type,name,name_normalized,updated_at) VALUES (?,?,?,?,?)",
        (9002, "User", "Cached Name", "cached name", 1),
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("cache enrichment must stay local"))
    result = await make_server(conn, client)._resolve_dialog_id(required_dialog_selector(dialog="Cached Name"))

    assert isinstance(result, dict)
    assert result["error"] == "dialog_directory_incomplete"
    client.get_entity.assert_not_awaited()


@pytest.mark.asyncio
async def test_complete_canonical_absence_defeats_stale_entity_name() -> None:
    conn = _make_db_with_dialogs()
    _seed_dialog_row(conn, 9003)
    conn.execute("UPDATE dialogs SET name=NULL WHERE dialog_id=9003")
    conn.execute("UPDATE dialogs SET identity_complete=1,identity_observed_at=1700000000 WHERE dialog_id=9003")
    conn.execute(
        "INSERT INTO entities (id,type,name,name_normalized,updated_at) VALUES (?,?,?,?,?)",
        (9003, "User", "Removed Name", "removed name", 1),
    )
    conn.commit()
    client = _TestClient()
    client.get_entity = AsyncMock(side_effect=AssertionError("bare natural names must stay local"))
    result = await make_server(conn, client)._resolve_dialog_id(required_dialog_selector(dialog="Removed Name"))

    assert isinstance(result, dict)
    assert result["error"] == "dialog_directory_incomplete"
    client.get_entity.assert_not_awaited()


@pytest.mark.asyncio
async def test_selector_reader_survives_cancellation_and_rechecks_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    server = make_server(conn)
    server.self_id = 10
    started, release = threading.Event(), threading.Event()
    original = server._read_selector_snapshot

    def blocked(
        read: Callable[[sqlite3.Connection, int | None], int | dict], account_id: int | None, verify_account: bool
    ) -> int | dict:

        if not started.is_set():
            started.set()
            assert release.wait(10)
        return original(read, account_id, verify_account)

    monkeypatch.setattr(server, "_read_selector_snapshot", blocked)
    selector = required_dialog_selector(exact_id=1)
    first = asyncio.create_task(server._resolve_dialog_id(selector))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert server._selector_read_tasks
        result = await asyncio.wait_for(server._resolve_dialog_id(selector), 5)
        assert result == 1
        release.set()
        await server.shutdown()
    finally:
        release.set()
        conn.close()


@pytest.mark.asyncio
async def test_selector_uses_one_snapshot_for_coverage_and_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    import mcp_telegram.daemon_api as daemon_api
    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "INSERT INTO dialogs(dialog_id,name,type,identity_complete,identity_observed_at) VALUES (7,'Before','user',1,100)"
    )
    conn.commit()
    server = make_server(conn)
    original = daemon_api.read_dialog_directory_coverage
    changed = False

    def change_after_coverage(reader: sqlite3.Connection) -> DialogDirectoryCoverage:
        nonlocal changed
        coverage = original(reader)
        if not changed:
            changed = True
            from contextlib import closing

            with closing(sqlite3.connect(path)) as writer:
                writer.execute("UPDATE dialogs SET name='After' WHERE dialog_id=7")
                writer.commit()
        return coverage

    monkeypatch.setattr(daemon_api, "read_dialog_directory_coverage", change_after_coverage)
    try:
        result = await server._resolve_dialog_id(required_dialog_selector(dialog="Before"))
        assert result == 7
        assert conn.execute("SELECT name FROM dialogs WHERE dialog_id=7").fetchone()[0] == "After"
        await server.shutdown()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_selector_rejects_account_change_while_reader_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    server = make_server(conn)
    server.self_id = 10
    started, release = threading.Event(), threading.Event()
    original = server._read_selector_snapshot

    def blocked(
        read: Callable[[sqlite3.Connection, int | None], int | dict], account_id: int | None, verify_account: bool
    ) -> int | dict:

        started.set()
        assert release.wait(10)
        return original(read, account_id, verify_account)

    monkeypatch.setattr(server, "_read_selector_snapshot", blocked)
    request = asyncio.create_task(server._resolve_dialog_id(required_dialog_selector(exact_id=1)))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        server.self_id = 11
        release.set()
        result = await request
        assert isinstance(result, dict) and result["error"] == "account_unverified"
        await server.shutdown()
    finally:
        release.set()
        conn.close()


@pytest.mark.asyncio
async def test_entity_reader_cancellation_responsiveness_and_account_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO entities (id,type,name,updated_at) VALUES (7,'User','Alice',1)")
    conn.commit()
    server = make_server(conn)
    server.self_id = 10
    started, release = threading.Event(), threading.Event()
    original = server._resolve_entity_from_conn

    def blocked(query: str, reader: sqlite3.Connection) -> dict:
        if query == "Alice":
            started.set()
            assert release.wait(10)
        return original(query, reader)

    monkeypatch.setattr(server, "_resolve_entity_from_conn", blocked)
    first = asyncio.create_task(server._dispatch({"method": "resolve_entity", "query": "Alice"}))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert server._selector_read_tasks
        second = await asyncio.wait_for(server._dispatch({"method": "resolve_entity", "query": "Nobody"}), 5)
        data = second["data"]
        assert isinstance(data, dict)
        assert data["result"] == "not_found"
        assert "directory_coverage" in data
        release.set()
        await server.shutdown()
    finally:
        release.set()
        conn.close()


@pytest.mark.asyncio
async def test_entity_reader_rejects_account_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    server = make_server(conn)
    server.self_id = 10
    started, release = threading.Event(), threading.Event()
    original = server._resolve_entity_from_conn

    def blocked(query: str, reader: sqlite3.Connection) -> dict:
        started.set()
        assert release.wait(10)
        return original(query, reader)

    monkeypatch.setattr(server, "_resolve_entity_from_conn", blocked)
    request = asyncio.create_task(server._dispatch({"method": "resolve_entity", "query": "Alice"}))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        server.self_id = 11
        release.set()
        result = await request
        assert result["error"] == "account_unverified"
        await server.shutdown()
    finally:
        release.set()
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("account_changes", [False, True])
async def test_entity_info_miss_reads_coverage_off_loop_with_account_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account_changes: bool
) -> None:
    import asyncio
    import threading

    from mcp_telegram.sync_db import ensure_sync_schema

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    server = make_server(conn)
    server.self_id = 10
    service = MagicMock()
    service.get_entity_info = AsyncMock(return_value={"ok": False, "error": "entity_not_observed"})
    monkeypatch.setattr(server, "_get_entity_info_service", lambda: service)
    started, release = threading.Event(), threading.Event()
    original = server._entity_miss_coverage

    def blocked(reader: sqlite3.Connection) -> dict[str, object]:
        started.set()
        assert release.wait(10)
        return original(reader)

    monkeypatch.setattr(server, "_entity_miss_coverage", blocked)
    request = asyncio.create_task(server._dispatch({"method": "get_entity_info", "entity_id": 42}))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert await asyncio.wait_for(server._resolve_dialog_id(required_dialog_selector(exact_id=1)), 5) == 1
        if account_changes:
            server.self_id = 11
        release.set()
        result = await request
        if account_changes:
            assert result["error"] == "account_unverified"
            assert "directory_coverage" not in result
        else:
            assert result["error"] == "entity_not_observed"
            assert "directory_coverage" in result
        await server.shutdown()
    finally:
        release.set()
        conn.close()
