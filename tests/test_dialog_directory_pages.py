"""Bounded local dialog directory traversal and signed cursors."""

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import cast

import pytest

from mcp_telegram.dialog_identity_contracts import DialogIdentity
from mcp_telegram.pagination import (
    DialogDirectoryNavigationToken,
    _encode_payload,
    decode_dialog_directory_navigation,
    encode_dialog_directory_navigation,
)
from mcp_telegram.reading import service as reading_service
from mcp_telegram.reading.sqlite_projection import _DIALOG_DIRECTORY_PAGE_SQL, _UNREAD_SUMMARY_SQL
from mcp_telegram.sync_db import _apply_migrations
from tests.test_daemon_api import make_server


async def _read_directory(reader: reading_service.ReadingService, req: Mapping[str, object]) -> dict:
    account = req["verified_account_id"]
    assert isinstance(account, int)
    request = {key: value for key, value in req.items() if key != "verified_account_id"}
    return await reader.list_dialogs(
        reader.directory_request(request, account_id=account, folder_snapshot_stale_after_seconds=900)
    )


def _directory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _apply_migrations(conn)
    conn.row_factory = sqlite3.Row
    return conn


def test_directory_navigation_signed_and_negative_anchor() -> None:
    token = DialogDirectoryNavigationToken(7, "a" * 64, -20, 50)
    encoded = encode_dialog_directory_navigation(token)
    assert decode_dialog_directory_navigation(encoded) == token
    zero = DialogDirectoryNavigationToken(7, "a" * 64, 0, 0)
    assert decode_dialog_directory_navigation(encode_dialog_directory_navigation(zero)) == zero
    with pytest.raises(ValueError):
        decode_dialog_directory_navigation(encoded + "x")
    with pytest.raises(ValueError):
        encode_dialog_directory_navigation(DialogDirectoryNavigationToken(7, "a" * 64, True, 1))
    payload = {
        "kind": "dialog_directory",
        "version": 2,
        "order": "last_message_at_desc",
        "account_id": 7,
        "fingerprint": "a" * 64,
        "last_dialog_id": 1,
        "upper_dialog_id": 1,
        "last_message_at": 2**63,
    }
    with pytest.raises(ValueError):
        decode_dialog_directory_navigation(_encode_payload(payload))
    for timestamp in (True, 2**63, -(2**63) - 1):
        with pytest.raises(ValueError):
            encode_dialog_directory_navigation(
                DialogDirectoryNavigationToken(7, "a" * 64, 1, 1, "last_message_at_desc", timestamp)
            )


async def test_sparse_directory_pages_bound_examined_candidates_and_preserve_upper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at) VALUES (?,?,?,?)",
            [(i, f"peer {i}", "bot" if i < 1000 else "user", 100 if i == 1000 else None) for i in range(1, 1001)],
        )
        conn.commit()
        server = make_server(conn)
        server.self_id = 42
        reader = server._get_reading_service()
        request = {"verified_account_id": 42, "navigation": "start", "dialog_type": "user", "limit": 1}
        before = conn.total_changes
        sizes: list[int] = []
        original = reading_service.read_dialog_identities

        def bounded_identities(connection: sqlite3.Connection, ids: list[int]) -> dict[int, DialogIdentity]:
            sizes.append(len(ids))
            return original(connection, ids)

        monkeypatch.setattr(reading_service, "read_dialog_identities", bounded_identities)
        page1 = await _read_directory(reader, request)
        assert page1["ok"] and page1["data"]["dialogs"] == []
        next1 = page1["data"]["navigation"]["next_navigation"]
        assert decode_dialog_directory_navigation(next1).last_dialog_id == 500
        page2 = await _read_directory(reader, {**request, "navigation": next1})
        assert [row["id"] for row in page2["data"]["dialogs"]] == [1000]
        assert not page2["data"]["navigation"]["has_more"]
        assert conn.total_changes == before
        assert sizes == [500, 500]
        changed = await _read_directory(reader, {**request, "navigation": next1, "dialog_type": "bot"})
        assert changed["error"] == "invalid_navigation"
    finally:
        conn.close()


async def test_page_membership_time_scope_and_live_upper_bound() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at) VALUES(?,?,?,?)",
            [
                (-9, "negative", "user", 100),
                (4, "too old", "user", 99),
                (7, "at end", "user", 200),
                (8, "missing", "user", None),
                (9, "robot", "bot", 120),
                (42, "self", "user", 130),
                (50, "tail", "user", 150),
            ],
        )
        conn.commit()
        server = make_server(conn)
        server.self_id = 42
        reader = server._get_reading_service()
        req = {
            "verified_account_id": 42,
            "dialog_type": "user",
            "exclude_self": True,
            "last_message_since_utc": 100,
            "last_message_until_utc": 200,
            "limit": 1,
        }
        first = await _read_directory(reader, req)
        assert [row["id"] for row in first["data"]["dialogs"]] == [-9]
        nav = first["data"]["navigation"]["next_navigation"]
        assert decode_dialog_directory_navigation(nav).upper_dialog_id == 50
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,last_message_at) VALUES(60,'new','user',150)")
        conn.commit()
        second = await _read_directory(reader, {**req, "navigation": nav, "limit": 10})
        assert [row["id"] for row in second["data"]["dialogs"]] == [50]
        assert second["data"]["navigation"]["has_more"] is False
        other = await _read_directory(reader, {**req, "verified_account_id": 43, "navigation": nav})
        assert other["error"] == "account_unverified"
        invalid = await _read_directory(reader, {**req, "navigation": nav + "x"})
        assert invalid["error"] == "invalid_navigation"
    finally:
        conn.close()


async def test_raw_reader_rejects_invalid_audit_selectors() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.commit()
        server = make_server(conn)
        server.self_id = 42
        reader = server._get_reading_service()
        for invalid in (
            {"dialog_type": []},
            {"dialog_type": "human"},
            {"exclude_self": "true"},
            {"last_message_since_utc": True},
            {"last_message_since_utc": "100"},
            {"last_message_since_utc": 101, "last_message_until_utc": 100},
            {"folder_id": -1},
            {"limit": 0},
            {"navigation": ""},
        ):
            result = await _read_directory(reader, {"navigation": "start", "verified_account_id": 42, **invalid})
            assert result["ok"] is False, invalid
    finally:
        conn.close()


async def test_page_composes_folder_own_and_scheduled_filters(make_synced_db: Callable[[], sqlite3.Connection]) -> None:
    conn = make_synced_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE scheduled_sync_state SET account_id=42 WHERE key='account'")
    conn.execute("UPDATE telegram_folder_projection_state SET account_id=42 WHERE singleton=1")
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type) VALUES(?,?,'user')",
        [(10, "not folder"), (20, "selected"), (30, "unknown membership")],
    )
    conn.execute(
        "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json,catalog_member) VALUES(42,'filter',2,'Work','filter',0,'{}',1)"
    )
    conn.executemany(
        "INSERT INTO telegram_folder_local_members(namespace,folder_id,dialog_id,state) VALUES('filter',2,?,?)",
        [(20, "present"), (30, "unknown")],
    )
    conn.executemany(
        "INSERT INTO own_only_dialogs(dialog_id,inclusion_basis,updated_at) VALUES(?, '[\"direct_message\"]',1)",
        [(10,), (20,), (30,)],
    )
    conn.executemany(
        "INSERT INTO scheduled_messages(dialog_id,message_id,scheduled_at,first_seen_at,updated_at) VALUES(?,1,9999999999,1,1)",
        [(10,), (20,), (30,)],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    result = await _read_directory(
        reader,
        {
            "navigation": "start",
            "verified_account_id": 42,
            "folder_id": 2,
            "scope": "own_only",
            "message_state": "scheduled",
            "limit": 1,
        },
    )
    assert result["ok"] is True
    rows = result["data"]["dialogs"]
    assert [row["id"] for row in rows] == [20]
    assert rows[0]["folder_ids"] == [2] and rows[0]["scheduled_count"] == 1
    assert result["data"]["folder_membership_unknown_count"] == 1
    assert result["data"]["navigation"]["has_more"] is False


async def test_page_uses_caller_transaction_and_equal_effective_bounds_are_empty() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.commit()
        server = make_server(conn)
        server.self_id = 42
        reader = server._get_reading_service()
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,last_message_at) VALUES(8,'pending','user',100)")
        result = await _read_directory(
            reader,
            {
                "navigation": "start",
                "verified_account_id": 42,
                "last_message_since_utc": 100,
                "last_message_until_utc": 100,
            },
        )
        assert result["ok"] and result["data"]["dialogs"] == []
        assert conn.in_transaction
        conn.rollback()
        assert conn.execute("SELECT 1 FROM dialogs WHERE dialog_id=8").fetchone() is None
    finally:
        conn.close()


def test_continuation_sql_seeks_both_primary_keys() -> None:
    conn = _directory_db()
    try:
        rows = cast(
            list[tuple[object, object, object, object]],
            conn.execute(
                "EXPLAIN QUERY PLAN " + _DIALOG_DIRECTORY_PAGE_SQL,
                {"after_id": 5, "upper_id": 100, "archived_filter": None, "pinned_filter": None},
            ).fetchall(),
        )
        details = [str(row[3]) for row in rows]
        assert sum("rowid>? AND rowid<?" in detail for detail in details) >= 2
        assert not any("TEMP B-TREE" in detail for detail in details)
    finally:
        conn.close()


async def test_empty_directory_finishes_without_cursor() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.commit()
        server = make_server(conn)
        server.self_id = 42
        result = await _read_directory(
            server._get_reading_service(), {"navigation": "start", "verified_account_id": 42}
        )
        assert result["data"]["dialogs"] == []
        assert result["data"]["navigation"]["has_more"] is False
        assert result["data"]["navigation"]["next_navigation"] is None
    finally:
        conn.close()


async def test_folder_paging_includes_members_before_dialog_metadata(
    make_synced_db: Callable[[], sqlite3.Connection],
) -> None:
    from mcp_telegram.folders.read_repository import folder_summaries

    conn = make_synced_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE telegram_folder_projection_state SET account_id=42 WHERE singleton=1")
    conn.execute(
        "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json,catalog_member) VALUES(42,'filter',2,'Work','filter',0,'{}',1)"
    )
    conn.executemany(
        "INSERT INTO telegram_folder_local_members(namespace,folder_id,dialog_id,state) VALUES('filter',2,?,'present')",
        [(10,), (20,)],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    legacy = await _read_directory(reader, {"verified_account_id": 42, "folder_id": 2})
    assert [row["id"] for row in legacy["data"]["dialogs"]] == [10, 20]
    first = await _read_directory(
        reader, {"navigation": "start", "verified_account_id": 42, "folder_id": 2, "limit": 1}
    )
    assert [row["id"] for row in first["data"]["dialogs"]] == [10]
    assert first["data"]["dialogs"][0]["archived"] is None
    assert first["data"]["dialogs"][0]["unread_count"] is None
    token = first["data"]["navigation"]["next_navigation"]
    second = await _read_directory(reader, {"navigation": token, "verified_account_id": 42, "folder_id": 2, "limit": 1})
    assert [row["id"] for row in second["data"]["dialogs"]] == [20]
    assert folder_summaries(conn, account_id=42)[0]["dialog_count"] == 2


async def test_missing_dialog_access_facts_stay_unknown_and_filters_require_evidence() -> None:
    conn = _directory_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (10,'access_lost')")
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    for navigation in (None, "start"):
        req = {"verified_account_id": 42, "navigation": navigation}
        result = await _read_directory(reader, req)
        row = result["data"]["dialogs"][0]
        assert row["id"] == 10 and row["archived"] is None
        assert row["unread_mentions_count"] is None and row["unread_reactions_count"] is None
        for selector in ("exclude_archived", "ignore_pinned"):
            filtered = await _read_directory(reader, {**req, selector: True})
            assert filtered["data"]["dialogs"] == []
    conn.close()


@pytest.mark.parametrize(
    ("order", "expected"),
    [("last_message_at_desc", [30, 10, 20, 40]), ("last_message_at_asc", [10, 20, 30, 40])],
)
async def test_folder_time_order_across_pages(order: str, expected: list[int]) -> None:
    conn = _directory_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE telegram_folder_projection_state SET account_id=42 WHERE singleton=1")
    conn.execute(
        "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json,catalog_member) VALUES(42,'filter',2,'Work','filter',0,'{}',1)"
    )
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at,pinned) VALUES(?,?,'user',?,0)",
        [(10, "a", 100), (20, "b", 100), (30, "c", 200), (40, "d", None)],
    )
    conn.executemany(
        "INSERT INTO telegram_folder_local_members(namespace,folder_id,dialog_id,state) VALUES('filter',2,?,'present')",
        [(10,), (20,), (30,), (40,)],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    req = {
        "verified_account_id": 42,
        "folder_id": 2,
        "message_state": "sent",
        "ignore_pinned": True,
        "dialog_type": "user",
        "limit": 1,
        "order": order,
    }
    ids = []
    while True:
        page = await _read_directory(reader, req)
        assert page["ok"]
        ids.extend(row["id"] for row in page["data"]["dialogs"])
        nav = page["data"]["navigation"]
        assert nav["order"] == order
        if not nav["has_more"]:
            break
        if len(ids) == 1:
            assert (await _read_directory(reader, {**req, "navigation": nav["next_navigation"], "dialog_type": "bot"}))[
                "error"
            ] == "invalid_navigation"
        req["navigation"] = nav["next_navigation"]
    assert ids == expected
    conn.close()


async def test_folder_default_time_order_filtered_sparse_pages() -> None:
    conn = _directory_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("UPDATE telegram_folder_projection_state SET account_id=42 WHERE singleton=1")
    conn.execute(
        "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json,catalog_member) VALUES(42,'filter',2,'Work','filter',0,'{}',1)"
    )
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at,pinned) VALUES(?,?,?, ?,0)",
        [(i, f"peer {i}", "user" if i == 1 else "bot", i) for i in range(1, 503)],
    )
    conn.executemany(
        "INSERT INTO telegram_folder_local_members(namespace,folder_id,dialog_id,state) VALUES('filter',2,?,'present')",
        [(i,) for i in range(1, 503)],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    req = {
        "verified_account_id": 42,
        "folder_id": 2,
        "message_state": "sent",
        "ignore_pinned": True,
        "dialog_type": "user",
        "last_message_since_utc": 1,
        "last_message_until_utc": 600,
        "limit": 30,
    }
    first = await _read_directory(reader, req)
    assert first["data"]["dialogs"] == []
    nav = first["data"]["navigation"]
    assert nav["order"] == "last_message_at_desc" and nav["has_more"]
    second = await _read_directory(
        reader, {**req, "order": "last_message_at_desc", "navigation": nav["next_navigation"]}
    )
    assert [row["id"] for row in second["data"]["dialogs"]] == [1]
    assert not second["data"]["navigation"]["has_more"]
    conn.close()


async def test_archived_folder_orders_by_time() -> None:
    conn = _directory_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at,archived) VALUES(?,?,'user',?,?)",
        [(1, "old", 100, 1), (2, "new", 200, 1), (3, "outside", 300, 0)],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()
    req = {"verified_account_id": 42, "folder_id": 1, "navigation": "start", "limit": 1}
    first = await _read_directory(reader, req)
    assert [row["id"] for row in first["data"]["dialogs"]] == [2]
    second = await _read_directory(reader, {**req, "navigation": first["data"]["navigation"]["next_navigation"]})
    assert [row["id"] for row in second["data"]["dialogs"]] == [1]
    conn.close()


async def test_first_message_bounds_order_and_last_message_direction() -> None:
    conn = _directory_db()
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at,top_message_id) VALUES(?,?,'user',?,?)",
        [
            (1, "new_in", 300, 12),
            (2, "old_out", 400, 22),
            (3, "lagging", 500, 99),
            (4, "empty", None, None),
        ],
    )
    conn.executemany(
        'INSERT INTO messages(dialog_id,message_id,sent_at,text,"out",is_service,is_deleted) VALUES(?,?,?,?,?,0,0)',
        [
            (1, 11, 200, "hi", 1),
            (1, 12, 300, "hello back", 0),
            (2, 21, 100, "old", 0),
            (2, 22, 400, "reply", 1),
            (3, 31, 150, "stale local", 0),
        ],
    )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42
    reader = server._get_reading_service()

    asc = await _read_directory(
        reader, {"verified_account_id": 42, "dialog_type": "user", "order": "first_message_at_asc", "limit": 2}
    )
    assert [row["id"] for row in asc["data"]["dialogs"]] == [2, 3]
    assert [row["first_message_at"] for row in asc["data"]["dialogs"]] == [100, 150]
    assert asc["data"]["dialogs"][0]["last_message_direction"] == "outgoing"
    assert asc["data"]["dialogs"][1]["last_message_direction"] is None

    cont = await _read_directory(
        reader,
        {
            "verified_account_id": 42,
            "dialog_type": "user",
            "order": "first_message_at_asc",
            "limit": 2,
            "navigation": asc["data"]["navigation"]["next_navigation"],
        },
    )
    assert [row["id"] for row in cont["data"]["dialogs"]] == [1, 4]
    assert cont["data"]["dialogs"][0]["last_message_direction"] == "incoming"
    assert cont["data"]["dialogs"][1]["first_message_at"] is None
    assert cont["data"]["dialogs"][1]["last_message_direction"] is None

    filtered = await _read_directory(
        reader,
        {
            "verified_account_id": 42,
            "dialog_type": "user",
            "first_message_since_utc": 150,
            "first_message_until_utc": 250,
            "last_message_direction": "incoming",
        },
    )
    assert [row["id"] for row in filtered["data"]["dialogs"]] == [1]
    conn.close()


_DRAFT_BODY = "untrusted draft body"


def _directory_reader(conn: sqlite3.Connection) -> reading_service.ReadingService:
    server = make_server(conn)
    server.self_id = 42
    return server._get_reading_service()


def _ids(result: dict) -> list[int]:
    assert result["ok"]
    return [row["id"] for row in result["data"]["dialogs"]]


async def _walk(reader: reading_service.ReadingService, request: dict) -> list[int]:
    """Follow next_navigation until the listing is exhausted."""
    ids: list[int] = []
    while True:
        page = await _read_directory(reader, request)
        ids.extend(_ids(page))
        navigation = page["data"]["navigation"]
        if not navigation["has_more"]:
            assert navigation["next_navigation"] is None
            return ids
        request = {**request, "navigation": navigation["next_navigation"]}


def _seed_draft_scope(conn: sqlite3.Connection, dialog_id: int, *, topic_id: int, state: str, observed_at: int) -> None:
    """Retain one draft scope the way the draft projection stores it.

    ``observed_at`` is when the content was first observed. Every scope also
    carries a later confirming snapshot (900), which must not read as a change.
    """
    source_kind = {"present": "snapshot_present", "cleared": "snapshot_absence"}[state]
    conn.execute(
        "INSERT INTO draft_current(account_id,dialog_id,top_message_id,state,text,composition_complete,source_kind,"
        "source_observed_at,observation_started_at,observation_completed_at,projection_revision,normalization_version) "
        "VALUES(42,?,?,?,?,1,?,900,?,?,1,1)",
        (
            dialog_id,
            topic_id,
            state,
            _DRAFT_BODY if state == "present" else None,
            source_kind,
            observed_at,
            observed_at,
        ),
    )


def _seed_draft_dialogs(conn: sqlite3.Connection) -> None:
    """Give account 42 a one-draft dialog, a forum with two topic drafts, a cleared draft and a draftless dialog."""
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.executemany(
        "INSERT INTO dialogs(dialog_id,name,type,last_message_at) VALUES(?,?,?,?)",
        [
            (1, "one draft", "user", 300),
            (2, "forum", "forum", 250),
            (3, "cleared", "user", 200),
            (4, "never", "user", 150),
        ],
    )
    scopes = ((1, 0, "present", 410), (2, 10, "present", 420), (2, 20, "present", 450), (3, 0, "cleared", 400))
    for dialog_id, topic_id, state, observed_at in scopes:
        _seed_draft_scope(conn, dialog_id, topic_id=topic_id, state=state, observed_at=observed_at)
    conn.commit()


async def test_complete_draft_coverage_reports_presence_and_observed_absence() -> None:
    conn = _directory_db()
    try:
        _seed_draft_dialogs(conn)
        conn.execute(
            "INSERT INTO draft_sync_state(account_id,status,coverage_status,observation_completed_at) "
            "VALUES(42,'ready','complete',500)"
        )
        conn.commit()
        reader = _directory_reader(conn)

        listing = await _read_directory(reader, {"verified_account_id": 42, "navigation": "start"})
        assert listing["data"]["draft_coverage"] == {
            "state": "complete",
            "account_id": 42,
            "status": "ready",
            "reason": None,
            "observation_completed_at": 500,
        }
        rows = {row["id"]: row for row in listing["data"]["dialogs"]}
        assert (rows[1]["has_draft"], rows[1]["draft_count"], rows[1]["draft_updated_at"]) == (True, 1, 410)
        assert (rows[2]["has_draft"], rows[2]["draft_count"], rows[2]["draft_updated_at"]) == (True, 2, 450)
        for read_dialog in (3, 4):
            assert (rows[read_dialog]["has_draft"], rows[read_dialog]["draft_count"]) == (False, 0)
            assert "draft_updated_at" not in rows[read_dialog]
        assert _DRAFT_BODY not in json.dumps(listing, default=str)

        drafts = {"verified_account_id": 42, "message_state": "draft"}
        assert _ids(await _read_directory(reader, drafts)) == [1, 2]
        assert _ids(await _read_directory(reader, {**drafts, "dialog_type": "user"})) == [1]
        assert _ids(await _read_directory(reader, {**drafts, "order": "last_message_at_desc"})) == [1, 2]
        assert _ids(await _read_directory(reader, {**drafts, "order": "last_message_at_asc"})) == [2, 1]
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("status", "coverage_status", "reason", "expected_state"),
    [
        ("ready", "incomplete", None, "partial"),
        ("recovering", "incomplete", None, "partial"),
        ("ready", "unknown", None, "partial"),
        ("recovery_needed", "unknown", "ambiguous_realtime", "partial"),
        ("unknown", "unknown", None, "unknown"),
    ],
)
async def test_retained_drafts_stay_visible_whenever_a_draft_was_observed(
    status: str, coverage_status: str, reason: str | None, expected_state: str
) -> None:
    conn = _directory_db()
    try:
        _seed_draft_dialogs(conn)
        conn.execute(
            "INSERT INTO draft_sync_state(account_id,status,coverage_status,reason) VALUES(42,?,?,?)",
            (status, coverage_status, reason),
        )
        conn.commit()
        reader = _directory_reader(conn)
        visible = expected_state == "partial"

        listing = await _read_directory(reader, {"verified_account_id": 42, "navigation": "start"})
        coverage = listing["data"]["draft_coverage"]
        assert (coverage["state"], coverage["status"], coverage["reason"]) == (expected_state, status, reason)
        assert "observation_completed_at" not in coverage
        rows = {row["id"]: row for row in listing["data"]["dialogs"]}
        for drafted in (1, 2):
            assert rows[drafted].get("has_draft") is (True if visible else None)
        for undrafted in (3, 4):
            assert "has_draft" not in rows[undrafted] and "draft_count" not in rows[undrafted]

        drafts = await _read_directory(reader, {"verified_account_id": 42, "message_state": "draft"})
        assert _ids(drafts) == ([1, 2] if visible else [])
        assert drafts["data"]["draft_coverage"]["state"] == expected_state
    finally:
        conn.close()


async def test_draft_coverage_is_unknown_until_a_draft_sync_state_exists() -> None:
    conn = _directory_db()
    try:
        _seed_draft_dialogs(conn)
        reader = _directory_reader(conn)

        listing = await _read_directory(reader, {"verified_account_id": 42, "navigation": "start"})
        assert listing["data"]["draft_coverage"] == {
            "state": "unknown",
            "account_id": 42,
            "reason": "draft_sync_not_observed",
        }
        assert all("has_draft" not in row for row in listing["data"]["dialogs"])
        drafts = await _read_directory(reader, {"verified_account_id": 42, "message_state": "draft"})
        assert _ids(drafts) == []
    finally:
        conn.close()


async def test_draft_filter_crosses_a_candidate_window_without_matches() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark) VALUES(?,?,'user',?, ?,0)",
            [(dialog_id, f"peer {dialog_id}", dialog_id, int(dialog_id == 518)) for dialog_id in range(1, 521)],
        )
        for dialog_id in range(515, 521):
            _seed_draft_scope(conn, dialog_id, topic_id=0, state="present", observed_at=480)
        conn.execute(
            "INSERT INTO draft_sync_state(account_id,status,coverage_status,observation_completed_at) "
            "VALUES(42,'ready','complete',500)"
        )
        conn.commit()
        reader = _directory_reader(conn)
        drafts = {"verified_account_id": 42, "message_state": "draft", "limit": 3}

        first = await _read_directory(reader, drafts)
        assert _ids(first) == [] and first["data"]["navigation"]["has_more"] is True
        cursor = first["data"]["navigation"]["next_navigation"]
        assert decode_dialog_directory_navigation(cursor).last_dialog_id == 500
        second = await _read_directory(reader, {**drafts, "navigation": cursor})
        assert _ids(second) == [515, 516, 517]
        rest = await _walk(reader, {**drafts, "navigation": second["data"]["navigation"]["next_navigation"]})
        assert rest == [518, 519, 520]
        assert await _walk(reader, {**drafts, "unread_only": True, "limit": 10}) == [518]
        for changed in ({"message_state": "all"}, {"unread_only": True}):
            replayed = await _read_directory(reader, {**drafts, "limit": 10, "navigation": cursor, **changed})
            assert replayed["error"] == "invalid_navigation", changed
    finally:
        conn.close()


async def test_unread_only_selects_exactly_what_the_unread_summary_selects() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark,"
            "unread_mentions_count,unread_reactions_count) VALUES(?,?,?,?,?,?,?,?)",
            [
                (1, "unread messages", "user", 300, 3, 0, 0, 0),
                (2, "mark only", "bot", 290, 0, 1, 0, 0),
                (3, "mention only", "channel", 280, 0, 0, 2, 0),
                (4, "reaction only", "supergroup", 270, 0, 0, 0, 1),
                (5, "read", "user", 260, 0, 0, 0, 0),
                (6, "never observed", "user", 250, None, None, 0, 0),
                (42, "self", "user", 240, 1, 0, 0, 0),
            ],
        )
        conn.commit()
        reader = _directory_reader(conn)
        unread_only = {"verified_account_id": 42, "unread_only": True}

        assert _ids(await _read_directory(reader, unread_only)) == [1, 2, 3, 4, 42]
        summary_rows = cast(list[tuple[int]], conn.execute(_UNREAD_SUMMARY_SQL, {"limit": 50}).fetchall())
        assert {row[0] for row in summary_rows} == {1, 2, 3, 4, 42}
        assert _ids(await _read_directory(reader, {**unread_only, "exclude_self": True})) == [1, 2, 3, 4]
        assert _ids(await _read_directory(reader, {**unread_only, "dialog_type": "user"})) == [1, 42]
        assert _ids(await _read_directory(reader, {**unread_only, "last_message_since_utc": 275})) == [1, 2, 3]
        # Like exclude_self, an explicit False keeps the unpaged default listing.
        plain = await _read_directory(reader, {"verified_account_id": 42, "unread_only": False})
        assert _ids(plain) == [1, 2, 3, 4, 5, 6, 42]
        assert "navigation" not in plain["data"]
    finally:
        conn.close()


async def test_unread_only_includes_never_observed_dialog_with_reactions_only() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark,"
            "unread_mentions_count,unread_reactions_count) VALUES(?,?,?,?,?,?,?,?)",
            [
                (1, "reactions only, count and mark never observed", "user", 300, None, None, 0, 1),
                (2, "count and mark never observed, no activity", "user", 290, None, None, 0, 0),
                (3, "reactions only, read", "user", 280, 0, 0, 0, 1),
            ],
        )
        conn.commit()
        reader = _directory_reader(conn)

        assert _ids(await _read_directory(reader, {"verified_account_id": 42, "unread_only": True})) == [1, 3]
        summary_rows = cast(list[tuple[int]], conn.execute(_UNREAD_SUMMARY_SQL, {"limit": 50}).fetchall())
        assert {row[0] for row in summary_rows} == {1, 3}
    finally:
        conn.close()


async def test_unread_only_pages_in_both_orders_with_other_filters() -> None:
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark) VALUES(?,?,?, ?,?,0)",
            [
                (dialog_id, f"peer {dialog_id}", "user" if dialog_id % 2 else "bot", dialog_id, int(dialog_id % 7 == 0))
                for dialog_id in range(1, 525)
            ],
        )
        conn.commit()
        reader = _directory_reader(conn)
        unread = [dialog_id for dialog_id in range(1, 525) if dialog_id % 7 == 0]
        unread_only = {"verified_account_id": 42, "unread_only": True, "limit": 10}

        assert await _walk(reader, unread_only) == unread
        assert await _walk(reader, {**unread_only, "order": "last_message_at_desc"}) == unread[::-1]
        narrowed = await _walk(
            reader, {**unread_only, "exclude_self": True, "dialog_type": "user", "last_message_until_utc": 300}
        )
        assert narrowed == [dialog_id for dialog_id in unread if dialog_id < 300 and dialog_id != 42 and dialog_id % 2]
    finally:
        conn.close()


async def test_unread_and_draft_filters_apply_inside_a_folder() -> None:
    conn = _directory_db()
    try:
        _seed_draft_dialogs(conn)
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,last_message_at,unread_count,unread_mark) VALUES(?,?,'user',?,?,?)",
            [(5, "unread", 100, 1, 0), (6, "read", 90, 0, 0), (7, "marked", 80, 0, 1)],
        )
        conn.execute(
            "INSERT INTO draft_sync_state(account_id,status,coverage_status,observation_completed_at) "
            "VALUES(42,'ready','complete',500)"
        )
        conn.execute("UPDATE telegram_folder_projection_state SET account_id=42 WHERE singleton=1")
        conn.execute(
            "INSERT INTO telegram_folder_rules(account_id,namespace,folder_id,title,rule_kind,source_position,rule_json,catalog_member) VALUES(42,'filter',2,'Work','filter',0,'{}',1)"
        )
        conn.executemany(
            "INSERT INTO telegram_folder_local_members(namespace,folder_id,dialog_id,state) VALUES('filter',2,?,?)",
            [
                (1, "present"),
                (2, "present"),
                (3, "present"),
                (5, "present"),
                (6, "present"),
                (7, "present"),
                (4, "unknown"),
            ],
        )
        conn.commit()
        reader = _directory_reader(conn)
        folder = {"verified_account_id": 42, "folder_id": 2}

        unread = await _read_directory(reader, {**folder, "unread_only": True})
        assert _ids(unread) == [5, 7]
        assert unread["data"]["dialogs"][0]["folder_ids"] == [2]
        assert _ids(await _read_directory(reader, {**folder, "message_state": "draft"})) == [1, 2]
        assert _ids(await _read_directory(reader, {**folder, "message_state": "draft", "unread_only": True})) == []
    finally:
        conn.close()


async def test_draft_and_unread_filters_compose_with_direction_bounds_and_self_exclusion() -> None:
    """Each remaining directory selector combines with both new filters."""
    conn = _directory_db()
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        # dialog: first message at, latest message at, latest message is outgoing, unread
        facts = {
            42: (10, 20, False, 1),
            2: (100, 300, False, 1),
            3: (200, 250, True, 0),
            4: (120, 260, False, 1),
            5: (40, 50, False, 0),
        }
        for dialog_id, (first_at, last_at, latest_out, unread) in facts.items():
            conn.execute(
                "INSERT INTO dialogs(dialog_id,name,type,last_message_at,top_message_id,unread_count,unread_mark) "
                "VALUES(?,?,'user',?,?,?,0)",
                (dialog_id, f"peer {dialog_id}", last_at, dialog_id * 10 + 2, unread),
            )
            conn.executemany(
                'INSERT INTO messages(dialog_id,message_id,sent_at,text,"out",is_service,is_deleted) VALUES(?,?,?,?,?,0,0)',
                [
                    (dialog_id, dialog_id * 10 + 1, first_at, "first", 0),
                    (dialog_id, dialog_id * 10 + 2, last_at, "latest", int(latest_out)),
                ],
            )
        for dialog_id in (42, 2, 3, 5):
            _seed_draft_scope(conn, dialog_id, topic_id=0, state="present", observed_at=400 + dialog_id % 7)
        conn.execute(
            "INSERT INTO draft_sync_state(account_id,status,coverage_status,observation_completed_at) VALUES(42,'ready','complete',500)"
        )
        conn.commit()
        reader = _directory_reader(conn)
        account = {"verified_account_id": 42}
        drafts = {**account, "message_state": "draft"}
        not_self = {**drafts, "exclude_self": True}
        unread_only = {**account, "unread_only": True}

        assert _ids(await _read_directory(reader, drafts)) == [2, 3, 5, 42]
        assert _ids(await _read_directory(reader, not_self)) == [2, 3, 5]
        assert _ids(await _read_directory(reader, {**not_self, "last_message_since_utc": 100})) == [2, 3]
        assert _ids(await _read_directory(reader, {**not_self, "first_message_since_utc": 100})) == [2, 3]
        assert _ids(await _read_directory(reader, {**not_self, "first_message_until_utc": 150})) == [2, 5]
        incoming_drafts = await _read_directory(reader, {**not_self, "last_message_direction": "incoming"})
        assert _ids(incoming_drafts) == [2, 5]
        assert all(row["last_message_direction"] == "incoming" for row in incoming_drafts["data"]["dialogs"])

        assert _ids(await _read_directory(reader, unread_only)) == [2, 4, 42]
        assert _ids(await _read_directory(reader, {**unread_only, "last_message_until_utc": 100})) == [42]
        assert _ids(
            await _read_directory(reader, {**unread_only, "exclude_self": True, "last_message_since_utc": 100})
        ) == [2, 4]
        assert _ids(
            await _read_directory(
                reader, {**unread_only, "last_message_direction": "incoming", "first_message_since_utc": 50}
            )
        ) == [2, 4]
    finally:
        conn.close()
