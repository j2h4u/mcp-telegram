import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from telethon import functions, types
from telethon._updates.entitycache import EntityCache

from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.history_request import request_history
from mcp_telegram.image_authorization import ScopeCell, ScopeToken
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import demand_context
from mcp_telegram.telegram_rpc_consumers import DemandKind


class Client:
    def __init__(self):
        self.cell = ScopeCell()
        assert self.cell.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, 123, 2, 99))
        self.calls = 0
        self._self_id = 123
        self._mb_entity_cache = EntityCache()
        self.empty = False
        self.offline = False
        self.requests: list[functions.messages.GetHistoryRequest] = []

    def capture_image_scope(self):
        return self.cell.capture()

    def claim_image_scope(self, token: ScopeToken):
        return self.cell.claim(token)

    async def get_input_entity(self, peer: object) -> types.TypeInputPeer:
        if self.offline:
            raise TimeoutError
        return types.InputPeerChat(55)

    async def __call__(self, request: object):
        self.calls += 1
        self.requests.append(cast(functions.messages.GetHistoryRequest, request))
        message = types.Message(
            id=20,
            peer_id=types.PeerChat(55),
            from_id=types.PeerUser(123),
            date=datetime.fromtimestamp(100, UTC),
            message="history",
        )
        return types.messages.Messages(
            messages=[] if self.empty else [message],
            chats=[],
            users=[types.User(id=123, first_name="Alice")],
            topics=[],
        )


@pytest.mark.parametrize("own_only", [False, True])
async def test_fragment_is_persisted_and_receipt_reused(tmp_path: Path, own_only: bool):
    path = tmp_path / "history.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)

    def seed(conn: sqlite3.Connection):
        with write_transaction(conn):
            conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (-55,'chat')")
            if own_only:
                conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (-55,'own_only')")

    await writer.run(seed)
    client = Client()
    try:
        with demand_context(DemandKind.HISTORY_REQUEST):
            first = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10})
            second = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10})
        assert first["status"] == "fetched"
        assert second["status"] == "available"
        assert client.calls == 1
        assert (
            await writer.run(
                lambda c: cast(str, c.execute("SELECT text FROM messages WHERE dialog_id=-55").fetchone()[0])
            )
            == "history"
        )
        assert (
            await writer.run(
                lambda c: cast(
                    str, c.execute("SELECT sender_first_name FROM messages WHERE dialog_id=-55").fetchone()[0]
                )
            )
            == "Alice"
        )
        assert await writer.run(
            lambda c: cast(str, c.execute("SELECT status FROM synced_dialogs WHERE dialog_id=-55").fetchone()[0])
        ) == ("own_only" if own_only else "fragment")
        assert (
            await writer.run(
                lambda c: cast(
                    int, c.execute("SELECT count(*) FROM full_history_enrollment WHERE dialog_id=-55").fetchone()[0]
                )
            )
            == 0
        )
        await check_queries(client, writer)

        def deny(conn: sqlite3.Connection):
            with write_transaction(conn):
                conn.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=-55")

        await writer.run(deny)
        with demand_context(DemandKind.HISTORY_REQUEST):
            denied = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10})
        assert denied["error"] == "access_lost"
    finally:
        await writer.aclose()


async def check_queries(client: Client, writer: SQLiteWriter):
    with demand_context(DemandKind.HISTORY_REQUEST):
        missing = await request_history(client, writer, {"dialog_id": -55, "anchor_message_id": 99})
    assert missing["error"] == "anchor_unavailable"
    with demand_context(DemandKind.HISTORY_REQUEST):
        page = await request_history(client, writer, {"dialog_id": -55, "latest_n": 1})
        ranged = await request_history(
            client, writer, {"dialog_id": -55, "since_utc": 50, "until_utc": 150, "before_message_id": 30}
        )
        anchor = await request_history(client, writer, {"dialog_id": -55, "anchor_message_id": 20, "context_size": 1})
    assert page["next_before_message_id"] == 20
    assert ranged["count"] == 1
    assert client.requests[-2].offset_id == 30
    assert client.requests[-2].offset_date is None
    assert anchor["count"] == 1
    assert client.requests[-1].offset_id == 20 and client.requests[-1].add_offset == -2
    client.empty = True
    with demand_context(DemandKind.HISTORY_REQUEST):
        refreshed = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10, "refresh": True})
        empty_cached = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10})
    assert refreshed["status"] == "empty"
    assert empty_cached["status"] == "available" and empty_cached["count"] == 0
    client.offline = True
    with demand_context(DemandKind.HISTORY_REQUEST):
        unavailable = await request_history(client, writer, {"dialog_id": -55, "latest_n": 10, "refresh": True})
    assert unavailable["error"] == "temporarily_unavailable"


class PrivateClient(Client):
    known = True

    async def get_input_entity(self, peer: object):
        if not self.known:
            raise ValueError("Could not find the input entity")
        return types.InputPeerUser(77, 5)

    async def __call__(self, request: object):
        self.calls += 1
        messages: list[types.TypeMessage] = [
            types.Message(
                id=message_id,
                peer_id=types.PeerUser(77),
                out=out,
                date=datetime.fromtimestamp(100 + message_id, UTC),
                message=text,
            )
            for message_id, out, text in ((31, True, "sent"), (30, False, "received"))
        ]
        users: list[types.TypeUser] = [
            types.User(id=77, first_name="Bob"),
            types.User(id=123, first_name="Alice", is_self=True),
        ]
        return types.messages.Messages(messages=messages, chats=[], users=users, topics=[])


async def test_private_dialog_refresh_keeps_sync_status_and_names_unknown_peer(tmp_path: Path):
    path = tmp_path / "history.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)

    def seed(conn: sqlite3.Connection):
        with write_transaction(conn):
            conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (77,'user')")
            conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (77,'synced')")

    await writer.run(seed)
    client = PrivateClient()
    request: dict[str, object] = {"dialog_id": 77, "latest_n": 2, "refresh": True}
    try:
        with demand_context(DemandKind.HISTORY_REQUEST):
            fetched = await request_history(client, writer, request)
            client.known = False
            unknown = await request_history(client, writer, request)
        assert fetched["ok"] is True and fetched["count"] == 2
        assert unknown["error"] == "dialog_unknown"
        saved = await writer.run(
            lambda c: cast(
                list[tuple[str, int]],
                c.execute("SELECT text,out FROM messages WHERE dialog_id=77 ORDER BY message_id").fetchall(),
            )
        )
        assert [tuple(row) for row in saved] == [("received", 0), ("sent", 1)]
        assert (
            await writer.run(
                lambda c: cast(str, c.execute("SELECT status FROM synced_dialogs WHERE dialog_id=77").fetchone()[0])
            )
            == "synced"
        )
    finally:
        await writer.aclose()
