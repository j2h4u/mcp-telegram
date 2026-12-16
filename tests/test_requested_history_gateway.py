"""Bounded history crosses daemon dispatch and the real Telegram RPC gateway."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from telethon import functions, types

from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.state import telegram_session_lease
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import AcquisitionKind
from mcp_telegram.telegram_rpc_consumers import DemandKind, TelegramRpcSource
from tests.helpers import reset_rpc_process_policy
from tests.test_daemon_api import make_server
from tests.test_telegram_rpc import _gate, _Sender, _set_sender


async def test_history_request_crosses_gateway_and_reuses_receipt(tmp_path: Path) -> None:
    reset_rpc_process_policy()
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    conn = sqlite3.connect(path)
    gate = _gate()
    with telegram_session_lease(tmp_path) as lease:
        gate.bind_session_lease(lease)
        try:
            await gate._ensure_safety_ledger().verify_account(1)
            assert gate.session is not None
            gate.session.get_input_entity = lambda _peer: types.InputPeerChat(55)
            gate.session.process_entities = lambda _result: None
            message = types.Message(
                id=20, peer_id=types.PeerChat(55), date=datetime.fromtimestamp(100, UTC), message="history"
            )
            provider = cast(
                _Sender,
                _set_sender(
                    gate, lambda _req: types.messages.Messages(messages=[message], chats=[], users=[], topics=[])
                ),
            )

            def seed(db: sqlite3.Connection) -> None:
                with write_transaction(db):
                    db.execute("UPDATE dialog_directory_state SET account_id=1 WHERE singleton=1")
                    db.execute("INSERT INTO dialogs(dialog_id,type) VALUES (-55,'chat')")

            await writer.run(seed)
            server = make_server(conn, client=gate, writer=writer)
            req = {"method": "request_message_history", "dialog_id": -55, "latest_n": 10}
            first = await server._dispatch(req)
            second = await server._dispatch(req)
            assert first == {"ok": True, "dialog_id": -55, "status": "fetched", "count": 1}
            assert second == {"ok": True, "dialog_id": -55, "status": "available", "count": 1}
            assert len(provider.sent) == 1
            assert isinstance(provider.sent[0], functions.messages.GetHistoryRequest)
            scope = provider.scopes[0]
            assert scope.source is TelegramRpcSource.HISTORY_REQUEST
            assert scope.demand_kind is DemandKind.HISTORY_REQUEST
            assert scope.acquisition_kind is AcquisitionKind.MESSAGE_HISTORY_PAGE
            assert (
                await writer.run(
                    lambda db: cast(tuple[str], db.execute("SELECT text FROM messages WHERE dialog_id=-55").fetchone())[
                        0
                    ]
                )
                == "history"
            )
        finally:
            await gate.close_rpc_scheduler()
            await writer.aclose()
            conn.close()
