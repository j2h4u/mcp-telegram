"""Realtime history coverage policy matrix and event integration checks."""

# pyright: reportAny=false, reportArgumentType=false, reportOptionalSubscript=false, reportOperatorIssue=false, reportUndefinedVariable=false, reportMissingParameterType=false, reportReturnType=false, reportInvalidTypeForm=false, reportGeneralTypeIssues=false

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import telethon.tl.types as tl  # type: ignore[import-untyped]
from telethon.tl.types import PeerUser  # type: ignore[import-untyped]

from helpers import build_mock_message, build_mock_reactions
from mcp_telegram.event_handlers import EventHandlerManager
from mcp_telegram.realtime_history_policy import (
    RealtimeBodyEvent,
    RealtimeHistoryCoverage,
    allows_existing_body_update,
    allows_missing_body_insert,
    allows_new_message,
    realtime_history_coverage,
)
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from sqlite_writer_helpers import event_manager
from tests.history_enrollment_helpers import seed_full_history_enrollment


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("synced", RealtimeHistoryCoverage.FULL_HISTORY),
        ("syncing", RealtimeHistoryCoverage.FULL_HISTORY),
        ("own_only", RealtimeHistoryCoverage.OWN_OUTGOING),
        ("not_synced", RealtimeHistoryCoverage.NO_REALTIME_HISTORY),
        ("fragment", RealtimeHistoryCoverage.RETAINED),
        ("access_lost", RealtimeHistoryCoverage.NO_REALTIME_HISTORY),
        (None, RealtimeHistoryCoverage.NO_REALTIME_HISTORY),
        ("future_status", RealtimeHistoryCoverage.NO_REALTIME_HISTORY),
    ],
)
def test_realtime_history_status_matrix(status: str | None, expected: RealtimeHistoryCoverage) -> None:
    assert realtime_history_coverage(status, status in {"synced", "syncing"}) is expected


def test_own_only_restricts_new_bodies_but_updates_retained_bodies() -> None:
    coverage = RealtimeHistoryCoverage.OWN_OUTGOING
    assert allows_new_message(coverage, outgoing=True)
    assert not allows_new_message(coverage, outgoing=False)
    for event in RealtimeBodyEvent:
        assert allows_existing_body_update(coverage, event, outgoing=True)
        assert allows_existing_body_update(coverage, event, outgoing=False)
        assert allows_missing_body_insert(coverage, event, outgoing=True) is (
            event not in (RealtimeBodyEvent.REACTION, RealtimeBodyEvent.DELETE)
        )
        assert not allows_missing_body_insert(coverage, event, outgoing=False)


@pytest.fixture()
def sync_db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    yield conn
    conn.close()


def _manager(conn: sqlite3.Connection, client: MagicMock) -> EventHandlerManager:
    conn.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (42, 'own_only')")
    conn.commit()
    manager = event_manager(client, conn, asyncio.Event())
    manager.register()
    return manager


def _insert_message(
    conn: sqlite3.Connection,
    *,
    out: int,
    message_id: int = 1,
    media_kind: str | None = None,
    media_payload: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO messages(dialog_id, message_id, sent_at, text, sender_id, out, media_kind, media_payload, is_deleted) "
        "VALUES (42, ?, 1704067200, 'old', 7, ?, ?, ?, 0)",
        (message_id, out, media_kind, media_payload),
    )
    conn.commit()


def _voice_media() -> MagicMock:
    document = MagicMock(spec=tl.Document, size=1, mime_type="audio/ogg")
    document.attributes = [tl.DocumentAttributeAudio(duration=1, voice=True)]
    return MagicMock(spec=tl.MessageMediaDocument, document=document)


@pytest.mark.asyncio
async def test_own_only_rejects_inbound_new_edit_reaction_transcription_delete(
    sync_db: sqlite3.Connection,
) -> None:
    client = MagicMock()
    fetched_inbound = build_mock_message(id=1, text="new")
    fetched_inbound.out = False
    client.get_messages = AsyncMock(return_value=[fetched_inbound])
    manager = _manager(sync_db, client)
    inbound = build_mock_message(id=1, text="new", reactions=build_mock_reactions({"👍": 1}))
    inbound.out = False
    await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=inbound))
    await manager.on_message_edited(SimpleNamespace(chat_id=42, message=inbound))
    await manager.on_raw_reaction_update(SimpleNamespace(peer=PeerUser(user_id=42), msg_id=1, reactions=None))
    await manager.on_raw_transcribed_audio(
        SimpleNamespace(peer=PeerUser(user_id=42), msg_id=1, text="speech", transcription_id=1)
    )
    await manager.on_message_deleted(SimpleNamespace(chat_id=42, deleted_ids=[1]))
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM message_versions").fetchone()[0] == 0
    assert sync_db.execute("SELECT last_event_at FROM synced_dialogs WHERE dialog_id=42").fetchone()[0] is None
    assert client.get_messages.await_count == 0


@pytest.mark.asyncio
async def test_own_only_inbound_new_keeps_dialog_and_topic_metadata_only(
    sync_db: sqlite3.Connection,
) -> None:
    from telethon.tl.types import MessageActionTopicCreate  # type: ignore[import-untyped]

    sync_db.execute("INSERT INTO dialogs(dialog_id, snapshot_at) VALUES (42, 1)")
    sync_db.commit()
    manager = _manager(sync_db, MagicMock())
    message = build_mock_message(id=7, text="inbound")
    message.out = False
    message.action = MessageActionTopicCreate(
        title="Inbound topic",
        icon_color=0,
        title_missing=None,
        icon_emoji_id=None,
    )
    await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=message))
    dialog = sync_db.execute("SELECT last_message_at FROM dialogs WHERE dialog_id=42").fetchone()
    assert dialog[0] == 1704110400
    assert sync_db.execute("SELECT title FROM topic_metadata WHERE dialog_id=42 AND topic_id=7").fetchone() == (
        "Inbound topic",
    )
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM message_versions").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM message_reactions").fetchone()[0] == 0
    assert sync_db.execute("SELECT last_event_at FROM synced_dialogs WHERE dialog_id=42").fetchone()[0] is None


@pytest.mark.asyncio
async def test_own_only_inbound_metadata_lock_is_handled_and_next_event_succeeds(
    sync_db: sqlite3.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sync_db.execute("INSERT INTO dialogs(dialog_id, snapshot_at) VALUES (42, 1)")
    sync_db.commit()
    manager = _manager(sync_db, MagicMock())
    message = build_mock_message(id=7, text="inbound")
    message.out = False
    message.action = tl.MessageActionTopicCreate(title="Inbound topic", icon_color=0)
    event = SimpleNamespace(chat_id=42, is_private=False, message=message)
    sync_db.execute("PRAGMA busy_timeout=0")
    blocker = sqlite3.connect(tmp_path / "sync.db")
    try:
        blocker.execute("BEGIN IMMEDIATE")
        await manager.on_new_message(event)
        assert not sync_db.in_transaction
        assert "event_new_failed dialog_id=42 sqlite_errorcode=5 sqlite_errorname=SQLITE_BUSY" in caplog.text
        assert sync_db.execute("SELECT last_message_at, snapshot_at FROM dialogs WHERE dialog_id=42").fetchone() == (
            None,
            1,
        )
        assert sync_db.execute("SELECT COUNT(*) FROM topic_metadata").fetchone()[0] == 0
    finally:
        blocker.rollback()
        blocker.close()

    message.id = 8
    await manager.on_new_message(event)
    assert not sync_db.in_transaction
    assert sync_db.execute("SELECT last_message_at FROM dialogs WHERE dialog_id=42").fetchone() == (1704110400,)
    assert sync_db.execute("SELECT title FROM topic_metadata WHERE dialog_id=42 AND topic_id=8").fetchone() == (
        "Inbound topic",
    )
    assert sync_db.execute("SELECT COUNT(*) FROM topic_metadata WHERE dialog_id=42 AND topic_id=7").fetchone()[0] == 0
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert sync_db.execute("SELECT last_event_at FROM synced_dialogs WHERE dialog_id=42").fetchone()[0] is None


@pytest.mark.asyncio
async def test_own_only_outgoing_new_is_persisted(sync_db: sqlite3.Connection) -> None:
    manager = _manager(sync_db, MagicMock())
    message = build_mock_message(id=8, text="outgoing")
    message.out = True
    await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=message))
    assert sync_db.execute("SELECT text, out FROM messages WHERE dialog_id=42 AND message_id=8").fetchone() == (
        "outgoing",
        1,
    )
    assert sync_db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_own_only_allows_existing_outgoing_updates(sync_db: sqlite3.Connection) -> None:
    _insert_message(sync_db, out=1, media_kind="voice", media_payload="{}")
    client = MagicMock()
    client.get_messages = AsyncMock(
        return_value=[
            build_mock_message(id=1, text="old", media=_voice_media(), reactions=build_mock_reactions({"👍": 2}))
        ]
    )
    manager = _manager(sync_db, client)
    edited = build_mock_message(id=1, text="new", media=_voice_media())
    await manager.on_message_edited(SimpleNamespace(chat_id=42, message=edited))
    await manager.on_raw_reaction_update(SimpleNamespace(peer=PeerUser(user_id=42), msg_id=1))
    await manager.on_raw_transcribed_audio(
        SimpleNamespace(peer=PeerUser(user_id=42), msg_id=1, text="speech", transcription_id=1)
    )
    await manager.on_message_deleted(SimpleNamespace(chat_id=42, deleted_ids=[1]))
    assert sync_db.execute("SELECT text, out, is_deleted FROM messages WHERE message_id=1").fetchone() == (
        "speech",
        1,
        1,
    )


@pytest.mark.asyncio
async def test_own_only_delete_applies_to_retained_outgoing_and_inbound_rows(sync_db: sqlite3.Connection) -> None:
    _insert_message(sync_db, out=1, message_id=10)
    _insert_message(sync_db, out=0, message_id=11)
    manager = _manager(sync_db, MagicMock())
    await manager.on_message_deleted(SimpleNamespace(chat_id=42, deleted_ids=[10, 11]))
    assert sync_db.execute("SELECT message_id, is_deleted FROM messages ORDER BY message_id").fetchall() == [
        (10, 1),
        (11, 1),
    ]
    assert sync_db.execute("SELECT last_event_at FROM synced_dialogs WHERE dialog_id=42").fetchone()[0] is not None


@pytest.mark.parametrize("status", ["own_only", "fragment", "access_lost"])
async def test_retained_incoming_edit_and_delete(sync_db: sqlite3.Connection, status: str) -> None:
    _insert_message(sync_db, out=0)
    manager = _manager(sync_db, MagicMock())
    sync_db.execute("UPDATE synced_dialogs SET status=? WHERE dialog_id=42", (status,))
    sync_db.commit()
    edited = build_mock_message(id=1, text="updated")
    edited.out = False
    await manager.on_message_edited(SimpleNamespace(chat_id=42, message=edited))
    await manager.on_message_deleted(SimpleNamespace(chat_id=42, deleted_ids=[1]))
    expected = ("old", 0) if status == "access_lost" else ("updated", 1)
    assert sync_db.execute("SELECT text, is_deleted FROM messages WHERE message_id=1").fetchone() == expected


async def test_fragment_new_messages_do_not_project_metadata_or_fetch(sync_db: sqlite3.Connection) -> None:
    client = MagicMock()
    manager = _manager(sync_db, client)
    sync_db.execute("UPDATE synced_dialogs SET status='fragment' WHERE dialog_id=42")
    sync_db.execute("INSERT INTO dialogs(dialog_id, snapshot_at) VALUES (42, 1)")
    sync_db.commit()
    message = build_mock_message(id=1, text="incoming")
    message.out = False
    for message_id in range(20):
        message.id = message_id + 1
        await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=message))
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert sync_db.execute("SELECT last_message_at, snapshot_at FROM dialogs WHERE dialog_id=42").fetchone() == (
        None,
        1,
    )
    client.get_messages.assert_not_called()


@pytest.mark.parametrize("status", [None, "fragment", "own_only", "access_lost"])
async def test_recent_window_delivered_message_edit_and_delete(sync_db: sqlite3.Connection, status: str | None) -> None:
    client = MagicMock()
    manager = event_manager(client, sync_db, asyncio.Event())
    sink = MagicMock()
    manager.bind_demand_sink(sink)
    sync_db.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    sync_db.execute("INSERT INTO dialogs(dialog_id,type) VALUES (42,'supergroup')")
    sync_db.execute("INSERT INTO dialog_listing_observations VALUES (42,42,'returned','completed_directory',1,1)")
    if status is not None:
        sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (42,?)", (status,))
    sync_db.commit()
    message = build_mock_message(id=7, text="recent")
    message.out = False
    await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=message))
    if status == "access_lost":
        assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        return
    assert sync_db.execute("SELECT text FROM messages WHERE message_id=7").fetchone() == ("recent",)
    assert sync_db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 1
    sink.offer.assert_not_called()
    message.message = "edited"
    await manager.on_message_edited(SimpleNamespace(chat_id=42, message=message))
    sink.offer.assert_not_called()
    await manager.on_message_deleted(SimpleNamespace(chat_id=42, deleted_ids=[7]))
    assert sync_db.execute("SELECT text,is_deleted FROM messages WHERE message_id=7").fetchone() == ("edited", 1)
    client.get_messages.assert_not_called()


def _seed_window(conn: sqlite3.Connection, dialog_id: int, *, head: int) -> None:
    conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'supergroup')", (dialog_id,))
    conn.execute(
        "INSERT INTO dialog_listing_observations VALUES (42,?,'returned','completed_directory',1,1)", (dialog_id,)
    )
    conn.execute(
        "INSERT INTO recent_history_windows(account_id,dialog_id,min_messages,days,cutoff,cursor,message_count,oldest_at,"
        "complete,retry_at,served,revision,head) VALUES (42,?,1,1,1,0,1,1,1,0,1,1,?)",
        (dialog_id, head),
    )
    conn.commit()


@pytest.mark.parametrize(("message_id", "stored"), [(8, 1), (6, 0)], ids=["after-head", "older-than-head"])
async def test_first_edit_of_an_undelivered_recent_message_is_stored(
    sync_db: sqlite3.Connection, message_id: int, stored: int
) -> None:
    manager = event_manager(MagicMock(), sync_db, asyncio.Event())
    manager.bind_demand_sink(MagicMock())
    _seed_window(sync_db, 42, head=7)
    message = build_mock_message(id=message_id, text="first seen as an edit")
    message.out = False
    await manager.on_message_edited(SimpleNamespace(chat_id=42, is_private=False, message=message))
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone() == (stored,)


@pytest.mark.parametrize(
    ("status", "window", "stored"),
    [("own_only", True, 1), ("synced", False, 1), ("own_only", False, 0), ("fragment", False, 0), (None, False, 0)],
)
async def test_delivered_service_message_follows_body_coverage(
    sync_db: sqlite3.Connection, status: str | None, window: bool, stored: int
) -> None:
    dialog_id = -1000000000123
    manager = event_manager(MagicMock(), sync_db, asyncio.Event())
    manager.bind_demand_sink(MagicMock())
    if window:
        _seed_window(sync_db, dialog_id, head=7)
    if status is not None:
        sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (?,?)", (dialog_id, status))
        seed_full_history_enrollment(sync_db, dialog_id, enabled=status == "synced")
    sync_db.commit()
    joined = tl.MessageService(
        id=8,
        peer_id=tl.PeerChannel(123),
        from_id=tl.PeerUser(5),
        date=datetime(2026, 1, 1, tzinfo=UTC),
        action=tl.MessageActionChatAddUser([5]),
    )
    await manager.on_raw_service_message(tl.UpdateNewChannelMessage(joined, 1, 1))
    rows = sync_db.execute("SELECT message_id,is_service,sender_id FROM messages").fetchall()
    assert rows == [(8, 1, 5)] * stored


@pytest.mark.asyncio
async def test_new_message_status_race_fails_closed_after_fetch(
    sync_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (42, 'synced')")
    sync_db.commit()
    client = MagicMock()

    async def fetch_forward(*_args: object, **_kwargs: object) -> dict[int, str]:
        sync_db.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=42")
        sync_db.commit()
        return {}

    manager = event_manager(client, sync_db, asyncio.Event())
    monkeypatch.setattr(manager, "_forward_entity_name_map", fetch_forward)
    manager.register()
    await manager.on_new_message(SimpleNamespace(chat_id=42, is_private=False, message=build_mock_message(id=4)))
    assert sync_db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
