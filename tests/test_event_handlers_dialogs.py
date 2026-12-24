"""Tests for Phase 42 dialog-level event handlers.

Covers EVENTS-01 (pin handlers), EVENTS-02 (inbox-read logging), EVENTS-03
(dirty-flag), EVENTS-04 (last_message_at writeback), registration symmetry,
and the UPDATE-only contract for non-unread metadata handlers.

Body handlers retain their coverage gates. Raw unread metadata handlers are
intentionally independent of sync enrollment because Telegram's update is
authoritative for the dialog snapshot.
"""

# pyright: reportAny=false, reportArgumentType=false, reportOptionalSubscript=false, reportOperatorIssue=false, reportUndefinedVariable=false, reportMissingParameterType=false, reportReturnType=false, reportInvalidTypeForm=false, reportGeneralTypeIssues=false

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.types import (  # type: ignore[import-untyped]
    ChannelParticipantBanned,
    ChatBannedRights,
    DialogPeer,
    NotifyPeer,
    PeerChannel,
    PeerChat,
    PeerNotifySettings,
    PeerUser,
    UpdateChannel,
    UpdateChannelParticipant,
    UpdateChat,
    UpdateChatParticipant,
    UpdateDialogPinned,
    UpdateDialogUnreadMark,
    UpdateNotifySettings,
    UpdatePinnedDialogs,
    UpdateReadChannelInbox,
    UpdateReadHistoryInbox,
    UpdateUserName,
    Username,
)
from telethon.utils import get_peer_id  # type: ignore[import-untyped]

from helpers import build_mock_message
from mcp_telegram.entity_profile.repository import EntityProfileRepository, EntitySectionCommit
from mcp_telegram.event_handlers import (
    EventHandlerManager,
    _apply_inbox_read_fact,
    _ChannelChatUpdateLike,
    _ChannelInboxReadUpdateLike,
    _ChatUpdateLike,
    _InboxReadUpdateLike,
    _NewMessageEvent,
    _ParticipantUpdateLike,
)
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from sqlite_writer_helpers import event_manager
from tests.history_enrollment_helpers import seed_full_history_enrollment

_SQLiteConnection = sqlite3.Connection


class _DialogRow(TypedDict):
    pinned: int
    needs_refresh: int
    last_message_at: int | None
    snapshot_at: int


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sync_db(tmp_path: Path) -> Iterator[_SQLiteConnection]:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = cast(_SQLiteConnection, _open_sync_db(db_path))
    yield conn
    conn.close()


@pytest.fixture()
def mock_client() -> MagicMock:
    c = MagicMock()
    c.add_event_handler = MagicMock()
    c.remove_event_handler = MagicMock()
    return c


@pytest.fixture()
def shutdown_event() -> asyncio.Event:
    return asyncio.Event()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _enroll_synced(conn: _SQLiteConnection, dialog_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')",
        (dialog_id,),
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=True)
    conn.commit()


@dataclass(frozen=True)
class _DialogRowOptions:
    pinned: int = 0
    needs_refresh: int = 0
    last_message_at: int | None = None
    snapshot_at: int = 1


def _insert_dialog(
    conn: _SQLiteConnection,
    dialog_id: int,
    *,
    opts: _DialogRowOptions | None = None,
    **kwargs: object,
) -> None:
    if opts is None:
        opts = _DialogRowOptions()
    if kwargs:
        opts = replace(opts, **kwargs)
    conn.execute(
        "INSERT OR REPLACE INTO dialogs "
        "(dialog_id, name, type, archived, pinned, members, created, "
        " last_message_at, snapshot_at, needs_refresh, "
        " unread_mentions_count, unread_reactions_count) "
        "VALUES (?, 'X', 'channel', 0, ?, NULL, NULL, ?, ?, ?, 0, 0)",
        (dialog_id, opts.pinned, opts.last_message_at, opts.snapshot_at, opts.needs_refresh),
    )
    conn.commit()


def _dialog_row(conn: _SQLiteConnection, dialog_id: int) -> _DialogRow | None:
    row = cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT pinned, needs_refresh, last_message_at, snapshot_at FROM dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    if row is None:
        return None
    return cast(
        _DialogRow,
        {
            "pinned": row[0],
            "needs_refresh": row[1],
            "last_message_at": row[2],
            "snapshot_at": row[3],
        },
    )


def _dialogs_count(conn: _SQLiteConnection) -> int:
    row = cast(tuple[object, ...] | None, conn.execute("SELECT COUNT(*) FROM dialogs").fetchone())
    assert row is not None
    return int(tuple(row)[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor_id", "expected_cause"),
    [(42, "self_left"), (99, "removed_by_admin")],
)
async def test_self_participant_loss_records_actor_and_cause(  # noqa: PLR0913
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
    actor_id: int,
    expected_cause: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel_id = 12345
    dialog_id = int(get_peer_id(PeerChannel(channel_id)))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id)
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.set_self_id(42)
    sync_db.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    sync_db.commit()
    monkeypatch.setattr("mcp_telegram.event_handlers.delivered_observed_at", lambda: 1788652801)
    update = UpdateChannelParticipant(
        channel_id=channel_id,
        date=datetime(2026, 9, 6, tzinfo=UTC),
        actor_id=actor_id,
        user_id=42,
        qts=1,
        prev_participant=None,
        new_participant=None,
    )

    await manager.on_raw_participant(update)

    assert sync_db.execute(
        "SELECT status,access_lost_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == ("access_lost", 1788652801)
    assert sync_db.execute(
        "SELECT reason_code,access_change_cause,actor_id,occurred_at,time_basis FROM conversation_history_events "
        "WHERE dialog_id=? AND kind='access_lost'",
        (dialog_id,),
    ).fetchone() == ("UpdateChannelParticipant", expected_cause, actor_id, 1788652800, "telegram")
    assert dialog_id not in manager._synced_dialog_ids


def test_self_participant_ban_is_classified_separately() -> None:
    update = cast(
        _ParticipantUpdateLike,
        SimpleNamespace(
            actor_id=99,
            new_participant=ChannelParticipantBanned(
                peer=PeerUser(42),
                kicked_by=99,
                date=datetime(2026, 9, 6, tzinfo=UTC),
                banned_rights=ChatBannedRights(until_date=None, view_messages=True),
            ),
        ),
    )

    assert EventHandlerManager._access_loss_cause(update, 42) == "banned_by_admin"


@pytest.mark.asyncio
async def test_participant_loss_for_another_user_is_ignored(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.set_self_id(42)
    update = UpdateChannelParticipant(
        channel_id=12345,
        date=datetime(2026, 9, 6, tzinfo=UTC),
        actor_id=99,
        user_id=77,
        qts=1,
        prev_participant=None,
        new_participant=None,
    )

    await manager.on_raw_participant(update)

    assert sync_db.execute("SELECT COUNT(*) FROM conversation_history_events").fetchone() == (0,)


@pytest.mark.asyncio
async def test_basic_group_participant_loss_records_actor_and_cause(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    chat_id = 12345
    dialog_id = int(get_peer_id(PeerChat(chat_id)))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id)
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.set_self_id(42)
    sync_db.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    sync_db.commit()
    update = UpdateChatParticipant(
        chat_id=chat_id,
        date=datetime(2026, 9, 6, tzinfo=UTC),
        actor_id=99,
        user_id=42,
        qts=1,
        prev_participant=None,
        new_participant=None,
    )

    await manager.on_raw_participant(update)

    assert sync_db.execute(
        "SELECT access_change_cause,actor_id FROM conversation_history_events WHERE dialog_id=? AND kind='access_lost'",
        (dialog_id,),
    ).fetchone() == ("removed_by_admin", 99)


def _last_event_at(conn: _SQLiteConnection, dialog_id: int) -> int | None:
    row = cast(
        tuple[object, ...] | None,
        conn.execute("SELECT last_event_at FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone(),
    )
    return None if row is None or row[0] is None else int(row[0])


def _make_manager(client: MagicMock, conn: _SQLiteConnection, ev: asyncio.Event) -> EventHandlerManager:
    m = event_manager(client, conn, ev)
    m.register()
    return m


# ---------------------------------------------------------------------------
# EVENTS-01: pin handlers (UpdateDialogPinned, UpdatePinnedDialogs,
#            UpdateDialogUnreadMark) — UPDATE-only, gated on _synced_dialog_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_dialog_pinned_sets_pinned_true(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: single dialog pin sets dialogs.pinned=1 and advances snapshot_at."""
    channel_id = 12345
    dialog_id = get_peer_id(PeerChannel(channel_id))  # -1000000012345
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)

    upd = UpdateDialogPinned(
        peer=DialogPeer(peer=PeerChannel(channel_id=channel_id)),
        pinned=True,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_dialog_pinned(upd)

    row = _dialog_row(sync_db, dialog_id)
    assert row is not None
    assert row["pinned"] == 1
    assert row["snapshot_at"] is not None and row["snapshot_at"] > 1


@pytest.mark.asyncio
async def test_update_dialog_pinned_with_pinned_false_unsets(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: UpdateDialogPinned(pinned=False) sets dialogs.pinned=0."""
    channel_id = 12345
    dialog_id = get_peer_id(PeerChannel(channel_id))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, pinned=1, snapshot_at=1)

    upd = UpdateDialogPinned(
        peer=DialogPeer(peer=PeerChannel(channel_id=channel_id)),
        pinned=False,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_dialog_pinned(upd)

    row = _dialog_row(sync_db, dialog_id)
    assert row is not None
    assert row["pinned"] == 0


@pytest.mark.asyncio
async def test_update_dialog_pinned_updates_known_unenrolled_catalog_dialog(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A pin event is authoritative for a known canonical row even before enrollment."""
    channel_id = 99999
    dialog_id = get_peer_id(PeerChannel(channel_id))
    # NOT enrolled in _synced_dialog_ids
    _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)

    upd = UpdateDialogPinned(
        peer=DialogPeer(peer=PeerChannel(channel_id=channel_id)),
        pinned=True,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    # Explicitly do NOT add dialog_id to _synced_dialog_ids
    await mgr.on_raw_dialog_pinned(upd)

    row = _dialog_row(sync_db, dialog_id)
    assert row is not None
    assert row["pinned"] == 1
    assert row["snapshot_at"] is not None and row["snapshot_at"] > 1


@pytest.mark.asyncio
async def test_update_dialog_pinned_missing_dialogs_row_updates_published_pin_without_fabricating_dialog(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A cold peer updates canonical pin order without fabricating a dialog row."""
    channel_id = 77777
    dialog_id = get_peer_id(PeerChannel(channel_id))
    _enroll_synced(sync_db, dialog_id)
    # No dialogs row

    upd = UpdateDialogPinned(
        peer=DialogPeer(peer=PeerChannel(channel_id=channel_id)),
        pinned=True,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_dialog_pinned(upd)  # must not raise

    assert _dialogs_count(sync_db) == 0
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0"
    ).fetchall() == [(dialog_id, 0)]


@pytest.mark.asyncio
async def test_update_pinned_dialogs_with_order_rewrites_full_set(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: non-empty order list pins listed dialogs and unpins others."""
    # Three dialogs: A and B pinned, C not pinned
    id_a = get_peer_id(PeerUser(user_id=111))
    id_b = get_peer_id(PeerChannel(channel_id=222))
    id_c = get_peer_id(PeerChannel(channel_id=333))

    for did in [id_a, id_b, id_c]:
        _enroll_synced(sync_db, did)
    _insert_dialog(sync_db, id_a, pinned=1, snapshot_at=1)
    _insert_dialog(sync_db, id_b, pinned=1, snapshot_at=1)
    _insert_dialog(sync_db, id_c, pinned=0, snapshot_at=1)

    # order: A and C are pinned; B is no longer pinned
    upd = UpdatePinnedDialogs(
        folder_id=None,
        order=[
            DialogPeer(peer=PeerUser(user_id=111)),
            DialogPeer(peer=PeerChannel(channel_id=333)),
        ],
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    for did in [id_a, id_b, id_c]:
        mgr._synced_dialog_ids.add(did)
    await mgr.on_raw_dialog_pinned(upd)

    assert _dialog_row(sync_db, id_a)["pinned"] == 1
    assert _dialog_row(sync_db, id_b)["pinned"] == 0
    assert _dialog_row(sync_db, id_c)["pinned"] == 1


@pytest.mark.asyncio
async def test_update_pinned_dialogs_with_empty_order_clears_all_pins(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: empty order list unpins all — uses _CLEAR_ALL_PINS_SQL (no NOT IN ())."""
    id_a = get_peer_id(PeerChannel(channel_id=444))
    id_b = get_peer_id(PeerChannel(channel_id=555))

    for did in [id_a, id_b]:
        _enroll_synced(sync_db, did)
        _insert_dialog(sync_db, did, pinned=1, snapshot_at=1)

    upd = UpdatePinnedDialogs(folder_id=None, order=[])
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    for did in [id_a, id_b]:
        mgr._synced_dialog_ids.add(did)
    await mgr.on_raw_dialog_pinned(upd)

    assert _dialog_row(sync_db, id_a)["pinned"] == 0
    assert _dialog_row(sync_db, id_b)["pinned"] == 0


@pytest.mark.asyncio
async def test_update_pinned_dialogs_with_order_none_is_noop(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: order=None means no actionable data — row state preserved."""
    dialog_id = get_peer_id(PeerChannel(channel_id=666))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, pinned=1, snapshot_at=42)

    upd = UpdatePinnedDialogs(folder_id=None, order=None)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_dialog_pinned(upd)

    row = _dialog_row(sync_db, dialog_id)
    assert row["pinned"] == 1
    assert row["snapshot_at"] == 42  # unchanged


@pytest.mark.asyncio
async def test_realtime_main_pin_order_replaces_published_pin_order(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    first = get_peer_id(PeerUser(user_id=701))
    second = get_peer_id(PeerUser(user_id=702))
    for dialog_id in (first, second):
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    sync_db.execute(
        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (0,?,0)", (second,)
    )
    sync_db.execute("UPDATE dialog_directory_state SET status='in_progress',generation=9")
    update = UpdatePinnedDialogs(
        folder_id=None,
        order=[DialogPeer(peer=PeerUser(user_id=702)), DialogPeer(peer=PeerUser(user_id=701))],
    )
    sync_db.commit()
    await _make_manager(mock_client, sync_db, shutdown_event).on_raw_dialog_pinned(update)
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
    ).fetchall() == [(second, 0), (first, 1)]
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_pins WHERE generation=9 AND folder_id=0 ORDER BY position"
    ).fetchall() == [(second, 0), (first, 1)]


@pytest.mark.asyncio
async def test_realtime_single_pin_delta_preserves_active_generation_pins(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    acquired = [get_peer_id(PeerUser(user_id=user_id)) for user_id in range(741, 746)]
    new_pin = get_peer_id(PeerUser(user_id=746))
    for dialog_id in [*acquired, new_pin]:
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    sync_db.execute(
        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (0,?,0)",
        (acquired[0],),
    )
    sync_db.execute("UPDATE dialog_directory_state SET status='in_progress',generation=9")
    sync_db.executemany(
        "INSERT INTO dialog_directory_pins(generation,folder_id,dialog_id,position) VALUES (9,0,?,?)",
        [(dialog_id, position) for position, dialog_id in enumerate(acquired)],
    )
    sync_db.commit()

    manager = _make_manager(mock_client, sync_db, shutdown_event)
    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=746)), pinned=True, folder_id=None)
    )
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_pins WHERE generation=9 AND folder_id=0 ORDER BY position"
    ).fetchall() == [(new_pin, 0), *[(dialog_id, position + 1) for position, dialog_id in enumerate(acquired)]]

    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=743)), pinned=False, folder_id=None)
    )
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_pins WHERE generation=9 AND folder_id=0 ORDER BY position"
    ).fetchall() == [
        (new_pin, 0),
        (acquired[0], 1),
        (acquired[1], 2),
        (acquired[3], 3),
        (acquired[4], 4),
    ]


@pytest.mark.asyncio
async def test_realtime_single_pin_toggle_preserves_existing_published_order(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    first = get_peer_id(PeerUser(user_id=711))
    second = get_peer_id(PeerUser(user_id=712))
    third = get_peer_id(PeerUser(user_id=713))
    for dialog_id in (first, second, third):
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    sync_db.executemany(
        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (0,?,?)",
        [(first, 0), (second, 1)],
    )
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    sync_db.commit()
    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=713)), pinned=True, folder_id=None)
    )
    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=711)), pinned=False, folder_id=None)
    )
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
    ).fetchall() == [(third, 0), (second, 1)]


@pytest.mark.asyncio
async def test_realtime_archive_single_pin_toggle_preserves_main_pin(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    main_dialog = get_peer_id(PeerUser(user_id=721))
    archive_dialog = get_peer_id(PeerUser(user_id=722))
    for dialog_id, pinned in ((main_dialog, 1), (archive_dialog, 0)):
        _insert_dialog(sync_db, dialog_id, pinned=pinned, snapshot_at=1)
    sync_db.executemany(
        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (?,?,?)",
        [(0, main_dialog, 0), (1, archive_dialog, 0)],
    )
    manager = _make_manager(mock_client, sync_db, shutdown_event)

    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=722)), pinned=True, folder_id=1)
    )
    await manager.on_raw_dialog_pinned(
        UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=721)), pinned=False, folder_id=1)
    )

    assert _dialog_row(sync_db, main_dialog)["pinned"] == 1
    assert _dialog_row(sync_db, archive_dialog)["pinned"] == 0
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
    ).fetchall() == [(main_dialog, 0)]
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=1 ORDER BY position"
    ).fetchall() == [(archive_dialog, 0)]


@pytest.mark.asyncio
async def test_realtime_archive_pin_rewrite_preserves_main_pin_and_scope(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    main_dialog = get_peer_id(PeerUser(user_id=731))
    old_archive_dialog = get_peer_id(PeerUser(user_id=732))
    new_archive_dialog = get_peer_id(PeerUser(user_id=733))
    for dialog_id, pinned in ((main_dialog, 1), (old_archive_dialog, 0), (new_archive_dialog, 0)):
        _insert_dialog(sync_db, dialog_id, pinned=pinned, snapshot_at=1)
    sync_db.executemany(
        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (?,?,?)",
        [(0, main_dialog, 0), (1, old_archive_dialog, 0)],
    )

    sync_db.commit()
    await _make_manager(mock_client, sync_db, shutdown_event).on_raw_dialog_pinned(
        UpdatePinnedDialogs(
            folder_id=1,
            order=[DialogPeer(peer=PeerUser(user_id=733))],
        )
    )

    assert _dialog_row(sync_db, main_dialog)["pinned"] == 1
    assert _dialog_row(sync_db, old_archive_dialog)["pinned"] == 0
    assert _dialog_row(sync_db, new_archive_dialog)["pinned"] == 0
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
    ).fetchall() == [(main_dialog, 0)]
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=1 ORDER BY position"
    ).fetchall() == [(new_archive_dialog, 0)]


@pytest.mark.asyncio
async def test_update_dialog_unread_mark_sets_needs_refresh(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-01: UpdateDialogUnreadMark sets needs_refresh=1."""
    user_id = 12345
    dialog_id = get_peer_id(PeerUser(user_id=user_id))  # positive int for DM
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, needs_refresh=0, snapshot_at=1)

    upd = UpdateDialogUnreadMark(
        peer=DialogPeer(peer=PeerUser(user_id=user_id)),
        unread=True,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_dialog_pinned(upd)

    row = _dialog_row(sync_db, dialog_id)
    assert row["needs_refresh"] == 1
    assert sync_db.execute("SELECT unread_mark FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (1,)


@pytest.mark.asyncio
async def test_update_dialog_unread_mark_false_is_exact_and_does_not_unhide(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    user_id = 54321
    dialog_id = get_peer_id(PeerUser(user_id=user_id))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, needs_refresh=0, snapshot_at=1)
    sync_db.execute("UPDATE dialogs SET unread_mark=1 WHERE dialog_id=?", (dialog_id,))
    sync_db.commit()

    upd = UpdateDialogUnreadMark(
        peer=DialogPeer(peer=PeerUser(user_id=user_id)),
        unread=False,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    await mgr.on_raw_dialog_pinned(upd)

    row = sync_db.execute(
        "SELECT unread_mark, unread_mark_observed_at FROM dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone()
    assert row[0] == 0
    assert row[1] is not None


@pytest.mark.asyncio
async def test_realtime_unread_mark_writes_one_only_when_rule_one_holds(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """UpdateDialogUnreadMark writes dialog_directory_facts.unread=1 when rule 1 holds and never 0."""
    read_id, mentioned_id, unseen_id, unobserved_id = (
        get_peer_id(PeerUser(user_id=user_id)) for user_id in (7001, 7002, 7003, 7004)
    )
    for dialog_id in (read_id, mentioned_id, unseen_id, unobserved_id):
        _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    # The fourth dialog keeps the never-observed facts (count NULL, mark NULL, mentions 0).
    sync_db.execute(
        "UPDATE dialogs SET unread_count=0,unread_mark=0 WHERE dialog_id IN (?,?,?)", (read_id, mentioned_id, unseen_id)
    )
    sync_db.execute("UPDATE dialogs SET unread_mentions_count=2 WHERE dialog_id=?", (mentioned_id,))
    sync_db.execute("INSERT INTO dialog_directory_facts(dialog_id,unread,observed_at) VALUES (?,1,1)", (read_id,))
    sync_db.commit()
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr.bind_demand_sink(MagicMock())

    for user_id in (7001, 7002, 7003, 7004):
        await mgr.on_raw_dialog_pinned(
            UpdateDialogUnreadMark(peer=DialogPeer(peer=PeerUser(user_id=user_id)), unread=False)
        )

    # (count=0, mark=0, mentions=0) over a prior unread=1: the 1 stays, 0 is never written.
    assert sync_db.execute("SELECT unread FROM dialog_directory_facts WHERE dialog_id=?", (read_id,)).fetchone() == (1,)
    # mentions=2 makes rule 1 hold, so the row is created with 1.
    assert sync_db.execute(
        "SELECT unread FROM dialog_directory_facts WHERE dialog_id=?", (mentioned_id,)
    ).fetchone() == (1,)
    # rule 1 false (0, 0, 0), and rule 1 unknown (count never observed; the mark update makes it NULL/0/0),
    # without a prior row: no row is created.
    assert sync_db.execute(
        "SELECT COUNT(*) FROM dialog_directory_facts WHERE dialog_id IN (?,?)", (unseen_id, unobserved_id)
    ).fetchone() == (0,)


def test_inbox_read_fact_writes_one_only_when_rule_one_holds(sync_db: _SQLiteConnection) -> None:
    """_apply_inbox_read_fact writes dialog_directory_facts.unread=1 when rule 1 holds and never 0."""
    from mcp_telegram.sync_transactions import write_transaction

    read_id, mentioned_id, unseen_id, unobserved_id = (
        get_peer_id(PeerUser(user_id=user_id)) for user_id in (7101, 7102, 7103, 7104)
    )
    for dialog_id in (read_id, mentioned_id, unseen_id, unobserved_id):
        _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    # The fourth dialog keeps the never-observed facts (count NULL, mark NULL, mentions 0).
    sync_db.execute(
        "UPDATE dialogs SET unread_count=5,unread_mark=0 WHERE dialog_id IN (?,?,?)", (read_id, mentioned_id, unseen_id)
    )
    sync_db.execute("UPDATE dialogs SET unread_mentions_count=2 WHERE dialog_id=?", (mentioned_id,))
    sync_db.execute("INSERT INTO dialog_directory_facts(dialog_id,unread,observed_at) VALUES (?,1,1)", (read_id,))
    sync_db.commit()

    for dialog_id in (read_id, mentioned_id, unseen_id):
        with write_transaction(sync_db):
            _apply_inbox_read_fact(sync_db, dialog_id, max_id=10, unread_count=0, observed_at=100)
    # An update that carries no unread count leaves the never-observed facts alone.
    with write_transaction(sync_db):
        _apply_inbox_read_fact(sync_db, unobserved_id, max_id=10, unread_count=None, observed_at=100)

    # (count=0, mark=0, mentions=0) over a prior unread=1: the 1 stays, 0 is never written.
    assert sync_db.execute("SELECT unread FROM dialog_directory_facts WHERE dialog_id=?", (read_id,)).fetchone() == (1,)
    # mentions=2 makes rule 1 hold, so the row is created with 1.
    assert sync_db.execute(
        "SELECT unread FROM dialog_directory_facts WHERE dialog_id=?", (mentioned_id,)
    ).fetchone() == (1,)
    # rule 1 false (0, 0, 0), and rule 1 unknown (count and mark never observed), without a prior row:
    # no row is created.
    assert sync_db.execute(
        "SELECT COUNT(*) FROM dialog_directory_facts WHERE dialog_id IN (?,?)", (unseen_id, unobserved_id)
    ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_realtime_identity_and_mute_update_only_their_canonical_bundles(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67890
    _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    sync_db.execute(
        "UPDATE dialogs SET name='Old',type='user',username='old',identity_complete=1,"
        "identity_source='directory',identity_observed_at=10 WHERE dialog_id=?",
        (dialog_id,),
    )
    sync_db.execute(
        "INSERT INTO entities(id,type,name,username,name_normalized,updated_at) VALUES (?,?,?,?,?,?)",
        (dialog_id, "user", "Old", "old", "old", 10),
    )
    presence_revision = sync_db.execute("SELECT revision FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone()[0]
    sync_db.commit()
    mgr = _make_manager(mock_client, sync_db, shutdown_event)

    await mgr.on_raw_identity_or_notify(UpdateUserName(dialog_id, "New", "Name", [Username("new", active=True)]))
    assert sync_db.execute(
        "SELECT revision,identity_revision FROM dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (
        presence_revision,
        1,
    )
    await mgr.on_raw_identity_or_notify(
        UpdateNotifySettings(
            NotifyPeer(PeerUser(dialog_id)),
            PeerNotifySettings(mute_until=datetime(2026, 1, 1, tzinfo=UTC)),
        )
    )

    assert sync_db.execute(
        "SELECT name,username,type,identity_complete,identity_source,identity_observed_at FROM dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone() == ("New Name", "new", "user", 0, "mixed", 10)
    assert sync_db.execute(
        "SELECT mute_until FROM dialog_directory_facts WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (1_767_225_600,)
    assert sync_db.execute("SELECT name,username,type FROM entities WHERE id=?", (dialog_id,)).fetchone() == (
        "New Name",
        "new",
        "user",
    )


@pytest.mark.asyncio
async def test_username_only_realtime_update_preserves_canonical_name_and_type(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67892
    _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    sync_db.execute(
        "INSERT INTO entities(id,type,name,username,name_normalized,updated_at) VALUES (?,?,?,?,?,?)",
        (dialog_id, "service", "Known Name", "old", "known name", 10),
    )
    sync_db.execute("UPDATE dialogs SET name='Known Name',type='service' WHERE dialog_id=?", (dialog_id,))
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager._update_realtime_username(
        sync_db, SimpleNamespace(user_id=dialog_id, usernames=[Username("new", active=True)]), now=100
    )
    assert sync_db.execute("SELECT name,username,type FROM entities WHERE id=?", (dialog_id,)).fetchone() == (
        "Known Name",
        "new",
        "service",
    )
    assert sync_db.execute("SELECT name,username,type FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "Known Name",
        "new",
        "service",
    )


@pytest.mark.asyncio
async def test_realtime_username_clear_is_authoritative_without_changing_presence_fence(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67894
    _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    sync_db.execute(
        "UPDATE dialogs SET name='Known Name',type='user',username='old',identity_complete=1,"
        "identity_source='directory',identity_observed_at=10 WHERE dialog_id=?",
        (dialog_id,),
    )
    sync_db.execute(
        "INSERT INTO entities(id,type,name,username,name_normalized,updated_at) VALUES (?,?,?,?,?,?)",
        (dialog_id, "user", "Known Name", "old", "known name", 10),
    )
    presence_revision = sync_db.execute("SELECT revision FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone()[0]
    sync_db.commit()

    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager._update_realtime_username(sync_db, SimpleNamespace(user_id=dialog_id, usernames=[]), now=20)

    assert sync_db.execute(
        "SELECT name,username,type,identity_complete FROM dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == ("Known Name", None, "user", 0)
    assert sync_db.execute(
        "SELECT revision,identity_revision FROM dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (presence_revision, 1)


@pytest.mark.asyncio
async def test_realtime_identity_write_carries_profile_revision_past_old_cursor(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67893
    repo = EntityProfileRepository(sync_db, section_ttl_seconds=300)
    repo.save_core({"id": dialog_id, "type": "user", "name": "Old", "username": "old"}, now=1)
    sync_db.execute(
        "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_revision) VALUES (?,?,?,?)",
        (dialog_id, '{"id": 67893, "type": "user"}', 1, 0),
    )
    sync_db.commit()
    repo.mark_pending(dialog_id, now=1)
    old_cursor = repo.next_due_refresh(now=1)
    assert old_cursor is not None
    manager = _make_manager(mock_client, sync_db, shutdown_event)

    manager._update_realtime_username(
        sync_db, SimpleNamespace(user_id=dialog_id, usernames=[Username("new", active=True)]), now=2
    )

    assert sync_db.execute(
        "SELECT profile_revision FROM entity_details WHERE entity_id=?", (dialog_id,)
    ).fetchone() == (1,)
    assert sync_db.execute(
        "SELECT profile_revision FROM entity_profile_refresh_state WHERE entity_id=?", (dialog_id,)
    ).fetchone() == (1,)
    assert not repo.commit_section(old_cursor, EntitySectionCommit({"about": "stale"}), now=2)
    current = repo.next_due_refresh(now=2)
    assert current is not None and current.profile_revision == 1
    assert repo.commit_section(current, EntitySectionCommit({"about": "fresh"}), now=2)


@pytest.mark.asyncio
async def test_dm_identity_write_carries_profile_revision_past_old_cursor(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67894
    repo = EntityProfileRepository(sync_db, section_ttl_seconds=300)
    repo.save_core({"id": dialog_id, "type": "user", "name": "Old", "username": "old"}, now=1)
    sync_db.execute(
        "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_revision) VALUES (?,?,?,?)",
        (dialog_id, '{"id": 67894, "type": "user"}', 1, 0),
    )
    sync_db.commit()
    repo.mark_pending(dialog_id, now=1)
    old_cursor = repo.next_due_refresh(now=1)
    assert old_cursor is not None
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.bind_demand_sink(MagicMock())

    assert await manager._auto_enroll_dm(
        dialog_id,
        sender=SimpleNamespace(first_name="Fresh", last_name="Person", username="fresh"),
        observed_at=2,
    )

    assert sync_db.execute(
        "SELECT profile_revision FROM entity_details WHERE entity_id=?", (dialog_id,)
    ).fetchone() == (1,)
    assert sync_db.execute(
        "SELECT profile_revision FROM entity_profile_refresh_state WHERE entity_id=?", (dialog_id,)
    ).fetchone() == (1,)
    assert not repo.commit_section(old_cursor, EntitySectionCommit({"about": "stale"}), now=2)
    current = repo.next_due_refresh(now=2)
    assert current is not None and current.profile_revision == 1
    assert repo.commit_section(current, EntitySectionCommit({"about": "fresh"}), now=2)


@pytest.mark.asyncio
async def test_username_update_with_null_aliases_still_applies_authoritative_fields(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    dialog_id = 67891
    _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    sync_db.execute("UPDATE dialogs SET name='Old',type='user',username='old' WHERE dialog_id=?", (dialog_id,))
    sync_db.commit()

    await _make_manager(mock_client, sync_db, shutdown_event).on_raw_identity_or_notify(
        UpdateUserName(dialog_id, "New", "Name", None)
    )

    assert sync_db.execute("SELECT name,username FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "New Name",
        None,
    )


# ---------------------------------------------------------------------------
# EVENTS-02: still_unread_count persisted as an exact Telegram fact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_read_history_inbox_logs_still_unread_count(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """EVENTS-02: UpdateReadHistoryInbox logs still_unread_count via structured log."""
    # UpdateReadHistoryInbox.peer is TypePeer directly (not DialogPeer wrapper).
    dialog_id = get_peer_id(PeerChannel(channel_id=9999))
    _enroll_synced(sync_db, dialog_id)

    upd = UpdateReadHistoryInbox(
        peer=PeerChannel(channel_id=9999),
        max_id=42,
        still_unread_count=7,
        pts=100,
        pts_count=1,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)

    with caplog.at_level(logging.DEBUG, logger="mcp_telegram.event_handlers"):
        await mgr.on_raw_inbox_read(cast(_InboxReadUpdateLike, upd))

    assert any("still_unread_count=7" in r.message for r in caplog.records)
    row = cast(
        tuple[int, int, int | None],
        sync_db.execute(
            "SELECT dialogs.unread_count, dialogs.unread_count_observed_at, synced_dialogs.read_inbox_max_id "
            "FROM dialogs JOIN synced_dialogs USING(dialog_id) WHERE dialogs.dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    assert row[0] == 7 and row[1] is not None and row[2] == 42
    # last_event_at should be advanced
    assert _last_event_at(sync_db, dialog_id) is not None
    trace = sync_db.execute(
        "SELECT kind, operation_id, outcome, payload_json FROM runtime_observations WHERE dialog_id=? ORDER BY id",
        (dialog_id,),
    ).fetchall()
    assert [item[0] for item in trace] == ["telegram.inbox_read_received", "sync.inbox_read_finished"]
    assert trace[0][1] == trace[1][1]
    assert trace[1][2] == "applied"
    assert '"cursor_after":42' in trace[1][3]


@pytest.mark.asyncio
async def test_update_read_channel_inbox_extracts_dialog_id_via_peer_channel(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """EVENTS-02: UpdateReadChannelInbox derives dialog_id via PeerChannel.

    Effective dialog_id must match -100XXXXXXXXX form.
    """
    channel_id = 1234567890
    dialog_id = get_peer_id(PeerChannel(channel_id))  # negative -100... shape
    assert dialog_id < 0, f"Expected negative dialog_id for channel, got {dialog_id}"

    _enroll_synced(sync_db, dialog_id)

    upd = UpdateReadChannelInbox(
        channel_id=channel_id,
        max_id=55,
        still_unread_count=3,
        pts=200,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)

    with caplog.at_level(logging.DEBUG, logger="mcp_telegram.event_handlers"):
        await mgr.on_raw_inbox_read(cast(_ChannelInboxReadUpdateLike, upd))

    assert any("still_unread_count=3" in r.message for r in caplog.records)
    assert sync_db.execute(
        "SELECT read_inbox_max_id FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (55,)


@pytest.mark.asyncio
async def test_raw_channel_inbox_read_cursor_is_monotonic(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A late raw channel read update cannot regress the local cursor."""
    channel_id = 1234567891
    dialog_id = get_peer_id(PeerChannel(channel_id))
    _enroll_synced(sync_db, dialog_id)
    sync_db.execute("UPDATE synced_dialogs SET read_inbox_max_id=100 WHERE dialog_id=?", (dialog_id,))
    sync_db.commit()

    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    await mgr.on_raw_inbox_read(
        cast(
            _ChannelInboxReadUpdateLike,
            UpdateReadChannelInbox(
                channel_id=channel_id,
                max_id=55,
                still_unread_count=3,
                pts=201,
                folder_id=None,
            ),
        )
    )

    assert sync_db.execute(
        "SELECT read_inbox_max_id FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (100,)


@pytest.mark.asyncio
async def test_raw_inbox_read_missing_max_id_does_not_fabricate_cursor(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """An incomplete raw update is ignored without applying partial read state."""
    dialog_id = get_peer_id(PeerChannel(channel_id=99991))
    _enroll_synced(sync_db, dialog_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)

    upd = UpdateReadHistoryInbox(
        peer=PeerChannel(channel_id=99991),
        max_id=None,
        still_unread_count=0,
        pts=202,
        pts_count=1,
        folder_id=None,
    )
    await mgr.on_raw_inbox_read(cast(_InboxReadUpdateLike, upd))

    assert sync_db.execute(
        "SELECT read_inbox_max_id FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (None,)
    assert sync_db.execute("SELECT unread_count FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_count", [True, 1.5, "1", -1])
async def test_raw_inbox_read_invalid_unread_count_applies_cursor_only(
    invalid_count: object,
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """A valid cursor survives malformed optional unread metadata."""
    dialog_id = get_peer_id(PeerChannel(channel_id=99992))
    _enroll_synced(sync_db, dialog_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)

    upd = UpdateReadHistoryInbox(
        peer=PeerChannel(channel_id=99992),
        max_id=42,
        still_unread_count=cast(int, invalid_count),
        pts=203,
        pts_count=1,
        folder_id=None,
    )
    await mgr.on_raw_inbox_read(cast(_InboxReadUpdateLike, upd))

    assert (
        sync_db.execute(
            "SELECT read_inbox_max_id, last_event_at FROM synced_dialogs WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone()[0]
        == 42
    )
    assert sync_db.execute("SELECT unread_count FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (None,)


@pytest.mark.asyncio
async def test_update_read_history_inbox_persists_unenrolled_dialog(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Raw unread facts persist even when the dialog is not sync-enrolled."""
    dialog_id = get_peer_id(PeerChannel(channel_id=88888))
    # NOT enrolled

    upd = UpdateReadHistoryInbox(
        peer=PeerChannel(channel_id=88888),
        max_id=1,
        still_unread_count=0,
        pts=10,
        pts_count=1,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)

    with caplog.at_level(logging.DEBUG, logger="mcp_telegram.event_handlers"):
        await mgr.on_raw_inbox_read(cast(_InboxReadUpdateLike, upd))

    assert any("still_unread_count=0" in r.message for r in caplog.records)
    row = cast(
        tuple[int, int],
        sync_db.execute("SELECT unread_count, needs_refresh FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone(),
    )
    assert row == (0, 1)


# ---------------------------------------------------------------------------
# EVENTS-03: dirty flag (UpdateChannel / UpdateChat) — UPDATE-only, gated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_channel_sets_needs_refresh(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-03: UpdateChannel sets dialogs.needs_refresh=1 and advances snapshot_at."""
    channel_id = 123456789
    dialog_id = get_peer_id(PeerChannel(channel_id))
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, needs_refresh=0, snapshot_at=1)

    upd = UpdateChannel(channel_id=channel_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_channel_chat_update(cast(_ChannelChatUpdateLike, upd))

    row = _dialog_row(sync_db, dialog_id)
    assert row["needs_refresh"] == 1
    assert row["snapshot_at"] > 1


@pytest.mark.asyncio
async def test_update_chat_sets_needs_refresh(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-03: UpdateChat sets dialogs.needs_refresh=1 via PeerChat(chat_id)."""
    chat_id = 678
    dialog_id = get_peer_id(PeerChat(chat_id))
    assert dialog_id < 0, f"PeerChat should produce negative id, got {dialog_id}"

    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, needs_refresh=0, snapshot_at=1)

    upd = UpdateChat(chat_id=chat_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_channel_chat_update(cast(_ChatUpdateLike, upd))

    row = _dialog_row(sync_db, dialog_id)
    assert row["needs_refresh"] == 1


@pytest.mark.asyncio
async def test_update_channel_unknown_dialog_is_noop(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-03: unenrolled dialog — handler runs without exception, no SQL UPDATE."""
    channel_id = 55555
    dialog_id = get_peer_id(PeerChannel(channel_id))
    # NOT enrolled in _synced_dialog_ids

    upd = UpdateChannel(channel_id=channel_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    await mgr.on_raw_channel_chat_update(cast(_ChannelChatUpdateLike, upd))  # must not raise


@pytest.mark.asyncio
async def test_update_channel_missing_dialogs_row_is_noop(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-03: enrolled but NO dialogs row — handler runs without exception, no INSERT."""
    channel_id = 66666
    dialog_id = get_peer_id(PeerChannel(channel_id))
    _enroll_synced(sync_db, dialog_id)
    # No dialogs row

    count_before = _dialogs_count(sync_db)
    upd = UpdateChannel(channel_id=channel_id)
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    mgr._synced_dialog_ids.add(dialog_id)
    await mgr.on_raw_channel_chat_update(cast(_ChannelChatUpdateLike, upd))  # must not raise

    assert _dialogs_count(sync_db) == count_before  # no INSERT


# ---------------------------------------------------------------------------
# EVENTS-04: last_message_at monotonic writeback in on_new_message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_new_message_advances_last_message_at(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-04: on_new_message sets dialogs.last_message_at from msg.date."""
    from datetime import UTC, datetime

    dialog_id = 268071163
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, last_message_at=None, snapshot_at=1)

    # build_mock_message uses date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    # = 1704110400
    expected_ts = int(datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC).timestamp())
    msg = build_mock_message(id=1, text="hello")
    event = cast(
        _NewMessageEvent,
        SimpleNamespace(
            chat_id=dialog_id,
            message=msg,
            is_private=False,
            get_sender=AsyncMock(return_value=None),
        ),
    )

    # Mock message persistence while exercising metadata projection.
    import unittest.mock as mock

    with (
        mock.patch("mcp_telegram.event_handlers.insert_messages_with_fts"),
    ):
        mgr = _make_manager(mock_client, sync_db, shutdown_event)
        mgr._synced_dialog_ids.add(dialog_id)
        await mgr.on_new_message(event)

    row = _dialog_row(sync_db, dialog_id)
    assert row["last_message_at"] == expected_ts


@pytest.mark.asyncio
async def test_on_new_message_does_not_regress_last_message_at(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-04: older msg.date does NOT decrease dialogs.last_message_at."""
    dialog_id = 268071163
    future_ts = 2_000_000_000
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id, last_message_at=future_ts, snapshot_at=1)

    # build_mock_message has date=2024-01-01 which is < future_ts
    msg = build_mock_message(id=2, text="old")
    event = cast(
        _NewMessageEvent,
        SimpleNamespace(chat_id=dialog_id, message=msg, is_private=False, get_sender=AsyncMock(return_value=None)),
    )

    import unittest.mock as mock

    with (
        mock.patch("mcp_telegram.event_handlers.insert_messages_with_fts"),
    ):
        mgr = _make_manager(mock_client, sync_db, shutdown_event)
        mgr._synced_dialog_ids.add(dialog_id)
        await mgr.on_new_message(event)

    row = _dialog_row(sync_db, dialog_id)
    assert row["last_message_at"] == future_ts  # unchanged


@pytest.mark.asyncio
async def test_on_new_message_missing_dialogs_row_is_noop(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """EVENTS-04: synced_dialogs row exists but NO dialogs row — no INSERT into dialogs."""
    dialog_id = 268071163
    _enroll_synced(sync_db, dialog_id)
    # No dialogs row

    count_before = _dialogs_count(sync_db)
    msg = build_mock_message(id=3, text="new")
    event = cast(
        _NewMessageEvent,
        SimpleNamespace(chat_id=dialog_id, message=msg, is_private=False, get_sender=AsyncMock(return_value=None)),
    )

    import unittest.mock as mock

    with (
        mock.patch("mcp_telegram.event_handlers.insert_messages_with_fts"),
    ):
        mgr = _make_manager(mock_client, sync_db, shutdown_event)
        mgr._synced_dialog_ids.add(dialog_id)
        await mgr.on_new_message(event)  # must not raise

    assert _dialogs_count(sync_db) == count_before  # no INSERT


# ---------------------------------------------------------------------------
# Registration symmetry
# ---------------------------------------------------------------------------


def test_register_attaches_three_new_handlers(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Dialog, scheduled, and topic handlers bring the registration total to 14."""
    mgr = event_manager(mock_client, sync_db, shutdown_event)
    mgr.register()
    assert mock_client.add_event_handler.call_count == 15


def test_unregister_detaches_all_new_handlers(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Every handler attached by register() is detached by unregister()."""
    mgr = event_manager(mock_client, sync_db, shutdown_event)
    mgr.register()
    mgr.unregister()

    add_calls = {c.args[0] for c in mock_client.add_event_handler.call_args_list if c.args}
    rm_calls = {c.args[0] for c in mock_client.remove_event_handler.call_args_list if c.args}
    assert add_calls == rm_calls


# ---------------------------------------------------------------------------
# UPDATE-only invariant: no handler inserts into dialogs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_unread_handlers_do_not_insert_into_dialogs_table(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    """Non-unread handlers remain UPDATE-only; raw unread metadata may create a thin row.

    This test covers:
    - UpdateDialogPinned on missing rows (unenrolled)
    - UpdateChannel on missing rows (unenrolled)
    - UpdateReadHistoryInbox on missing rows (unenrolled, thin-row creation)
    - on_new_message on missing dialogs row (enrolled in synced_dialogs only)
    """
    assert _dialogs_count(sync_db) == 0

    channel_id = 11111
    dialog_id = get_peer_id(PeerChannel(channel_id))

    # Test 1: UpdateDialogPinned — unenrolled
    upd_pin = UpdateDialogPinned(
        peer=DialogPeer(peer=PeerChannel(channel_id=channel_id)),
        pinned=True,
        folder_id=None,
    )
    mgr = _make_manager(mock_client, sync_db, shutdown_event)
    await mgr.on_raw_dialog_pinned(upd_pin)
    assert _dialogs_count(sync_db) == 0

    # Test 2: UpdateChannel — unenrolled
    upd_ch = UpdateChannel(channel_id=channel_id)
    await mgr.on_raw_channel_chat_update(cast(_ChannelChatUpdateLike, upd_ch))
    assert _dialogs_count(sync_db) == 0

    # Test 3: UpdateReadHistoryInbox — unenrolled
    upd_read = UpdateReadHistoryInbox(
        peer=PeerChannel(channel_id=channel_id),
        max_id=1,
        still_unread_count=0,
        pts=10,
        pts_count=1,
        folder_id=None,
    )
    await mgr.on_raw_inbox_read(cast(_InboxReadUpdateLike, upd_read))
    assert _dialogs_count(sync_db) == 1
    assert sync_db.execute(
        "SELECT needs_refresh, snapshot_at, unread_count FROM dialogs WHERE dialog_id=?", (dialog_id,)
    ).fetchone() == (1, None, 0)

    # Test 4: on_new_message — enrolled in synced_dialogs but NO dialogs row
    _enroll_synced(sync_db, dialog_id)
    mgr._synced_dialog_ids.add(dialog_id)
    msg = build_mock_message(id=1, text="hello")
    event = cast(
        _NewMessageEvent,
        SimpleNamespace(chat_id=dialog_id, message=msg, is_private=False, get_sender=None),
    )

    import unittest.mock as mock

    with (
        mock.patch("mcp_telegram.event_handlers.insert_messages_with_fts"),
    ):
        await mgr.on_new_message(event)

    assert _dialogs_count(sync_db) == 1  # raw metadata may create a thin row


@pytest.mark.asyncio
async def test_retained_pin_deltas_preserve_other_peers_and_order(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context

    manager = _make_manager(mock_client, sync_db, shutdown_event)
    for dialog_id in (9101, 9102):
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    publications: list[list[tuple[int]]] = []
    for order, dialog_id, pinned in ((20, 9102, True), (10, 9101, True), (30, 9101, False), (10, 9101, True)):
        with delivered_update_context(DeliveredUpdate(order, 100, order)):
            manager._update_dialog_pinned(
                sync_db,
                UpdateDialogPinned(
                    peer=DialogPeer(peer=PeerUser(user_id=dialog_id)),
                    pinned=pinned,
                    folder_id=None,
                ),
                100,
            )
        publications.append(
            sync_db.execute("SELECT dialog_id FROM dialog_directory_published_pins ORDER BY position").fetchall()
        )
    assert publications == [[(9102,)], [(9102,), (9101,)], [(9102,)], [(9102,)]]
    assert sync_db.execute("SELECT dialog_id,pinned FROM dialogs ORDER BY dialog_id").fetchall() == [
        (9101, 0),
        (9102, 1),
    ]
    assert sync_db.execute("SELECT dialog_id FROM dialog_directory_published_pins").fetchall() == [(9102,)]


@pytest.mark.asyncio
async def test_retained_pin_fullset_preserves_newer_delta_and_fences_unknown_old_peer(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context

    manager = _make_manager(mock_client, sync_db, shutdown_event)
    for dialog_id in (9201, 9202, 9203):
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    with delivered_update_context(DeliveredUpdate(30, 100, 30)):
        manager._update_dialog_pinned(
            sync_db,
            UpdateDialogPinned(
                peer=DialogPeer(peer=PeerUser(user_id=9202)),
                pinned=True,
                folder_id=None,
            ),
            100,
        )
    with delivered_update_context(DeliveredUpdate(20, 100, 20)):
        manager._rewrite_pinned_dialogs(
            sync_db,
            UpdatePinnedDialogs(
                order=[DialogPeer(peer=PeerUser(user_id=9201))],
                folder_id=None,
            ),
            100,
        )
    with delivered_update_context(DeliveredUpdate(10, 100, 10)):
        manager._update_dialog_pinned(
            sync_db,
            UpdateDialogPinned(
                peer=DialogPeer(peer=PeerUser(user_id=9203)),
                pinned=True,
                folder_id=None,
            ),
            100,
        )
    assert sync_db.execute("SELECT dialog_id FROM dialog_directory_published_pins ORDER BY position").fetchall() == [
        (9202,),
        (9201,),
    ]
    assert sync_db.execute("SELECT dialog_id,pinned FROM dialogs ORDER BY dialog_id").fetchall() == [
        (9201, 1),
        (9202, 1),
        (9203, 0),
    ]


def test_unread_field_orders_are_independent_and_reject_same_second_replay(sync_db: _SQLiteConnection) -> None:
    from mcp_telegram.sync_transactions import write_transaction
    from mcp_telegram.unread_state import apply_unread_facts

    _insert_dialog(sync_db, 9301, snapshot_at=1)
    with write_transaction(sync_db):
        apply_unread_facts(sync_db, 9301, observed_at=100, unread_count=5, observation_order=20)
        apply_unread_facts(sync_db, 9301, observed_at=100, unread_mark=True, observation_order=10)
        apply_unread_facts(sync_db, 9301, observed_at=100, unread_count=1, observation_order=10)
    assert sync_db.execute("SELECT unread_count,unread_mark FROM dialogs WHERE dialog_id=9301").fetchone() == (5, 1)


@pytest.mark.asyncio
async def test_retained_archive_fact_survives_rejected_pin_delta(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context

    manager = _make_manager(mock_client, sync_db, shutdown_event)
    _insert_dialog(sync_db, 9401, pinned=0, snapshot_at=1)
    with delivered_update_context(DeliveredUpdate(20, 100, 20)):
        manager._rewrite_pinned_dialogs(sync_db, UpdatePinnedDialogs(order=[], folder_id=1), 100)
    with delivered_update_context(DeliveredUpdate(10, 100, 10)):
        manager._update_dialog_pinned(
            sync_db,
            UpdateDialogPinned(
                peer=DialogPeer(peer=PeerUser(user_id=9401)),
                pinned=True,
                folder_id=1,
            ),
            100,
        )
    assert sync_db.execute("SELECT COUNT(*) FROM dialog_directory_published_pins WHERE folder_id=1").fetchone() == (0,)
    assert sync_db.execute("SELECT archived FROM dialog_directory_facts WHERE dialog_id=9401").fetchone() == (1,)


@pytest.mark.asyncio
async def test_retained_identity_fields_are_independent_with_matching_second(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context

    dialog_id = 9601
    _insert_dialog(sync_db, dialog_id, snapshot_at=1)
    sync_db.execute(
        "INSERT INTO entities(id,type,name,username,name_normalized,updated_at) VALUES (?,?,?,?,?,?)",
        (dialog_id, "user", "Original", "original", "original", 1),
    )
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    with delivered_update_context(DeliveredUpdate(20, 100, 20)):
        manager._update_realtime_username(
            sync_db,
            SimpleNamespace(
                user_id=dialog_id,
                usernames=[Username("new_alias", active=True)],
            ),
            100,
        )
    with delivered_update_context(DeliveredUpdate(10, 100, 10)):
        manager._update_realtime_username(
            sync_db,
            SimpleNamespace(
                user_id=dialog_id,
                first_name="Retained",
                last_name="Name",
                usernames=[Username("old_alias", active=True)],
            ),
            100,
        )
    assert sync_db.execute("SELECT name,username FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "Retained Name",
        "new_alias",
    )
    assert sync_db.execute("SELECT name,username FROM entities WHERE id=?", (dialog_id,)).fetchone() == (
        "Retained Name",
        "new_alias",
    )


@pytest.mark.asyncio
async def test_duplicate_retained_pin_does_not_append_active_generation_fence(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
    from mcp_telegram.dialog_directory import read_realtime_pin_fence

    _insert_dialog(sync_db, 9701, pinned=0, snapshot_at=1)
    sync_db.execute("UPDATE dialog_directory_state SET status='in_progress',generation=1 WHERE singleton=1")
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    update = UpdateDialogPinned(peer=DialogPeer(peer=PeerUser(user_id=9701)), pinned=True, folder_id=None)
    for _ in range(2):
        with delivered_update_context(DeliveredUpdate(20, 100, 20)):
            manager._update_dialog_pinned(sync_db, update, 100)
    assert len(read_realtime_pin_fence(sync_db, 1, 0)) == 1
    assert sync_db.execute(
        "SELECT dialog_id,position FROM dialog_directory_pins WHERE generation=1 AND folder_id=0"
    ).fetchall() == [(9701, 0)]


@pytest.mark.asyncio
async def test_retained_pin_order_survives_pending_authoritative_snapshot(
    mock_client: MagicMock,
    sync_db: _SQLiteConnection,
    shutdown_event: asyncio.Event,
) -> None:
    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
    from mcp_telegram.dialog_directory import _commit_pinned_generation
    from mcp_telegram.sync_transactions import write_transaction

    for dialog_id in (9901, 9902, 9903):
        _insert_dialog(sync_db, dialog_id, pinned=0, snapshot_at=1)
    sync_db.execute("UPDATE dialog_directory_state SET status='in_progress',generation=1 WHERE singleton=1")
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    for order, dialog_id in ((20, 9902), (10, 9901)):
        with delivered_update_context(DeliveredUpdate(order, 100, order)):
            manager._update_dialog_pinned(
                sync_db,
                UpdateDialogPinned(
                    peer=DialogPeer(peer=PeerUser(user_id=dialog_id)),
                    pinned=True,
                    folder_id=None,
                ),
                100,
            )
    with write_transaction(sync_db):
        _commit_pinned_generation(sync_db, 1, 0, [9903], observation_order=5)
    assert sync_db.execute(
        "SELECT dialog_id FROM dialog_directory_pins WHERE generation=1 AND folder_id=0 ORDER BY position"
    ).fetchall() == [(9902,), (9901,), (9903,)]


@pytest.mark.asyncio
async def test_self_participant_loss_queues_only_matching_common_chat_and_offers_after_commit(
    mock_client: MagicMock, sync_db: _SQLiteConnection, shutdown_event: asyncio.Event
) -> None:
    from mcp_telegram.telegram_rpc_consumers import DemandKind

    _enroll_synced(sync_db, -5)
    _insert_dialog(sync_db, -5)
    sync_db.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    for peer, key in ((12, "chat:5"), (13, "channel:5")):
        sync_db.execute("INSERT INTO entities(id,type,updated_at) VALUES (?,'user',1)", (peer,))
        sync_db.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'user')", (peer,))
        sync_db.execute(
            "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES (?,'{}',1,42)",
            (peer,),
        )
        sync_db.execute(
            "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES (?,'common_chats','fresh',?)",
            (peer, '{"published":{"owner_account_id":42,"generation":1,"scan":0,"observation_started_at":100}}'),
        )
        sync_db.execute(
            "INSERT INTO entity_profile_collection_facts(owner_account_id,entity_id,section,item_key,fields_json,coverage_json,observation_order,observed_at) VALUES (42,?,'common_chats',?,'{}','{}',1,100)",
            (peer, key),
        )
        sync_db.execute(
            "INSERT INTO entity_profile_collection_membership(owner_account_id,entity_id,section,generation,scan,item_key,identity_kind,page_key,ordinal,detail_complete) VALUES (42,?,'common_chats',1,0,?,'remote','first',0,1)",
            (peer, key),
        )
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.set_self_id(42)
    sink = MagicMock()
    manager.bind_demand_sink(sink)
    manager.bind_access_loss_observer(MagicMock(side_effect=RuntimeError("observer failure")))
    update = UpdateChatParticipant(
        chat_id=5,
        date=datetime(2026, 9, 6, tzinfo=UTC),
        actor_id=99,
        user_id=42,
        qts=1,
        prev_participant=None,
        new_participant=None,
    )
    await manager.on_raw_participant(update)
    assert sync_db.execute("SELECT entity_id FROM entity_profile_refresh_state WHERE status='pending'").fetchall() == [
        (12,)
    ]
    assert sync_db.execute("SELECT COUNT(*) FROM entity_profile_collection_membership").fetchone() == (2,)
    assert any(call.args[0] == DemandKind.ENTITY_PROFILE_REFRESH for call in sink.offer.call_args_list)


@pytest.mark.asyncio
async def test_stale_linked_chat_access_loss_does_not_change_dialog(
    mock_client: MagicMock, sync_db: _SQLiteConnection, shutdown_event: asyncio.Event
) -> None:
    from mcp_telegram.linked_chat_fact import linked_chat_fact_owner

    dialog_id = -1_000_000_000_005
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id)
    sync_db.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    linked_chat_fact_owner.invalidate_from_update(sync_db, dialog_id, 100)
    work = linked_chat_fact_owner.pending_work(sync_db)[0]
    linked_chat_fact_owner.invalidate_from_update(sync_db, dialog_id, 101)
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    manager.set_self_id(42)
    await manager._writer.run(lambda conn: manager._defer_linked_chat_work(conn, work, 102))
    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "synced",
    )
    assert sync_db.execute(
        "SELECT COUNT(*) FROM dialog_fact_observations WHERE dialog_id=? AND field='access_state'", (dialog_id,)
    ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_linked_metadata_denial_only_defers_metadata(
    mock_client: MagicMock, sync_db: _SQLiteConnection, shutdown_event: asyncio.Event
) -> None:
    from telethon.errors import ChannelPrivateError
    from telethon.tl.types import InputChannel

    from mcp_telegram.linked_chat_fact import linked_chat_fact_owner

    dialog_id = -1_000_000_000_006
    _enroll_synced(sync_db, dialog_id)
    _insert_dialog(sync_db, dialog_id)
    linked_chat_fact_owner.invalidate_from_update(sync_db, dialog_id, 100)
    work = linked_chat_fact_owner.pending_work(sync_db)[0]
    sync_db.commit()
    manager = _make_manager(mock_client, sync_db, shutdown_event)
    with patch.object(linked_chat_fact_owner, "acquire", side_effect=ChannelPrivateError(request=None)):
        assert await manager._request_linked_chat_full(work, InputChannel(channel_id=6, access_hash=1)) is None
    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
        "synced",
    )
    failure_count, retry_at = sync_db.execute(
        "SELECT failure_count,retry_at FROM linked_chat_fact_state WHERE channel_id=?", (dialog_id,)
    ).fetchone()
    assert failure_count == 1 and retry_at > int(time.time())
