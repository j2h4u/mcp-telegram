"""One bounded 4 MiB foreign-DC acquisition across coordinator slices."""

import asyncio
import sqlite3
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from telethon import functions, types
from telethon.crypto import AuthKey
from telethon.network import authenticator
from telethon.network.connection.tcpfull import FullPacketCodec

from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.image_authorization import ActiveSources
from mcp_telegram.message_images.contracts import ImageScope
from mcp_telegram.message_images.service import MessageImageService
from mcp_telegram.message_images.worker import MessageImageWorker
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_image_download import TelegramImageGateway
from mcp_telegram.telegram_rpc import TelegramRpcGate
from mcp_telegram.telegram_transport import (
    GuardedConnectionTcpFull,
    GuardedMTProtoPlainSender,
    GuardedMTProtoSender,
    _RequestState,
)
from tests.demand_adapter_helpers import run_ready_slice
from tests.test_telegram_rpc_wire_integration import _WireHarness
from tests.test_telegram_rpc_wire_integration import image_wire as image_wire
from tests.test_telegram_rpc_wire_integration import wire as wire
from tests.test_telegram_transport import _Writer


async def _scripted_auth(plain: object) -> tuple[AuthKey, int]:
    sender = cast(GuardedMTProtoPlainSender, plain)
    await sender.send(functions.ReqPqMultiRequest(1))
    await sender.send(functions.ReqDHParamsRequest(1, 2, b"p", b"q", 3, b"encrypted"))
    await sender.send(functions.SetClientDHParamsRequest(1, 2, b"encrypted"))
    return AuthKey(bytes(reversed(range(256)))), 0


def _install_aux_socket(gate: object, monkeypatch: pytest.MonkeyPatch, sink: _Writer, ready: asyncio.Event) -> None:
    async def dc(_session: object, _lease: object) -> object:
        return SimpleNamespace(ip_address="127.0.0.1", port=443, id=3)

    async def connect(connection: GuardedConnectionTcpFull, *_args: object, **_kwargs: object) -> None:
        connection._owned_epoch += 1
        connection._connected = True
        connection._writer = cast(asyncio.StreamWriter, sink)
        connection._codec = FullPacketCodec(connection)
        connection._send_task = asyncio.create_task(connection._send_loop())
        ready.set()

    async def parked_sender(_sender: GuardedMTProtoSender) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(gate, "_photo_dc_option", dc)
    monkeypatch.setattr(GuardedConnectionTcpFull, "connect", connect)
    monkeypatch.setattr(GuardedMTProtoSender, "_send_loop", parked_sender)
    monkeypatch.setattr(authenticator, "do_authentication", _scripted_auth)


async def _answer_plain(gate: object, sink: _Writer) -> None:
    rpc_gate = cast(TelegramRpcGate, gate)
    assert rpc_gate._photo_aux_lease is not None and rpc_gate._photo_aux_lease.sender is not None
    connection = cast(GuardedConnectionTcpFull, rpc_gate._photo_aux_lease.sender._connection)
    responses = [types.ResPQ(1, 2, b"pq", []), types.ServerDHParamsOk(1, 2, b"answer"), types.DhGenOk(1, 2, 3)]
    for response in responses:
        await asyncio.wait_for(sink.written.get(), 5)
        data = bytes(response)
        connection._recv_queue.put_nowait((struct.pack("<qqi", 0, 4, len(data)) + data, None))


async def _wire_request(sender: object, connection: GuardedConnectionTcpFull) -> _RequestState:
    owned = cast(GuardedMTProtoSender, sender)
    state = await asyncio.wait_for(owned._send_queue.next_state(), 5)
    await owned._prepare_state(state)
    assert owned.write_packet(connection._send_queue.get_nowait(), connection._send)
    return state


async def _answer_photo_message(main: object, main_conn: GuardedConnectionTcpFull, size: int) -> None:
    state = await _wire_request(main, main_conn)
    now = datetime.now(UTC)
    photo = types.Photo(5, 3, b"private", now, [types.PhotoSize("m", 8, 8, size)], 3)
    message = types.Message(7, types.PeerUser(100), date=now, message="", media=types.MessageMediaPhoto(photo=photo))
    state.future.set_result(types.messages.Messages(messages=[message], chats=[], users=[], topics=[]))


async def _answer_export(image_wire: _WireHarness) -> tuple[GuardedMTProtoSender, GuardedConnectionTcpFull]:
    gate, main, main_conn, _ = image_wire
    state = await _wire_request(main, main_conn)
    assert gate._photo_aux_lease is not None and gate._photo_aux_lease.sender is not None
    aux = gate._photo_aux_lease.sender
    aux_conn = cast(GuardedConnectionTcpFull, aux._connection)
    assert aux_conn._send_task is not None
    aux_conn._send_task.cancel()
    await asyncio.gather(aux_conn._send_task, return_exceptions=True)
    state.future.set_result(types.auth.ExportedAuthorization(id=12, bytes=b"private"))
    return aux, aux_conn


async def _drive_wire(image_wire: _WireHarness, sink: _Writer, ready: asyncio.Event, image: bytes) -> None:
    gate, main, main_conn, _ = image_wire
    await _answer_photo_message(main, main_conn, len(image))
    await asyncio.wait_for(ready.wait(), 5)
    await _answer_plain(gate, sink)
    aux, aux_conn = await _answer_export(image_wire)
    state = await _wire_request(aux, aux_conn)
    state.future.set_result(types.auth.Authorization(user=types.User(id=42)))
    for offset in range(0, len(image), 512 * 1024):
        state = await _wire_request(aux, aux_conn)
        state.future.set_result(
            types.upload.File(type=types.storage.FileJpeg(), mtime=0, bytes=image[offset : offset + 512 * 1024])
        )


@asynccontextmanager
async def _photo_worker(
    gate: TelegramRpcGate, tmp_path: Path
) -> AsyncIterator[tuple[sqlite3.Connection, MessageImageService, MessageImageWorker]]:
    db_path = tmp_path / "owner.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES(100,7,1,'other','{}')"
        )
        conn.execute("INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(100,7,1)")
        conn.execute("INSERT INTO daemon_state(key,value) VALUES('canonical_observation_sequence','1')")
    writer = await SQLiteWriter.open(db_path)
    sources = ActiveSources()
    await writer.run(sources.bind)
    scope = ImageScope(gate.capture_image_scope, gate.claim_image_scope, sources)
    service = MessageImageService(conn, writer, tmp_path / "images", scope, lambda: None)
    worker = MessageImageWorker(conn, writer, tmp_path / "images", scope, cast(TelegramImageGateway, gate))
    try:
        yield conn, service, worker
    finally:
        await worker.close()
        await writer.run(sources.unbind)
        await writer.aclose()
        conn.close()


async def _run_slices(worker: MessageImageWorker, times: tuple[int, ...]) -> None:
    for now in times:
        await run_ready_slice(worker, limit=32, now=now)


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_foreign_four_mebibytes_preserves_aux_lease_across_four_slices(
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mcp_telegram.telegram_image_download.PHOTO_MAX_SLICE_REQUESTS", 2)
    monkeypatch.setattr("mcp_telegram.telegram_rpc.PHOTO_MAX_SLICE_REQUESTS", 2)
    gate, _, _, main_sink = image_wire
    assert gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _id: types.InputPeerUser(100, 9))
    aux_sink, ready = _Writer(), asyncio.Event()
    _install_aux_socket(gate, monkeypatch, aux_sink, ready)
    image = b"\xff\xd8\xff" + b"x" * (4 * 1024 * 1024 - 5) + b"\xff\xd9"

    async with _photo_worker(gate, tmp_path) as (conn, service, worker):
        await service.prepare(100, 7)
        task = asyncio.create_task(_run_slices(worker, (100,) * 4))
        try:
            await _drive_wire(image_wire, aux_sink, ready, image)
            await asyncio.wait_for(task, 10)
            assert (await service.read(100, 7)).image_bytes == image
            assert conn.execute("SELECT state,remaining,setup_remaining FROM message_media_jobs").fetchone() == (
                "complete",
                142,
                94,
            )
            assert len(main_sink.frames) == 2 and len(aux_sink.frames) == 12
            assert gate._photo_aux_lease is None
        finally:
            await _cancel(task)


@pytest.mark.asyncio
async def test_interrupted_foreign_dc_setup_resumes_without_a_new_handshake(
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that ends before the import answer must leave the next one less to do."""
    gate, main, main_conn, _ = image_wire
    assert gate.session is not None
    gate._admission_scheduler._minimum_spacing_seconds = 0.0
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _id: types.InputPeerUser(100, 9))
    aux_sink, ready = _Writer(), asyncio.Event()
    _install_aux_socket(gate, monkeypatch, aux_sink, ready)
    handshakes: list[None] = []

    async def counted_auth(plain: object) -> tuple[AuthKey, int]:
        handshakes.append(None)
        return await _scripted_auth(plain)

    monkeypatch.setattr(authenticator, "do_authentication", counted_auth)
    image = b"\xff\xd8\xff" + b"x" * 60 + b"\xff\xd9"

    async def interrupted_then_retried(worker: MessageImageWorker) -> None:
        with pytest.raises(TelegramRpcThrottled):
            await _run_slices(worker, (100,))
        await _run_slices(worker, (100,))

    async with _photo_worker(gate, tmp_path) as (_conn, service, worker):
        await service.prepare(100, 7)
        task = asyncio.create_task(interrupted_then_retried(worker))
        try:
            await _answer_photo_message(main, main_conn, len(image))
            await asyncio.wait_for(ready.wait(), 5)
            await _answer_plain(gate, aux_sink)
            state = await _wire_request(*await _answer_export(image_wire))
            state.future.set_exception(TimeoutError("import answer never arrived"))

            aux, aux_conn = await _answer_export(image_wire)
            state = await _wire_request(aux, aux_conn)
            state.future.set_result(types.auth.Authorization(user=types.User(id=42)))
            state = await _wire_request(aux, aux_conn)
            state.future.set_result(types.upload.File(type=types.storage.FileJpeg(), mtime=0, bytes=image))
            await asyncio.wait_for(task, 10)
            assert (await service.read(100, 7)).image_bytes == image
            assert len(handshakes) == 1 and gate.account_safety_status() is None
        finally:
            await _cancel(task)
