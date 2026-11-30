"""Session peer durability and deferred checkpoint mirroring after delivery."""

# pyright: reportAny=false

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
from collections.abc import Awaitable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from telethon import TelegramClient, events, types
from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession

from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.state import telegram_session_lease
from mcp_telegram.telegram_rpc import TelegramRpcGate
from test_update_delivery import (
    DATE,
    _client,
    _database,
    _message,
    _mixed,
    _pending,
    _prepare_migration_transport,
    _safe,
    _saved,
)

CHANNEL = -1_000_000_000_123
UNTRACKED_CHANNEL = -1_000_000_000_789


def _pause_admission(
    client: TelegramRpcGate, monkeypatch: pytest.MonkeyPatch, entered: asyncio.Event, release: asyncio.Event
) -> None:
    repository = client._delivery_repository
    assert repository is not None
    admit = repository.admit

    async def hold(payload: bytes, count: int) -> tuple[tuple[int, int], ...]:
        entered.set()
        await release.wait()
        return await admit(payload, count)

    monkeypatch.setattr(repository, "admit", hold)


@pytest.mark.parametrize("wait_point", ["prior", "admit"])
@pytest.mark.parametrize("new_hash", [111, 222])
async def test_live_wait_preserves_later_session_facts_and_packet_entities(  # noqa: PLR0915 - complete ordering scenario
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_point: str, new_hash: int
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    seen: list[str | None] = []
    release = asyncio.Event()
    entered = asyncio.Event()
    task: asyncio.Task[list[object]] | None = None

    async def observe(update: object) -> None:
        if getattr(getattr(update, "message", None), "id", None) == 14:
            seen.append(cast(types.User, vars(update)["_entities"][55]).first_name)

    client.add_event_handler(observe, events.Raw())
    with telegram_session_lease(tmp_path) as lease:
        client._session_lease = None
        client.bind_session_lease(lease)
        try:
            await client.start_update_delivery(99)
            previous = await _mixed(client) if wait_point == "prior" else []
            if wait_point == "admit":
                _pause_admission(client, monkeypatch, entered, release)
            update = types.UpdateNewMessage(_message(14), 13, 1)
            task = asyncio.create_task(
                client._preprocess_updates([update], [types.User(55, access_hash=111, first_name="old")], [])
            )
            if wait_point == "admit":
                await entered.wait()
            else:
                await asyncio.sleep(0)
                assert not task.done()
            assert client._mb_entity_cache.get(55) is None
            session.process_entities([types.User(55, access_hash=new_hash, first_name="new")])
            session.save()
            if previous:
                for item in previous:
                    await client._dispatch_update(item)
            release.set()
            for item in await task:
                await client._dispatch_update(item)
            assert _peer_row(tmp_path / "session.session", 55) == (new_hash, "new")
            peer = client.retained_draft_peer(55)
            assert isinstance(peer, types.InputPeerUser) and peer.access_hash == new_hash
            input_peer = await client.get_input_entity(types.PeerUser(55))
            assert isinstance(input_peer, types.InputPeerUser) and input_peer.access_hash == new_hash
            assert seen == ["old"]
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if client._session_pin is not None:
                client._session_pin._release()
            session.close()
            await writer.aclose()


@pytest.mark.parametrize("wait_point", ["prior", "admit"])
async def test_channel_cache_uses_later_session_hash_after_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_point: str
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    entered, release = asyncio.Event(), asyncio.Event()
    task: asyncio.Task[list[object]] | None = None
    with telegram_session_lease(tmp_path) as lease:
        client._session_lease = None
        client.bind_session_lease(lease)
        try:
            await client.start_update_delivery(99)
            previous = await _mixed(client) if wait_point == "prior" else []
            if wait_point == "admit":
                _pause_admission(client, monkeypatch, entered, release)
            update = types.UpdateNewMessage(_message(14), 13, 1)
            task = asyncio.create_task(
                client._preprocess_updates([update], [], [types.ChannelForbidden(123, 111, "old")])
            )
            if wait_point == "admit":
                await entered.wait()
            else:
                await asyncio.sleep(0)
                assert not task.done()
            cached = client._mb_entity_cache.get(123)
            assert cached is not None and cached.hash == 456
            _put_channel(session, 222, title="new")
            session.save()
            for item in previous:
                await client._dispatch_update(item)
            release.set()
            for item in await task:
                await client._dispatch_update(item)
            peer = await client.get_input_entity(types.PeerChannel(123))
            assert isinstance(peer, types.InputPeerChannel) and peer.access_hash == 222
            assert _peer_row(tmp_path / "session.session", CHANNEL) == (222, "new")
            assert cast(types.ChannelForbidden, vars(update)["_entities"][CHANNEL]).title == "old"
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if client._session_pin is not None:
                client._session_pin._release()
            session.close()
            await writer.aclose()


@pytest.mark.integration
@pytest.mark.parametrize("phase", ["prior", "admit", "after_admit"])
async def test_hard_exit_cannot_publish_checkpoint_before_session_peer(tmp_path: Path, phase: str) -> None:
    path = _database(tmp_path)
    script = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from telethon import types
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.state import telegram_session_lease
from test_update_delivery import _client, _message, _mixed
async def main():
    root=Path(sys.argv[1]); phase=sys.argv[2]
    print('opening writer', flush=True)
    writer=await SQLiteWriter.open(root/'sync.db')
    client=_client(root/'session',writer); client._session_lease=None
    with telegram_session_lease(root) as lease:
        client.bind_session_lease(lease)
        await client.start_update_delivery(99)
        print('delivery ready', flush=True)
        if phase == 'prior':
            await _mixed(client)
            task=asyncio.create_task(client._preprocess_updates(
                [types.UpdateNewMessage(_message(14),13,1)], [types.User(55,access_hash=111,first_name='old')], []))
            await asyncio.sleep(0)
            assert not task.done()
            os._exit(0)
        original_admit=client._delivery_repository.admit
        async def crash(payload, count):
            if phase == 'after_admit':
                client.session.process_entities([types.User(55,access_hash=222,first_name='new')])
                client.session.save()
                print('session saved; admitting', flush=True)
                await original_admit(payload,count)
                print('admission committed', flush=True)
            os._exit(0)
        client._delivery_repository.admit=crash
        await client._preprocess_updates(
            [types.UpdateNewMessage(_message(14),13,1)], [types.User(55,access_hash=111,first_name='old')], [])
asyncio.run(main())
"""
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(tmp_path), phase],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _safe(path).pts == 10
    assert (_pending(path) is not None) == (phase != "admit")
    expected = {"prior": None, "admit": (111, "old"), "after_admit": (222, "new")}
    assert _peer_row(tmp_path / "session.session", 55) == expected[phase]
    if phase == "after_admit":
        writer = await SQLiteWriter.open(path)
        reopened = _client(tmp_path / "session", writer, channel=False)
        seen: list[str | None] = []

        async def observe(update: object) -> None:
            seen.append(cast(types.User, vars(update)["_entities"][55]).first_name)

        reopened.add_event_handler(observe, events.Raw())
        with telegram_session_lease(tmp_path) as lease:
            reopened._session_lease = None
            reopened.bind_session_lease(lease)
            try:
                await reopened.start_update_delivery(99)
                assert _pending(path) is None
                assert _peer_row(tmp_path / "session.session", 55) == (222, "new")
                assert seen == ["old"]
            finally:
                if reopened._session_pin is not None:
                    reopened._session_pin._release()
                cast(SQLiteSession, reopened.session).close()
                await writer.aclose()


@pytest.mark.parametrize("invalid", ["lease", "account", "storage", "not_ready"])
async def test_peer_acceptance_requires_verified_current_owner(tmp_path: Path, invalid: str) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    with telegram_session_lease(tmp_path) as lease:
        client._session_lease = None
        client.bind_session_lease(lease)
        try:
            await client.start_update_delivery(99)
            if invalid == "lease":
                lease._revoke()
            elif invalid == "account":
                client._delivery_account_id = 100
            elif invalid == "storage":
                assert client._safety is not None
                client._safety._storage_failed = True
            else:
                client._delivery_ready.clear()
            with pytest.raises(RuntimeError):
                await client._preprocess_updates([], [types.User(55, access_hash=111, first_name="old")], [])
            assert _peer_row(tmp_path / "session.session", 55) is None
            assert _pending(path) is None and _safe(path).pts == 10
        finally:
            if client._session_pin is not None:
                client._session_pin._release()
            session.close()
            await writer.aclose()


@pytest.mark.parametrize("wait_point", ["prior", "admit"])
@pytest.mark.parametrize("revocation", ["lease", "scope_aba"])
async def test_scope_revocation_rejects_dispatch_without_erasing_accepted_peers(  # noqa: PLR0915 - complete scope race
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_point: str, revocation: str
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    entered, release = asyncio.Event(), asyncio.Event()
    task: asyncio.Task[list[object]] | None = None
    with telegram_session_lease(tmp_path) as lease:
        client._session_lease = None
        client.bind_session_lease(lease)
        try:
            await client.start_update_delivery(99)
            previous = await _mixed(client) if wait_point == "prior" else []
            repository = client._delivery_repository
            assert repository is not None
            admit = repository.admit
            if wait_point == "admit":

                async def hold(payload: bytes, count: int) -> tuple[tuple[int, int], ...]:
                    tokens = await admit(payload, count)
                    entered.set()
                    await release.wait()
                    return tokens

                monkeypatch.setattr(repository, "admit", hold)
            task = asyncio.create_task(
                client._preprocess_updates(
                    [types.UpdateNewMessage(_message(14), 13, 1)],
                    [types.User(55, access_hash=111, first_name="old")],
                    [],
                )
            )
            if wait_point == "admit":
                await entered.wait()
            else:
                await asyncio.sleep(0)
                assert not task.done()
            session.process_entities([types.User(55, access_hash=222, first_name="new")])
            session.save()
            if revocation == "lease":
                lease._revoke()
            else:
                with client._image_identity_change():
                    pass
                assert client.capture_image_scope() is not None
            for item in previous:
                await client._dispatch_update(item)
            release.set()
            with pytest.raises(RuntimeError, match="peer authorization changed"):
                await task
            assert _peer_row(tmp_path / "session.session", 55) == (222, "new")
            assert client._mb_entity_cache.get(55) is None
            assert (_pending(path) is not None) == (wait_point == "admit")
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if client._session_pin is not None:
                client._session_pin._release()
            session.close()
            await writer.aclose()


def _peer_row(path: Path, peer_id: int) -> tuple[int, str | None] | None:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as reader:
        return reader.execute("SELECT hash, name FROM entities WHERE id=?", (peer_id,)).fetchone()


@pytest.mark.parametrize("session_hash", [0, 222])
async def test_replay_preserves_newer_session_peer_and_passes_original_packet_to_callback(
    tmp_path: Path, session_hash: int
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    reopened = None
    try:
        await client.start_update_delivery(99)
        await _mixed(client, users=[types.User(55, access_hash=111, first_name="old")])
        session = cast(SQLiteSession, client.session)
        session.process_entities([types.User(55, access_hash=222, first_name="new")])
        assert session._conn is not None
        session._conn.execute("UPDATE entities SET hash=? WHERE id=55", (session_hash,))
        session.save()
        session.close()
        reopened = _client(tmp_path / "session", writer, channel=False)
        observed: list[str | None] = []

        async def observe(update: object) -> None:
            observed.append(cast(types.User, vars(update)["_entities"][55]).first_name)

        reopened.add_event_handler(observe, events.Raw())
        await reopened.start_update_delivery(99)
        assert observed and set(observed) == {"old"}
        assert _peer_row(tmp_path / "session.session", 55) == (session_hash or 111, "new")
        assert _pending(path) is None and _safe(path).pts == 12
    finally:
        if reopened is not None:
            cast(SQLiteSession, reopened.session).close()
        cast(SQLiteSession, client.session).close()
        await writer.aclose()


async def test_completed_restore_preserves_newer_channel_and_repairs_missing_material(tmp_path: Path) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    try:
        await client.start_update_delivery(99)
        for update in await _mixed(client, chats=[types.ChannelForbidden(123, 777, "old")]):
            await client._dispatch_update(update)
        _put_channel(session, 888, title="new")
        session.save()
        client._restore_delivery_message_box(99)
        session.save()
        assert _peer_row(tmp_path / "session.session", CHANNEL) == (888, "new")
        cached = client._mb_entity_cache.get(123)
        assert cached is not None and cached.hash == 888
        assert session._conn is not None
        session._conn.execute(
            "UPDATE entities SET hash=0, username='retained', phone='123', date=12345 WHERE id=?", (CHANNEL,)
        )
        client._restore_delivery_message_box(99)
        session.save()
        assert _peer_row(tmp_path / "session.session", CHANNEL) == (777, "new")
        with closing(sqlite3.connect(f"file:{tmp_path / 'session.session'}?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT username, phone, date FROM entities WHERE id=?", (CHANNEL,)).fetchone() == (
                "retained",
                123,
                12345,
            )
        session._conn.execute("DELETE FROM entities WHERE id=?", (CHANNEL,))
        client._restore_delivery_message_box(99)
        session.save()
        assert _peer_row(tmp_path / "session.session", CHANNEL) == (777, None)
        cached = client._mb_entity_cache.get(123)
        assert cached is not None and cached.hash == 777
    finally:
        session.close()
        await writer.aclose()


def _durable_peers(path: Path) -> dict[int, int]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as reader:
        return dict(reader.execute("SELECT id,hash FROM entities"))


def _put_channel(session: SQLiteSession, access_hash: int, *, title: str = "fixture") -> None:
    session.process_entities(
        types.contacts.ResolvedPeer(types.PeerChannel(123), [types.ChannelForbidden(123, access_hash, title)], [])
    )


async def _complete_peer_batch(client: TelegramRpcGate) -> None:
    # This full hash is intentionally available only in Session, not the safe vector.
    _put_channel(cast(SQLiteSession, client.session), 888)
    client._mb_entity_cache.hash_map.clear()
    updates = await _mixed(
        client,
        users=[types.User(55, access_hash=555, first_name="fixture")],
        chats=[types.ChannelForbidden(789, 7890, "untracked fixture")],
    )
    for update in updates:
        await client._dispatch_update(update)


@dataclass
class _SessionWrites:
    saves: int = 0
    synthetic: list[tuple[int, int]] = field(default_factory=list)
    statements: list[str] = field(default_factory=list)


def _observe_writes(session: SQLiteSession, monkeypatch: pytest.MonkeyPatch) -> _SessionWrites:
    writes = _SessionWrites()
    original_process, original_save = session.process_entities, session.save

    def process(entity: object) -> None:
        if isinstance(entity, types.contacts.ResolvedPeer):
            writes.synthetic.extend(
                (channel.id, channel.access_hash)
                for channel in entity.chats
                if isinstance(channel, types.ChannelForbidden) and channel.title == ""
            )
        original_process(entity)

    def save() -> None:
        writes.saves += 1
        original_save()

    def forbidden_checkpoint(*_args: object) -> None:
        raise AssertionError("completion must not write Session checkpoints")

    monkeypatch.setattr(session, "process_entities", process)
    monkeypatch.setattr(session, "save", save)
    monkeypatch.setattr(session, "set_update_state", forbidden_checkpoint)
    assert session._conn is not None
    session._conn.set_trace_callback(writes.statements.append)
    return writes


@pytest.mark.parametrize(
    ("state", "expected_hash", "synthetic"),
    [
        ("same", 456, 0),
        ("missing", 456, 1),
        ("different", 999, 0),
        ("full", 999, 0),
        ("min", 456, 0),
        ("empty", None, 0),
    ],
)
async def test_completion_only_saves_peer_material_and_avoids_redundant_channel_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, expected_hash: int | None, synthetic: int
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer, channel=state != "empty")
    session = cast(SQLiteSession, client.session)
    try:
        await client.start_update_delivery(99)
        if state == "missing":
            assert session._conn is not None
            session._conn.execute("DELETE FROM entities WHERE id=?", (CHANNEL,))
            session.save()
        elif state == "different":
            _put_channel(session, 999)
            session.save()
        writes = _observe_writes(session, monkeypatch)
        chats: list[types.TypeChat] = []
        if state == "min":
            chats = [types.Channel(123, "min", types.ChatPhotoEmpty(), DATE, min=True, access_hash=777)]
        elif state == "full":
            chats = [types.ChannelForbidden(123, 777, "full")]
        updates = (
            await client._preprocess_updates([], [], []) if state == "empty" else await _mixed(client, chats=chats)
        )
        if state == "full":
            _put_channel(session, 999, title="intervening")
        for update in updates:
            await client._dispatch_update(update)
        assert _pending(path) is None
        assert _safe(path).pts == (10 if state == "empty" else 12)
        assert _saved(client)[0][0] == 10
        assert _durable_peers(Path(session.filename)).get(CHANNEL) == expected_hash
        assert writes.saves == 1 + bool(chats) and len(writes.synthetic) == synthetic
        if state in ("same", "min", "empty"):
            assert not [
                sql
                for sql in writes.statements
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "BEGIN", "COMMIT"))
            ]
    finally:
        session.close()
        await writer.aclose()


async def test_entity_commit_precedes_canonical_completion_without_session_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    try:
        await client.start_update_delivery(99)
        repository = client._delivery_repository
        assert repository is not None
        complete = repository.complete

        async def verify_then_complete(snapshot: str) -> None:
            assert _durable_peers(tmp_path / "session.session") == {
                0: 99,
                55: 555,
                CHANNEL: 888,
                UNTRACKED_CHANNEL: 7890,
            }
            assert _pending(path) is not None and _safe(path).pts == 10
            await complete(snapshot)

        monkeypatch.setattr(repository, "complete", verify_then_complete)
        await _complete_peer_batch(client)
        assert _pending(path) is None
        assert _safe(path).channel_hashes == {} and _safe(path).channels == {123: 21}
        assert _saved(client)[0][0] == 10
    finally:
        cast(SQLiteSession, client.session).close()
        await writer.aclose()


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("phase", ["admission", "completion"])
async def test_session_save_failure_retains_old_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool, phase: str
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    try:
        await client.start_update_delivery(99)
        save = session.save
        calls = 0

        def fail_save() -> None:
            nonlocal calls
            calls += 1
            if phase == "completion" and calls == 1:
                save()
                return
            if committed:
                save()
            raise OSError("fixture Session save failure")

        monkeypatch.setattr(session, "save", fail_save)
        with pytest.raises(OSError, match="Session save failure"):
            await _complete_peer_batch(client)
        assert (_pending(path) is not None) == (phase == "completion")
        assert _safe(path).pts == 10
        assert client._delivery_safe is not None and client._delivery_safe.pts == 10
        assert client._delivery_failure.is_set() and _saved(client)[0][0] == 10
        assert (_durable_peers(tmp_path / "session.session").get(55) == 555) == (committed or phase == "completion")
    finally:
        session.close()
        await writer.aclose()


@pytest.mark.parametrize("owner", ["keepalive", "auth"])
async def test_vendor_lifecycle_flush_keeps_pending_head_private_and_saves_peer_auth_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    path = _database(tmp_path)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer)
    session = cast(SQLiteSession, client.session)
    _prepare_migration_transport(client, monkeypatch)
    sender = client._main_sender
    assert sender is not None
    original_wait = asyncio.wait_for

    async def keepalive_tick(awaitable: Awaitable[object], timeout: float | None) -> object:
        if timeout == 60:
            assert isinstance(awaitable, asyncio.Future)
            awaitable.cancel()
            raise TimeoutError
        return await original_wait(awaitable, timeout)

    try:
        await client.start_update_delivery(99)
        baseline = _saved(client)
        await _mixed(client)
        session.process_entities(
            types.contacts.ResolvedPeer(types.PeerUser(66), [], [types.User(66, access_hash=666, first_name="fixture")])
        )
        session.set_dc(2, "offline.invalid", 443)
        if owner == "keepalive":
            monkeypatch.setattr(asyncio, "wait_for", keepalive_tick)
            monkeypatch.setattr(sender, "_keepalive_ping", lambda _random_id: setattr(sender, "_user_connected", False))
            await TelegramClient._keepalive_loop(client)
        else:
            await TelegramClient._auth_key_callback(client, AuthKey(b"\x01" * 256))
            with closing(sqlite3.connect(f"file:{session.filename}?mode=ro", uri=True)) as reader:
                assert reader.execute("SELECT auth_key FROM sessions").fetchone()[0] == b"\x01" * 256
        assert _saved(client) == baseline
        assert _pending(path) is not None and _safe(path).pts == 10
        assert _durable_peers(Path(session.filename))[66] == 666
    finally:
        try:
            await client.close_rpc_scheduler()
        finally:
            session.close()
            await writer.aclose()


@pytest.mark.integration
async def test_hard_exit_after_completion_keeps_session_only_peers_and_restarts_without_replay(tmp_path: Path) -> None:
    path = _database(tmp_path)
    script = """
import asyncio,os,sys
from pathlib import Path
sys.path.insert(0,'tests')
from test_update_delivery import _client
from test_update_delivery_session import _complete_peer_batch
from mcp_telegram.sqlite_writer import SQLiteWriter
async def main():
    root=Path(sys.argv[1]);writer=await SQLiteWriter.open(root/'sync.db')
    client=_client(root/'session',writer);await client.start_update_delivery(99)
    await _complete_peer_batch(client)
    os._exit(0)
asyncio.run(main())
"""
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _durable_peers(tmp_path / "session.session")[55] == 555
    assert _durable_peers(tmp_path / "session.session")[UNTRACKED_CHANNEL] == 7890
    assert _durable_peers(tmp_path / "session.session")[CHANNEL] == 888
    assert _pending(path) is None and _safe(path).pts == 12
    with closing(sqlite3.connect(f"file:{tmp_path / 'session.session'}?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT pts FROM update_state WHERE id=0").fetchone() == (10,)
    writer = await SQLiteWriter.open(path)
    client = _client(tmp_path / "session", writer, channel=False)

    async def unexpected(_update: object) -> None:
        raise AssertionError("completed payload must not replay")

    client.add_event_handler(unexpected, events.Raw())
    try:
        await client.start_update_delivery(99)
        safe = _safe(path)
        account, channels = client._message_box.session_state()
        assert (account["pts"], account["qts"], account["seq"], channels) == (
            safe.pts,
            safe.qts,
            safe.seq,
            safe.channels,
        )
        assert _saved(client)[0][:3] == (12, 4, 1)
        peer = cast(SQLiteSession, client.session).get_input_entity(types.PeerChannel(123))
        assert isinstance(peer, types.InputPeerChannel) and peer.access_hash == 888
    finally:
        cast(SQLiteSession, client.session).close()
        await writer.aclose()
