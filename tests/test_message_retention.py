"""Short retention of messages from chats the account is not a member of."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict, Unpack, cast
from unittest.mock import MagicMock

import pytest
from telethon.tl.types import MessageActionPinMessage, MessageService, PeerChannel, UpdateNewChannelMessage

from helpers import build_mock_message
from history_enrollment_helpers import seed_full_history_enrollment
from mcp_telegram.event_handlers import EventHandlerManager
from mcp_telegram.history_request import request_history
from mcp_telegram.message_expiry import (
    PRUNED_TABLES,
    PruneResult,
    RetentionPolicy,
    RetentionVerdict,
    count_unregistered_marks,
    mark_message,
    prune_expired,
)
from mcp_telegram.message_protection import protected_message_ids
from mcp_telegram.non_member_retention import non_member_policy
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import demand_context
from mcp_telegram.telegram_rpc_consumers import DemandKind
from test_daemon_api_read_state import make_server
from test_event_handlers import (
    make_manager,
    make_message_deleted_event,
    make_message_edited_event,
    make_new_message_event,
)
from test_history_request_backend import Client

_SELF = 999
_CHAT = -1000000000123
_PEER = 123
_POST_TIME = 1_704_067_200


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    conn.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
    _listed(conn, started=200)
    yield conn
    conn.close()


def _listed(conn: sqlite3.Connection, *, started: int) -> None:
    conn.execute(
        "UPDATE dialog_directory_publication SET account_id=?,observation_started_at=?,observation_completed_at=?",
        (_SELF, started, started + 1),
    )
    conn.commit()


def _join(conn: sqlite3.Connection, dialog_id: int = _CHAT) -> None:
    conn.execute(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES(?,?,'returned','completed_directory',1,1)",
        (_SELF, dialog_id),
    )
    conn.commit()


def _status(conn: sqlite3.Connection, status: str, *, enrolled: bool = False) -> None:
    conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES(?,?)", (_CHAT, status))
    if enrolled:
        seed_full_history_enrollment(conn, _CHAT, enabled=True)
    conn.commit()


class _Columns(TypedDict, total=False):
    out: int
    reply: int | None
    topic: int | None
    service: int
    peer: int | None
    marked: bool


def _message(conn: sqlite3.Connection, message_id: int, **columns: Unpack[_Columns]) -> None:
    out, marked = columns.get("out", 0), columns.get("marked", True)
    conn.execute(
        'INSERT INTO messages(dialog_id,message_id,sent_at,text,"out",reply_to_msg_id,forum_topic_id,is_service,'
        "reply_to_peer_id) VALUES(?,?,?,'word',?,?,?,?,?)",
        (
            _CHAT,
            message_id,
            _POST_TIME + message_id,
            out,
            columns.get("reply"),
            columns.get("topic"),
            columns.get("service", 0),
            columns.get("peer"),
        ),
    )
    if marked and not out:
        conn.execute("INSERT INTO message_expiry_marks VALUES(?,?,'non_member',?)", (_CHAT, message_id, 100))
    conn.commit()


def _forum(conn: sqlite3.Connection, *topic_ids: int, deleted: bool = False) -> None:
    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES(?, 'forum')", (_CHAT,))
    conn.executemany(
        "INSERT INTO topic_metadata(dialog_id,topic_id,title,is_general,is_deleted,updated_at) VALUES(?,?,'t',0,?,0)",
        ((_CHAT, topic_id, deleted) for topic_id in topic_ids),
    )


def _ids(conn: sqlite3.Connection, table: str = "messages") -> set[int]:
    rows = conn.execute(f"SELECT message_id FROM {table} WHERE dialog_id=?", (_CHAT,)).fetchall()
    return {message_id for (message_id,) in cast(list[tuple[int]], rows)}


def _prune(conn: sqlite3.Connection, *, context: int = 5, limit: int = 1000) -> PruneResult:
    policies = (non_member_policy(timedelta(seconds=100)),)
    return prune_expired(conn, policies, now=300, context=context, limit=limit)


async def _deliver(manager: EventHandlerManager, message_id: int, *, out: bool = False, text: str = "hello") -> None:
    message = build_mock_message(id=message_id, text=text)
    message.out = out
    await manager.on_new_message(make_new_message_event(_CHAT, message))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "own_only", "not_synced"])
async def test_foreign_message_of_a_non_member_chat_is_stored_and_marked(
    db: sqlite3.Connection, status: str | None
) -> None:
    if status is not None:
        _status(db, status)
    manager = make_manager(MagicMock(), db, asyncio.Event())
    offer = MagicMock()
    sink = MagicMock(offer=offer)
    manager.bind_demand_sink(sink)

    await _deliver(manager, 10)

    assert _ids(db) == _ids(db, "message_expiry_marks") == {10}
    assert db.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM full_history_enrollment").fetchone()[0] == 0
    assert db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (_CHAT,)).fetchone() == (
        None if status is None else (status,)
    )
    assert [call for call in cast(list[object], offer.call_args_list) if "PROFILE" not in str(call)] == []


@pytest.mark.asyncio
async def test_member_window_and_full_history_chats_get_no_marks(db: sqlite3.Connection) -> None:
    manager = make_manager(MagicMock(), db, asyncio.Event())
    _join(db)
    db.execute("INSERT INTO dialogs(dialog_id,type) VALUES(?, 'supergroup')", (_CHAT,))
    db.commit()
    await _deliver(manager, 10)
    db.execute("DELETE FROM dialog_listing_observations")
    db.commit()
    _status(db, "synced", enrolled=True)
    await _deliver(manager, 11)

    assert _ids(db) == {10, 11}
    assert _ids(db, "message_expiry_marks") == set()


@pytest.mark.asyncio
async def test_dm_own_access_lost_and_unknown_account_store_nothing_transient(db: sqlite3.Connection) -> None:
    manager = make_manager(MagicMock(), db, asyncio.Event())
    message = build_mock_message(id=1)
    await manager.on_new_message(make_new_message_event(42, message, is_private=True))
    await _deliver(manager, 2, out=True)
    _status(db, "access_lost")
    await _deliver(manager, 3)
    db.execute("DELETE FROM synced_dialogs WHERE dialog_id=?", (_CHAT,))
    db.execute("UPDATE dialog_directory_state SET account_id=NULL")
    db.commit()
    await _deliver(manager, 4)

    assert _ids(db) == set()
    assert db.execute("SELECT COUNT(*) FROM message_expiry_marks").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_own_and_already_retained_messages_are_never_marked(db: sqlite3.Connection) -> None:
    _status(db, "own_only")
    _message(db, 5, marked=False)
    manager = make_manager(MagicMock(), db, asyncio.Event())

    await _deliver(manager, 5, text="again")
    await _deliver(manager, 6, out=True)

    assert _ids(db) == {5, 6}
    assert _ids(db, "message_expiry_marks") == set()


@pytest.mark.asyncio
async def test_service_message_is_marked(db: sqlite3.Connection) -> None:
    manager = make_manager(MagicMock(), db, asyncio.Event())
    message = MessageService(
        id=20, peer_id=PeerChannel(_PEER), date=datetime(2024, 1, 1, tzinfo=UTC), action=MessageActionPinMessage()
    )

    await manager.on_raw_service_message(UpdateNewChannelMessage(message=message, pts=1, pts_count=1))

    assert _ids(db) == _ids(db, "message_expiry_marks") == {20}


@pytest.mark.asyncio
async def test_edit_reaction_and_delete_update_only_retained_transient_rows(db: sqlite3.Connection) -> None:
    manager = make_manager(MagicMock(), db, asyncio.Event())
    await _deliver(manager, 10, text="first")
    edited = build_mock_message(id=10, text="second", edit_date=datetime(2024, 1, 2, tzinfo=UTC))
    edited.out = False
    unknown = build_mock_message(id=11, text="unseen", edit_date=datetime(2024, 1, 2, tzinfo=UTC))

    await manager.on_message_edited(make_message_edited_event(_CHAT, edited))
    await manager.on_message_edited(make_message_edited_event(_CHAT, unknown))
    reactions = SimpleNamespace(results=[SimpleNamespace(reaction=SimpleNamespace(emoticon="+"), count=2)])
    for message_id in (10, 11):
        await manager.on_raw_reaction_update(
            cast(MagicMock, SimpleNamespace(peer=PeerChannel(_PEER), msg_id=message_id, reactions=reactions))
        )
    await manager.on_message_deleted(make_message_deleted_event(_CHAT, [10, 11]))

    assert db.execute("SELECT message_id,text,is_deleted FROM messages").fetchall() == [(10, "second", 1)]
    assert _ids(db, "message_reactions") == {10}
    assert _ids(db, "message_expiry_marks") == {10}


@pytest.mark.parametrize("policy", ["joined", "enrolled"])
def test_chat_that_now_keeps_history_turns_marks_permanent(db: sqlite3.Connection, policy: str) -> None:
    _message(db, 1)
    if policy == "joined":
        _join(db)
    else:
        _status(db, "synced", enrolled=True)

    assert _prune(db) == PruneResult(kept=1)
    assert _ids(db) == {1}
    assert _ids(db, "message_expiry_marks") == set()


def test_expired_message_is_removed_with_every_fact(db: sqlite3.Connection) -> None:
    _message(db, 1)
    _message(db, 2, marked=False)
    for message_id in (1, 2):
        key = (_CHAT, message_id)
        db.execute(
            "INSERT INTO messages_fts(rowid,dialog_id,message_id,stemmed_text) "
            "SELECT id,dialog_id,message_id,'word' FROM message_fts_keys WHERE dialog_id=? AND message_id=?",
            key,
        )
        db.execute("INSERT INTO message_reactions VALUES(?,?,'+',1)", key)
        db.execute("INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(?,?,1)", key)
        db.execute(
            "INSERT INTO message_versions(dialog_id,message_id,version,old_text,edit_date) VALUES(?,?,1,'old',1)", key
        )
    db.commit()

    assert _prune(db) == PruneResult(removed=1)
    for table in ("messages", "messages_fts", "message_fts_keys", "message_reactions", "message_versions"):
        assert _ids(db, table) == {2}, table
    assert _ids(db, "message_observations") == {2}
    assert _ids(db, "message_expiry_marks") == set()


def test_unexpired_and_media_held_messages_stay(db: sqlite3.Connection) -> None:
    _message(db, 1)
    _message(db, 2)
    db.execute("UPDATE message_expiry_marks SET marked_at=300 WHERE message_id=2")
    db.execute(
        "INSERT INTO message_media_jobs(account_id,dialog_id,message_id,state,attempt_generation,source_generation,"
        "remaining,setup_remaining) VALUES(?,?,1,'queued',1,1,1,1)",
        (_SELF, _CHAT),
    )
    db.commit()

    assert _prune(db) == PruneResult()
    assert _ids(db) == _ids(db, "message_expiry_marks") == {1, 2}

    db.execute("DELETE FROM message_media_jobs")
    db.commit()
    assert _prune(db) == PruneResult(removed=1)
    assert _ids(db) == {2}


@pytest.mark.parametrize(
    ("evidence", "now"),
    [
        ("UPDATE dialog_directory_state SET account_id=NULL", 300),
        ("UPDATE dialog_directory_publication SET account_id=1", 300),
        ("UPDATE dialog_directory_publication SET observation_completed_at=NULL", 300),
        # A chat joined after the last listing has no listing row yet: the listing predates its messages.
        ("UPDATE dialog_directory_publication SET observation_started_at=100", 300),
        ("UPDATE dialog_directory_publication SET observation_started_at=99", 300),
        ("SELECT 1", 200 + 86400 + 1),  # the listing is older than one day
    ],
)
def test_nothing_is_removed_without_fresh_non_membership_evidence(
    db: sqlite3.Connection, evidence: str, now: int
) -> None:
    _message(db, 1)
    db.execute(evidence)
    db.commit()
    policies = (non_member_policy(timedelta(seconds=100)),)

    assert prune_expired(db, policies, now=now, context=5, limit=10) == PruneResult()
    assert _ids(db) == _ids(db, "message_expiry_marks") == {1}


def _fake_policy(retention: int, *, verdict: RetentionVerdict = RetentionVerdict.GOVERNS) -> RetentionPolicy:
    return RetentionPolicy("fake", timedelta(seconds=retention), lambda _conn, _dialog, _newest, _now: verdict)


def test_an_unknown_verdict_does_not_block_other_dialogs_or_policies(db: sqlite3.Connection) -> None:
    _message(db, 1, marked=False)
    _message(db, 2, marked=False)
    db.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(-7,3,1)")
    db.commit()
    with write_transaction(db):
        mark_message(db, _CHAT, 1, policy="blind", marked_at=1)
        mark_message(db, _CHAT, 2, policy="fake", marked_at=3)
        mark_message(db, -7, 3, policy="fake", marked_at=2)
    blind = RetentionPolicy("blind", timedelta(seconds=1), lambda *_: RetentionVerdict.UNKNOWN)
    by_dialog = RetentionPolicy(
        "fake",
        timedelta(seconds=1),
        lambda _conn, dialog_id, _newest, _now: (
            RetentionVerdict.UNKNOWN if dialog_id == -7 else RetentionVerdict.GOVERNS
        ),
    )

    assert prune_expired(db, (blind, by_dialog), now=300, context=1, limit=10) == PruneResult(removed=1)
    assert _ids(db) == {1}
    assert db.execute("SELECT message_id FROM message_expiry_marks ORDER BY 1").fetchall() == [(1,), (3,)]


@pytest.mark.asyncio
async def test_explicitly_requested_history_stays(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)

    def seed(conn: sqlite3.Connection) -> None:
        with write_transaction(conn):
            conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (-55,'chat')")
            conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(-55,20,100,'history')")
            mark_message(conn, -55, 20, policy="non_member", marked_at=100)

    await writer.run(seed)
    try:
        with demand_context(DemandKind.HISTORY_REQUEST):
            response = await request_history(Client(), writer, {"dialog_id": -55, "latest_n": 10})
        assert response["status"] == "fetched"
        conn = _open_sync_db(path)
        conn.execute(
            "UPDATE dialog_directory_publication SET account_id=123,observation_started_at=200,"
            "observation_completed_at=201"
        )
        conn.commit()
        assert _prune(conn) == PruneResult()
        assert conn.execute("SELECT message_id FROM messages WHERE dialog_id=-55").fetchall() == [(20,)]
        assert conn.execute("SELECT COUNT(*) FROM message_expiry_marks").fetchone() == (0,)
        conn.close()
    finally:
        await writer.aclose()


def test_a_second_policy_has_its_own_period_and_verdict_and_the_same_protection(db: sqlite3.Connection) -> None:
    _join(db)
    for message_id in (1, 2, 3, 4):
        _message(db, message_id, out=int(message_id == 4), marked=False)
    with write_transaction(db):
        for message_id in (1, 2, 3):
            mark_message(db, _CHAT, message_id, policy="fake", marked_at=100)
    fresh = (_fake_policy(500), non_member_policy(timedelta(seconds=100)))

    assert prune_expired(db, fresh, now=300, context=1, limit=10) == PruneResult()
    assert prune_expired(db, (_fake_policy(100),), now=300, context=1, limit=10) == PruneResult(removed=2, kept=1)
    assert _ids(db) == {3, 4}

    with write_transaction(db):
        mark_message(db, _CHAT, 3, policy="fake", marked_at=100)
    released = (_fake_policy(100, verdict=RetentionVerdict.RELEASED),)
    assert prune_expired(db, released, now=300, context=1, limit=10) == PruneResult(kept=1)
    assert _ids(db) == {3, 4}


def test_marks_of_an_unregistered_policy_are_never_acted_on(db: sqlite3.Connection) -> None:
    _message(db, 1, marked=False)
    with write_transaction(db):
        mark_message(db, _CHAT, 1, policy="removed_policy", marked_at=1)

    assert _prune(db) == PruneResult()
    assert _ids(db) == _ids(db, "message_expiry_marks") == {1}
    assert count_unregistered_marks(db, (_fake_policy(1),)) == 1


def test_context_is_five_before_and_after_each_anchor_by_topic(db: sqlite3.Connection) -> None:
    _forum(db, 7, 8)
    for message_id in range(1, 21):
        _message(db, message_id, out=int(message_id == 10))
    _message(db, 30, topic=7)
    _message(db, 31, topic=7, out=1)
    _message(db, 32, topic=8)

    _prune(db)

    assert _ids(db) == set(range(5, 16)) | {30, 31}


def test_general_reply_threads_do_not_split_context_and_deleted_topics_stay_apart(db: sqlite3.Connection) -> None:
    _forum(db, 7, deleted=True)
    for message_id in range(1, 21):
        _message(db, message_id, out=int(message_id == 10), topic=60 if message_id % 2 else None)
    _message(db, 30, topic=7)

    _prune(db)

    assert _ids(db) == set(range(5, 16))


def test_reply_threads_do_not_split_context_outside_topic_dialogs(db: sqlite3.Connection) -> None:
    db.execute("INSERT INTO dialogs(dialog_id,type) VALUES(?, 'supergroup')", (_CHAT,))
    for message_id in range(1, 21):
        _message(db, message_id, out=int(message_id == 10), topic=7 if message_id % 2 else None)

    _prune(db)

    assert _ids(db) == set(range(5, 16))


def test_service_messages_do_not_count_as_context(db: sqlite3.Connection) -> None:
    for message_id in range(1, 8):
        _message(db, message_id, service=int(message_id == 3), out=int(message_id == 4))

    _prune(db, context=1)

    assert _ids(db) == {2, 4, 5}


def test_conversation_ancestors_and_descendants_stay_but_sibling_branches_go(db: sqlite3.Connection) -> None:
    _message(db, 100)  # channel post
    _message(db, 110, reply=100)  # sibling comment
    _message(db, 120, reply=100)  # grandparent of the own reply
    _message(db, 130, reply=120, peer=_PEER)  # parent
    _message(db, 140, reply=130, out=1)
    _message(db, 150, reply=140)
    _message(db, 160, reply=150)
    _message(db, 170, reply=140, peer=_PEER + 1)  # reply into another chat
    for message_id in (101, 111, 121, 131, 141, 151, 161, 180, 190):
        _message(db, message_id)

    protected = protected_message_ids(db, _CHAT, context=0)

    assert protected == {100, 120, 130, 140, 150, 160}


def test_reply_cycle_terminates(db: sqlite3.Connection) -> None:
    _message(db, 1, reply=2, out=1)
    _message(db, 2, reply=1)

    assert protected_message_ids(db, _CHAT, context=1) == {1, 2}


@pytest.mark.parametrize("limit", [1, 2, 7])
def test_batches_and_repeated_passes_give_the_single_pass_result(db: sqlite3.Connection, limit: int) -> None:
    own = {10, 18, 40}
    for message_id in range(1, 51):
        _message(db, message_id, out=int(message_id in own), reply=3 if message_id == 40 else None)

    while _prune(db, context=2, limit=limit) != PruneResult():
        pass

    assert _ids(db) == {1, 2, 3, 4, 5} | set(range(8, 13)) | set(range(16, 21)) | set(range(38, 43))
    assert _prune(db, context=2) == PruneResult()


def test_unmarked_rows_are_untouched(db: sqlite3.Connection) -> None:
    for message_id in range(1, 10):
        _message(db, message_id, marked=False)
    _message(db, 20)

    _prune(db)

    assert _ids(db) == set(range(1, 10))


def test_every_table_with_a_message_id_is_classified(db: sqlite3.Connection) -> None:
    kept = {
        "conversation_history_events",  # append-only; written for personal chats only
        "message_media_jobs",  # requested media holds its message
        "message_media_artifacts",
        "messages_fts",  # cleared through message_fts_keys
        "nonchannel_message_deletions",
        "scheduled_messages",
        "scheduled_messages_fts",
        "scheduled_operation_receipts",
        "scheduled_publication_evidence",
        "read_date_expiry_state",  # a date witness of a personal chat
        "message_expiry_marks",
        "conversation_context_settled",  # an anchor, stored or not, is asked for once
        "conversation_context_state",
    }
    tables = cast(list[tuple[str]], db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    with_message_id = {
        name
        for (name,) in tables
        for column in cast(list[tuple[str]], db.execute("SELECT name FROM pragma_table_info(?)", (name,)).fetchall())
        if column[0].endswith(("message_id", "msg_id")) and column[0] != "top_message_id"
    }
    # The rest name a position in a dialog, not a message with stored facts.
    with_message_id -= {"dialog_message_bounds", "activity_dialog_state", "history_receipts", "synced_dialogs"}

    assert with_message_id == set(PRUNED_TABLES) | (kept & with_message_id)
    assert with_message_id - set(PRUNED_TABLES) <= kept


def _message_ids(response: object) -> list[int]:
    data = cast(dict[str, dict[str, list[dict[str, int]]]], response)["data"]
    return [row["message_id"] for row in data["messages"]]


@pytest.mark.asyncio
async def test_reads_show_transient_rows_without_claiming_coverage_or_unread(db: sqlite3.Connection) -> None:
    _status(db, "own_only")
    manager = make_manager(MagicMock(), db, asyncio.Event())
    await _deliver(manager, 10, text="needle")
    server = make_server(db)
    server.self_id = _SELF

    listed = await server._list_messages({"dialog_id": _CHAT, "limit": 10})
    found = await server._search_messages({"query": "needle", "limit": 10})
    inbox = await server._list_unread_messages({})
    status = await server._get_sync_status({"dialog_id": _CHAT})

    assert _message_ids(listed) == [10]
    assert listed["data"]["coverage"] == "partial"
    assert _message_ids(found) == [10]
    assert cast(dict[str, dict[str, list[object]]], inbox)["data"]["groups"] == []
    assert cast(dict[str, dict[str, str]], status)["data"]["history_depth_state"] != "complete"
