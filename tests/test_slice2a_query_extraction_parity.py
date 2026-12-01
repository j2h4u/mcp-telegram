"""Slice 2a golden/parity tests for the query-module extraction.

Slice 2a moved SQL text, row mappers, and pure helpers out of ``daemon_api`` into
the reading projection and query-record modules. Golden snapshots of the pure
builders and helpers lock the extracted behavior directly at each owner.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from typing import cast

import pytest

from mcp_telegram.dialog_identity import read_dialog_identities
from mcp_telegram.models import DialogType
from mcp_telegram.reading.sqlite_projection import (
    _EFFECTIVE_SENDER_ID_EXPR,
    _LIST_MESSAGES_BASE_SQL,
    _build_list_messages_query,
    _compute_snapshot_age_h,
    _ListMessagesDbRequest,
    _read_state_for_dialog,
)
from mcp_telegram.sync_read_model import compute_sync_coverage as _compute_sync_coverage

# ---------------------------------------------------------------------------
# 1. Golden SQL snapshot — _build_list_messages_query
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Req:
    dialog_id: int = 100
    limit: int = 20
    self_id: int | None = None
    direction: str = "newest"
    anchor_msg_id: int | None = None
    anchor_sent_at: int | None = None
    sender_id: int | None = None
    sender_name: str | None = None
    topic_id: int | None = None
    unread_after_id: int | None = None


def _req(**overrides: object) -> _ListMessagesDbRequest:
    return cast(_ListMessagesDbRequest, _Req(**overrides))  # type: ignore[arg-type]


def test_build_list_messages_query_golden_baseline() -> None:
    """No filters: base SQL + newest ORDER/LIMIT, canonical params."""
    sql, params = _build_list_messages_query(_req())
    assert sql == _LIST_MESSAGES_BASE_SQL + " ORDER BY m.sent_at DESC, m.message_id DESC LIMIT :limit"
    assert params == {"dialog_id": 100, "limit": 20, "self_id": None}


def test_build_list_messages_query_golden_stacked_filters() -> None:
    """sender_id + topic_id + oldest direction compose deterministically."""
    sql, params = _build_list_messages_query(_req(sender_id=5, topic_id=2, self_id=42, direction="oldest"))
    assert sql == (
        _LIST_MESSAGES_BASE_SQL
        + f" AND {_EFFECTIVE_SENDER_ID_EXPR} = :filter_sender_id"
        + " AND m.forum_topic_id = :topic_id"
        + " ORDER BY m.sent_at ASC, m.message_id ASC LIMIT :limit"
    )
    assert params == {
        "dialog_id": 100,
        "limit": 20,
        "self_id": 42,
        "filter_sender_id": 5,
        "topic_id": 2,
    }


# ---------------------------------------------------------------------------
# 2. Golden pure-helper truth tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "total, local, expected",
    [
        (None, 0, None),
        (-1, 0, None),
        (10, 20, None),  # local exceeds remote -> not a meaningful ratio
        (0, 0, 100),
        (200, 100, 50),
        (3, 1, 33),
    ],
)
def test_compute_sync_coverage_golden(total: int | None, local: int, expected: int | None) -> None:
    assert _compute_sync_coverage(total, local) == expected


def test_compute_snapshot_age_h_fresh_is_none() -> None:
    # 1 hour old is under the 12h staleness threshold.
    assert _compute_snapshot_age_h(None, 100000) is None
    assert _compute_snapshot_age_h(100000, 100000) is None
    assert _compute_snapshot_age_h(100001, 100000) is None
    assert _compute_snapshot_age_h(100000 - 12 * 3600, 100000) is None
    assert _compute_snapshot_age_h(100000 - 12 * 3600 - 1, 100000) == 12


# ---------------------------------------------------------------------------
# 3. Golden result parity — DB-backed read-state helpers via owner modules
# ---------------------------------------------------------------------------


def _make_min_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE synced_dialogs (
            dialog_id          INTEGER PRIMARY KEY,
            status             TEXT NOT NULL DEFAULT 'synced',
            read_inbox_max_id  INTEGER,
            read_outbox_max_id INTEGER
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
            dialog_id   INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            sent_at     INTEGER NOT NULL,
            out         INTEGER NOT NULL DEFAULT 0,
            is_deleted  INTEGER NOT NULL DEFAULT 0,
            is_service  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        "CREATE TABLE entities (id INTEGER PRIMARY KEY, type TEXT NOT NULL, name TEXT, username TEXT, updated_at INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE dialogs (dialog_id INTEGER PRIMARY KEY, name TEXT, type TEXT, username TEXT, identity_observed_at INTEGER, identity_complete INTEGER NOT NULL DEFAULT 0, identity_source TEXT)"
    )
    return conn


@pytest.fixture
def min_db() -> Iterator[sqlite3.Connection]:
    with closing(_make_min_db()) as conn:
        yield conn


def test_dialog_identity_owner_golden(min_db: sqlite3.Connection) -> None:
    conn = min_db
    conn.execute(
        "INSERT INTO dialogs (dialog_id, name, type, identity_source) VALUES (55, 'Canonical', 'user', 'directory')"
    )
    conn.commit()
    identities = read_dialog_identities(conn, [55, 999])
    assert identities[55].dialog_type is DialogType.USER
    assert identities[55].display_name == "Canonical"
    assert identities[999].dialog_type is DialogType.UNKNOWN
    assert identities[999].display_name == "999"


def test_read_state_for_dialog_golden_dm(min_db: sqlite3.Connection) -> None:
    conn = min_db
    # DM peer 55: inbox cursor read up to id 1; two incoming (2,3) unread.
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id, status, read_inbox_max_id, read_outbox_max_id) VALUES (55, 'synced', 1, 0)"
    )
    conn.executemany(
        "INSERT INTO messages (dialog_id, message_id, sent_at, out) VALUES (55, ?, ?, ?)",
        [(1, 100, 0), (2, 200, 0), (3, 300, 0)],
    )
    conn.commit()

    rs = _read_state_for_dialog(conn, 55, "User")
    assert rs == {
        "inbox_unread_count": 2,
        "inbox_cursor_state": "populated",
        "outbox_unread_count": 0,
        "outbox_cursor_state": "all_read",
        "inbox_max_id_anchor": 1,
        "outbox_max_id_anchor": 0,
        "inbox_oldest_unread_date": 200,
    }


def test_read_state_for_dialog_none_for_non_dm(min_db: sqlite3.Connection) -> None:
    assert _read_state_for_dialog(min_db, 55, "Channel") is None
