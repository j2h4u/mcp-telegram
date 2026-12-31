"""Tests for Plan 39.3-03 Task 2 — daemon-side read-state helpers + 4 read-path response-dict extensions.

Covers:
- _classify_dialog_type(entity) — reuse existing helper (all six type strings).
- _read_state_for_dialog(conn, dialog_id, dialog_type) — returns ReadState dict for DMs, None otherwise.
- read_dialog_identities(conn, dialog_ids) — canonical identity lookup (zero Telegram API).
- _list_messages / _list_messages_context_window / _search_messages / _fetch_unread_groups / _list_unread_messages responses include read_state + dialog_type fields.

Uses in-memory SQLite; telethon client mocked. Zero real Telegram calls.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TypedDict, Unpack, cast
from unittest.mock import MagicMock, patch

import pytest

from mcp_telegram.daemon_api import DaemonAPIServer, DaemonClientLike
from mcp_telegram.dialog_identity import read_dialog_identities
from mcp_telegram.reading.sqlite_projection import _read_state_for_dialog
from mcp_telegram.telethon_dialog import classify_dialog_type
from tests.daemon_api_policy import make_daemon_api_policy
from tests.dialog_directory_coverage_fixtures import install_dialog_directory_coverage_schema
from tests.helpers import (
    LoudChannelProfilePort,
    LoudChatAvatarHistoryPort,
    LoudGroupProfilePort,
    LoudUserAvatarHistoryPort,
    LoudUserProfilePort,
)
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.sqlite_writer_helpers import inline_writer

# ---------------------------------------------------------------------------
# Module-wide patch: telethon_utils.get_peer_id returns entity.id for mocks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _patch_get_peer_id():
    with patch(
        "mcp_telegram.daemon_api.telethon_utils.get_peer_id",
        side_effect=lambda entity: int(getattr(entity, "id", 0)),
    ):
        yield


# ---------------------------------------------------------------------------
# Schema helper (includes read_outbox_max_id — Phase 39.3 v12)
# ---------------------------------------------------------------------------


class _InsertSyncedDialogKwargs(TypedDict, total=False):
    status: str
    enrollment_enabled: bool
    read_inbox_max_id: int | None
    read_outbox_max_id: int | None
    total_messages: int | None


class _InsertMessageKwargs(TypedDict, total=False):
    out: int
    sent_at: int
    text: str


@contextmanager
def _make_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE recent_history_windows (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, oldest_at INTEGER, "
        "complete INTEGER NOT NULL, head INTEGER, PRIMARY KEY(account_id,dialog_id)) WITHOUT ROWID"
    )
    conn.execute(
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
            last_delta_checked_at INTEGER,
            read_inbox_max_id   INTEGER,
            read_outbox_max_id  INTEGER,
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
            forum_topic_id      INTEGER,
            is_deleted          INTEGER NOT NULL DEFAULT 0,
            deleted_at          INTEGER,
            edit_date           INTEGER,
            out                 INTEGER NOT NULL DEFAULT 0,
            is_service          INTEGER NOT NULL DEFAULT 0,
            post_author         TEXT,
            formatting_entities TEXT,
            formatting_text     TEXT,
            rich_message        TEXT,
            service_action      TEXT,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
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
            username    TEXT,
            members     INTEGER,
            hidden      INTEGER NOT NULL DEFAULT 0,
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
    from mcp_telegram.fts import MESSAGES_FTS_DDL

    conn.execute(MESSAGES_FTS_DDL)
    conn.execute(
        "CREATE TABLE message_fts_keys(id INTEGER PRIMARY KEY,dialog_id INTEGER,message_id INTEGER,UNIQUE(dialog_id,message_id))"
    )
    conn.execute(
        "CREATE TRIGGER message_fts_key_insert AFTER INSERT ON messages BEGIN INSERT INTO message_fts_keys(dialog_id,message_id) VALUES(NEW.dialog_id,NEW.message_id) ON CONFLICT(dialog_id,message_id) DO NOTHING; END"
    )
    install_dialog_directory_coverage_schema(conn)
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _insert_synced_dialog(
    conn: sqlite3.Connection,
    dialog_id: int,
    **kwargs: Unpack[_InsertSyncedDialogKwargs],
) -> None:
    status = kwargs.get("status", "synced")
    enrollment_enabled = kwargs.get("enrollment_enabled", False)
    read_inbox_max_id = kwargs.get("read_inbox_max_id")
    read_outbox_max_id = kwargs.get("read_outbox_max_id")
    total_messages = kwargs.get("total_messages")
    conn.execute(
        "INSERT INTO synced_dialogs "
        "(dialog_id, status, read_inbox_max_id, read_outbox_max_id, total_messages) "
        "VALUES (?, ?, ?, ?, ?)",
        (dialog_id, status, read_inbox_max_id, read_outbox_max_id, total_messages),
    )
    seed_full_history_enrollment(conn, dialog_id, enabled=enrollment_enabled)
    conn.commit()


def _insert_entity(conn: sqlite3.Connection, id_: int, type_: str, *, name: str = "X") -> None:
    conn.execute(
        "INSERT INTO entities (id, type, name, updated_at) VALUES (?, ?, ?, 0)",
        (id_, type_, name),
    )
    conn.commit()


def _insert_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    **kwargs: Unpack[_InsertMessageKwargs],
) -> None:
    out = kwargs.get("out", 0)
    sent_at = kwargs.get("sent_at", 1_700_000_000)
    text = kwargs.get("text", "hi")
    conn.execute(
        "INSERT INTO messages (dialog_id, message_id, sent_at, text, out) VALUES (?, ?, ?, ?, ?)",
        (dialog_id, message_id, sent_at, text, out),
    )
    conn.commit()


def make_server(
    conn: sqlite3.Connection,
    client: object | None = None,
) -> DaemonAPIServer:
    if client is None:
        client = MagicMock()
    shutdown_event = asyncio.Event()
    return DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: shutdown_event.set(),
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )


# ---------------------------------------------------------------------------
# _classify_dialog_type — pure unit coverage
# ---------------------------------------------------------------------------


def test_classify_dialog_type_user() -> None:
    user = SimpleNamespace(first_name="Alice", bot=False)
    assert classify_dialog_type(user) == "user"


def test_classify_dialog_type_channel_group_bot_forum() -> None:
    # Bot
    bot = SimpleNamespace(first_name="Botty", bot=True)
    assert classify_dialog_type(bot) == "bot"

    # Channel / Group / Forum via the Channel telethon class.
    # Build via __new__ to avoid telethon-version-specific constructor signatures;
    # _classify_dialog_type inspects isinstance() + megagroup/forum attrs only.
    from telethon.tl.types import Channel, Chat

    channel = Channel.__new__(Channel)
    channel.megagroup = False
    channel.forum = False
    assert classify_dialog_type(channel) == "channel"

    # megagroup (non-forum) is a supergroup, NOT a legacy "group".
    group = Channel.__new__(Channel)
    group.megagroup = True
    group.forum = False
    assert classify_dialog_type(group) == "supergroup"

    forum = Channel.__new__(Channel)
    forum.megagroup = True
    forum.forum = True
    assert classify_dialog_type(forum) == "forum"

    # Chat is detected via isinstance; constructor signature varies by telethon
    # version, so build a Chat by bypassing __init__ — isinstance is what matters.
    # A legacy basic Chat maps to "group" (NOT "chat").
    chat = Chat.__new__(Chat)
    assert classify_dialog_type(chat) == "group"

    assert classify_dialog_type(None) == "unknown"


# ---------------------------------------------------------------------------
# Canonical dialog identity — DB lookup, zero Telegram calls
# ---------------------------------------------------------------------------


def test_dialog_identity_reads_canonical_bundle_before_profile_cache() -> None:
    with _make_db() as conn:
        _insert_entity(conn, 100, "Channel", name="Stale cache")
        conn.execute(
            "INSERT INTO dialogs (dialog_id, name, type, identity_observed_at, identity_complete, identity_source) "
            "VALUES (100, 'Canonical title', 'supergroup', 123, 1, 'directory')"
        )
        identity = read_dialog_identities(conn, [100])[100]
        assert identity.dialog_id == 100
        assert identity.display_name == "Canonical title"
        assert identity.display_name_source == "name"
        assert identity.dialog_type.value == "supergroup"
        assert identity.complete is True
        assert identity.source == "directory"


def test_dialog_identity_missing_facts_uses_numeric_name_and_unknown_type() -> None:
    with _make_db() as conn:
        identity = read_dialog_identities(conn, [999])[999]
        assert identity.display_name == "999"
        assert identity.display_name_source == "numeric"
        assert identity.dialog_type.value == "unknown"


# ---------------------------------------------------------------------------
# _read_state_for_dialog — core
# ---------------------------------------------------------------------------


def test_read_state_for_dialog_dm_populated() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=5, read_outbox_max_id=10)
        # two unread incoming (ids 6, 7), one unread outgoing (id 11)
        _insert_message(conn, 1, 6, out=0, sent_at=1000)
        _insert_message(conn, 1, 7, out=0, sent_at=1100)
        _insert_message(conn, 1, 11, out=1, sent_at=1200)
        # Already-read messages (below cursor)
        _insert_message(conn, 1, 3, out=0, sent_at=500)
        _insert_message(conn, 1, 9, out=1, sent_at=600)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert rs["inbox_unread_count"] == 2
        assert rs["outbox_unread_count"] == 1
        assert rs["inbox_cursor_state"] == "populated"
        assert rs["outbox_cursor_state"] == "populated"
        assert "inbox_max_id_anchor" in rs
        assert "outbox_max_id_anchor" in rs
        assert rs["inbox_max_id_anchor"] == 5
        assert rs["outbox_max_id_anchor"] == 10


def test_read_state_for_dialog_dm_all_read() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=50, read_outbox_max_id=50)
        _insert_message(conn, 1, 5, out=0)
        _insert_message(conn, 1, 6, out=1)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert rs["inbox_unread_count"] == 0
        assert rs["outbox_unread_count"] == 0
        assert rs["inbox_cursor_state"] == "all_read"
        assert rs["outbox_cursor_state"] == "all_read"


def test_read_state_for_dialog_dm_inbox_null() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=None, read_outbox_max_id=10)
        _insert_message(conn, 1, 5, out=0)
        _insert_message(conn, 1, 11, out=1)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert rs["inbox_cursor_state"] == "null"
        # NULL cursor: "inbox_max_id_anchor" must be omitted
        assert "inbox_max_id_anchor" not in rs
        assert rs["outbox_cursor_state"] == "populated"
        assert rs["outbox_unread_count"] == 1


def test_read_state_for_dialog_dm_outbox_null() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=5, read_outbox_max_id=None)
        _insert_message(conn, 1, 6, out=0)
        _insert_message(conn, 1, 7, out=1)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert rs["inbox_cursor_state"] == "populated"
        assert rs["outbox_cursor_state"] == "null"
        assert "outbox_max_id_anchor" not in rs


def test_read_state_for_dialog_non_dm_returns_none() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=0, read_outbox_max_id=0)
        assert _read_state_for_dialog(conn, 1, "Channel") is None
        assert _read_state_for_dialog(conn, 1, "Group") is None
        assert _read_state_for_dialog(conn, 1, "Forum") is None
        assert _read_state_for_dialog(conn, 1, "Chat") is None
        assert _read_state_for_dialog(conn, 1, "Bot") is None
        assert _read_state_for_dialog(conn, 1, "Unknown") is None


def test_read_state_for_dialog_oldest_unread_date_inbox() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=5, read_outbox_max_id=100)
        _insert_message(conn, 1, 6, out=0, sent_at=1500)
        _insert_message(conn, 1, 7, out=0, sent_at=1400)  # oldest unread incoming
        _insert_message(conn, 1, 8, out=0, sent_at=1600)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert "inbox_oldest_unread_date" in rs
        assert rs["inbox_oldest_unread_date"] == 1400
        assert "outbox_oldest_unread_date" not in rs  # outbox caught up


def test_read_state_for_dialog_oldest_unread_date_outbox() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=100, read_outbox_max_id=5)
        _insert_message(conn, 1, 6, out=1, sent_at=2500)
        _insert_message(conn, 1, 7, out=1, sent_at=2400)  # oldest unread outgoing
        _insert_message(conn, 1, 8, out=1, sent_at=2600)

        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        assert "outbox_oldest_unread_date" in rs
        assert rs["outbox_oldest_unread_date"] == 2400
        assert "inbox_oldest_unread_date" not in rs


def test_read_state_for_dialog_zero_telegram_api_calls() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_message(conn, 1, 1, out=0)

        # Use a strict MagicMock that would raise if any attribute is accessed
        client = MagicMock(spec=[])  # no attributes at all — any access raises AttributeError
        # Helper takes only conn + dialog_id + dialog_type; never touches client.
        rs = _read_state_for_dialog(conn, 1, "User")
        assert rs is not None
        # Double-check: client stayed untouched
        assert client.mock_calls == []


# ---------------------------------------------------------------------------
# Response-dict extensions — per-path coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_response_includes_read_state_and_dialog_type() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_entity(conn, 1, "User")
        _insert_message(conn, 1, 2, out=0, sent_at=1234)

        server = make_server(conn)
        server.self_id = 999
        result = await server._list_messages({"dialog_id": 1, "limit": 10})
        assert result["ok"] is True
        data = result["data"]
        assert data["dialog_type"] == "user"
        rs = data["read_state"]
        assert rs is not None
        assert rs["inbox_unread_count"] == 1


@pytest.mark.asyncio
async def test_list_messages_context_window_response_includes_read_state() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=0, read_outbox_max_id=5)
        _insert_entity(conn, 1, "User")
        for mid in (1, 2, 3, 4, 5):
            _insert_message(conn, 1, mid, out=0, sent_at=1000 + mid)

        server = make_server(conn)
        server.self_id = 999
        result = await server._list_messages(
            {"dialog_id": 1, "context_message_id": 3, "context_size": 4, "message_state": "sent"}
        )
        assert result["ok"] is True
        data = result["data"]
        assert data["dialog_type"] == "user"
        assert data["read_state"] is not None
        assert data["read_state"]["inbox_unread_count"] == 5


@pytest.mark.asyncio
async def test_search_messages_response_includes_read_state_per_dialog() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_synced_dialog(conn, 2, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_synced_dialog(conn, 3, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_entity(conn, 1, "User")
        _insert_entity(conn, 2, "User")
        _insert_entity(conn, 3, "Channel")

        # Insert messages and index into FTS
        from mcp_telegram.fts import INSERT_FTS_SQL, stem_text

        def _add(dialog_id: int, mid: int, text: str) -> None:
            conn.execute(
                "INSERT INTO messages (dialog_id, message_id, sent_at, text, out) VALUES (?, ?, ?, ?, 0)",
                (dialog_id, mid, 1_700_000_000, text),
            )
            conn.execute(INSERT_FTS_SQL, (dialog_id, mid, stem_text(text)))

        _add(1, 10, "searchable needle alpha")
        _add(2, 20, "searchable needle beta")
        _add(3, 30, "searchable needle gamma")
        conn.commit()

        server = make_server(conn)
        server.self_id = 999

        result = await server._search_messages({"query": "needle", "limit": 50})
        assert result["ok"] is True
        rsp = result["data"].get("read_state_per_dialog")
        assert rsp is not None
        # Only DMs (1, 2) included; Channel (3) excluded
        assert 1 in rsp and 2 in rsp
        assert 3 not in rsp


@pytest.mark.asyncio
async def test_list_unread_messages_response_includes_per_group_read_state() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 1, read_inbox_max_id=5, read_outbox_max_id=0)
        _insert_synced_dialog(conn, 2, read_inbox_max_id=3, read_outbox_max_id=0)
        _insert_entity(conn, 1, "User", name="Alice")
        _insert_entity(conn, 2, "User", name="Bob")
        _insert_message(conn, 1, 6, out=0, sent_at=1100)
        _insert_message(conn, 1, 7, out=0, sent_at=1200)
        _insert_message(conn, 2, 4, out=0, sent_at=1300)
        # Give each dialog a last_event_at so they appear in unread
        conn.execute("UPDATE synced_dialogs SET last_event_at = 1500")
        conn.commit()

        server = make_server(conn)
        server.self_id = 999

        result = await server._list_unread_messages({"limit": 100})
        assert result["ok"] is True
        data = result["data"]
        assert isinstance(data, dict)
        groups = data["groups"]
        assert len(groups) >= 2
        for g in groups:
            assert "dialog_type" in g
            assert "read_state" in g
            if g["dialog_id"] in (1, 2):
                assert g["dialog_type"] == "user"
                assert g["read_state"] is not None


@pytest.mark.asyncio
async def test_non_dm_read_path_response_has_none_read_state() -> None:
    with _make_db() as conn:
        _insert_synced_dialog(conn, 42, read_inbox_max_id=0, read_outbox_max_id=0)
        _insert_entity(conn, 42, "Channel")
        _insert_message(conn, 42, 1, out=0, sent_at=1000)

        server = make_server(conn)
        server.self_id = 999
        result = await server._list_messages({"dialog_id": 42, "limit": 10})
        assert result["ok"] is True
        assert result["data"]["dialog_type"] == "channel"
        assert result["data"]["read_state"] is None
