"""Local reads of unread dialogs, forward sources and folder unread counts over the migrated schema."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram.folders.contracts import FolderRule, FolderRuleObservation
from mcp_telegram.folders.read_repository import folder_summaries
from mcp_telegram.folders.sqlite_repository import SQLiteFolderSnapshotRepository
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_savepoint
from tests.test_daemon_api_read_state import make_server


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE dialog_directory_publication SET account_id=42,generation=1,observation_started_at=1 WHERE singleton=1"
    )
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _add_dialog(conn: sqlite3.Connection, dialog_id: int, **facts: int | None) -> None:
    columns = {"dialog_id": dialog_id, "name": "Chat", "type": "user" if dialog_id > 0 else "group", "snapshot_at": 1}
    columns |= facts
    conn.execute(
        f"INSERT INTO dialogs ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})", tuple(columns.values())
    )
    conn.execute(
        "INSERT INTO synced_dialogs (dialog_id,status,read_inbox_max_id) VALUES (?, 'synced', 0)", (dialog_id,)
    )


def _add_message(conn: sqlite3.Connection, dialog_id: int, message_id: int, *, out: int = 0) -> None:
    conn.execute(
        "INSERT INTO messages (dialog_id,message_id,sent_at,text,out) VALUES (?,?,1700000000,'body',?)",
        (dialog_id, message_id, out),
    )


@pytest.mark.asyncio
async def test_inbox_hides_an_omitted_group_and_keeps_an_omitted_personal_chat(conn: sqlite3.Connection) -> None:
    for dialog_id in (7, -8, -9):
        _add_dialog(conn, dialog_id)
        _add_message(conn, dialog_id, 1)
    conn.executemany(
        "INSERT INTO dialog_listing_observations(account_id,dialog_id,state,source,observed_at,generation) "
        "VALUES (42,?,'not_returned','completed_directory',1,1)",
        [(7,), (-8,)],
    )
    conn.commit()

    result = await make_server(conn)._list_unread_messages({"limit": 100})

    groups = cast(list[dict[str, object]], cast(dict[str, object], result["data"])["groups"])
    assert {group["dialog_id"] for group in groups} == {7, -9}


@pytest.mark.parametrize(
    ("stored_name", "peer_id", "expected"),
    [("Hidden Author", None, "Hidden Author"), (None, 500, "Known Channel"), (None, 501, "501"), (None, None, None)],
)
@pytest.mark.asyncio
async def test_own_forward_names_its_source_in_activity_and_history(
    conn: sqlite3.Connection, stored_name: str | None, peer_id: int | None, expected: str | None
) -> None:
    _add_dialog(conn, 7)
    _add_message(conn, 7, 1, out=1)
    conn.execute("INSERT INTO entities (id,type,name,updated_at) VALUES (500,'channel','Known Channel',1)")
    if stored_name is not None or peer_id is not None:
        conn.execute(
            "INSERT INTO message_forwards (dialog_id,message_id,fwd_from_name,fwd_from_peer_id) VALUES (7,1,?,?)",
            (stored_name, peer_id),
        )
    conn.commit()
    server = make_server(conn)
    server.self_id = 42

    activity = await server._get_my_recent_activity({"sent_after": "2023-01-01T00:00:00Z", "dialog_kinds": ["all"]})
    history = await server._list_messages({"dialog_id": 7, "limit": 10})

    [comment] = cast(list[dict[str, object]], cast(dict[str, object], activity["data"])["comments"])
    [message] = cast(list[dict[str, object]], cast(dict[str, object], history["data"])["messages"])
    assert comment.get("forward") == (None if expected is None else {"from_name": expected})
    assert message.get("fwd_from_name") == expected


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ({"unread_count": 0, "unread_mark": 1}, 1),
        ({"unread_count": 0, "unread_reactions_count": 1}, 1),
        ({"unread_count": 0}, 0),
        ({"unread_count": None, "unread_mark": 1}, None),
    ],
)
def test_folder_unread_dialog_count_follows_the_unread_rule(
    conn: sqlite3.Connection, facts: dict[str, int | None], expected: int | None
) -> None:
    _add_dialog(conn, 55, **facts)
    conn.commit()
    with write_savepoint(conn):
        SQLiteFolderSnapshotRepository(conn).project_observation(
            FolderRuleObservation((FolderRule(4, "A", source_position=0, included_ids=(55,)),), "a", 1),
            completed_at=1,
        )

    [folder] = folder_summaries(conn, account_id=42)

    assert folder["dialog_count"] == 1
    assert folder["unread_dialog_count"] == expected
