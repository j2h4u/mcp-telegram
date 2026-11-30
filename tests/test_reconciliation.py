"""Tests for the entity-only dialog reconciliation worker."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import ChannelPrivateError, PeerIdInvalidError
from telethon.tl import types  # type: ignore[import-untyped]

from mcp_telegram.dialog_sync import (
    DialogLightReconciliationDemandAdapter,
    DialogLookupDeniedError,
    DialogReconciliationWorker,
)
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.telegram_demand import RpcAttemptBudget
from mcp_telegram.topics.refresh import TopicRefresher
from mcp_telegram.topics.sqlite_repository import SQLiteTopicSnapshotRepository
from mcp_telegram.topics.telegram_adapter import TelethonTelegramTopicGateway
from sqlite_writer_helpers import inline_writer
from tests.topic_test_helpers import seed_topic_account, topic_scope


@pytest.fixture
def sync_db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def shutdown_event() -> asyncio.Event:
    return asyncio.Event()


class _MockClient:
    def __init__(self) -> None:
        self.get_entity = AsyncMock()
        self.iter_dialogs = MagicMock()


@pytest.fixture
def mock_client() -> _MockClient:
    return _MockClient()


def _seed_dialog(conn: sqlite3.Connection, dialog_id: int, *, needs_refresh: int = 0, hidden: int = 0) -> None:
    with conn:
        conn.execute(
            "INSERT INTO dialogs (dialog_id, name, type, archived, pinned, snapshot_at, needs_refresh) "
            "VALUES (?, 'Old', 'user', 0, 0, 1700000000, ?)",
            (dialog_id, needs_refresh),
        )
        if hidden:
            conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (?,'access_lost')", (dialog_id,))


def _user(dialog_id: int, name: str = "Alice") -> object:
    return SimpleNamespace(id=dialog_id, access_hash=1, first_name=name, forum=False)


@pytest.mark.asyncio
async def test_recon_rejects_revoked_scope_even_without_profile_owner(
    sync_db: sqlite3.Connection, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    scope = topic_scope()

    class Client:
        capture_image_scope = scope.capture
        claim_image_scope = scope.claim

        async def get_entity(self, peer: object) -> types.User:
            scope.begin_change()
            return types.User(id=100, first_name="New", username="new")

    count = await DialogReconciliationWorker(
        Client(), sync_db, shutdown_event, writer=inline_writer(sync_db)
    ).run_light_pass()
    assert count == 0
    assert sync_db.execute("SELECT name,username,needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (
        "Old",
        None,
        1,
    )


@pytest.mark.asyncio
async def test_recon_rolls_back_if_scope_changes_during_publication(
    sync_db: sqlite3.Connection, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    seed_topic_account(sync_db, 100)
    scope = topic_scope()

    class Client:
        capture_image_scope = scope.capture
        claims = 0

        def claim_image_scope(self, token: object) -> bool:
            self.claims += 1
            return self.claims == 1

        async def get_entity(self, peer: object) -> types.User:
            return types.User(id=100, first_name="Alice", username="alice")

    with pytest.raises(RuntimeError, match="scope changed"):
        await DialogReconciliationWorker(
            Client(), sync_db, shutdown_event, writer=inline_writer(sync_db), profile_owner_account_id=1
        ).run_light_pass()
    assert sync_db.execute("SELECT name,needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == ("Old", 1)
    assert sync_db.execute("SELECT COUNT(*) FROM retained_peer_identity").fetchone() == (0,)
    assert sync_db.execute("SELECT COUNT(*) FROM entity_profile_semantic_snapshots").fetchone() == (0,)


@pytest.mark.asyncio
async def test_recon_retains_original_observation_time_and_records_deletion(
    sync_db: sqlite3.Connection, shutdown_event: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    seed_topic_account(sync_db, 100)
    scope = topic_scope()
    now = 100
    monkeypatch.setattr("mcp_telegram.dialog_sync.time.time", lambda: now)

    class Client:
        capture_image_scope = scope.capture
        claim_image_scope = scope.claim
        deleted = False

        async def get_entity(self, peer: object) -> types.User:
            nonlocal now
            now = 200 if self.deleted else 100
            return types.User(id=100, first_name="Alice", username="alice", deleted=self.deleted)

    client = Client()
    writer = inline_writer(sync_db)
    original_run = writer.run

    async def delayed_write[T](operation: Callable[[sqlite3.Connection], T]) -> T:
        nonlocal now
        now += 10
        return await original_run(operation)

    writer.run = delayed_write  # type: ignore[method-assign]
    worker = DialogReconciliationWorker(client, sync_db, shutdown_event, writer=writer, profile_owner_account_id=1)
    assert await worker.run_light_pass() == 1
    assert sync_db.execute(
        "SELECT field,value,observed_at FROM retained_peer_identity WHERE owner_account_id=1 ORDER BY field"
    ).fetchall() == [("name", "Alice", 100), ("username", "alice", 100)]
    sync_db.execute("UPDATE dialogs SET needs_refresh=1 WHERE dialog_id=100")
    sync_db.commit()
    client.deleted = True
    assert await worker.run_light_pass() == 1
    assert sync_db.execute(
        "SELECT field,value,observed_at FROM retained_peer_identity WHERE owner_account_id=1 ORDER BY field"
    ).fetchall() == [("name", "Alice", 100), ("username", "alice", 100)]
    assert sync_db.execute(
        "SELECT after_json,observed_at FROM entity_profile_change_events WHERE entity_id=100 AND change_key='user.deleted'"
    ).fetchall() == [("true", 200)]


@pytest.mark.asyncio
async def test_recon_light_pass_resets_needs_refresh_without_owning_identity(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    mock_client.get_entity.return_value = _user(100, "NewName")

    count = await DialogReconciliationWorker(
        mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
    ).run_light_pass()

    assert count == 1
    assert sync_db.execute("SELECT name, needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == ("Old", 0)


@pytest.mark.asyncio
async def test_recon_light_pass_persists_chat_creation_date(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    sync_db.execute("UPDATE dialogs SET created=? WHERE dialog_id=100", (123456789,))
    sync_db.commit()
    created = datetime(2019, 2, 3, 4, 5, 6, tzinfo=UTC)
    mock_client.get_entity.return_value = types.Chat(
        id=100,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=created,
        version=1,
    )

    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()
        == 1
    )
    assert sync_db.execute("SELECT created FROM dialogs WHERE dialog_id=100").fetchone() == (int(created.timestamp()),)


@pytest.mark.asyncio
async def test_recon_light_pass_preserves_known_creation_date_when_entity_omits_it(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    sync_db.execute("UPDATE dialogs SET created=? WHERE dialog_id=100", (123456789,))
    sync_db.commit()
    mock_client.get_entity.return_value = types.Chat(
        id=100,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=None,
        version=1,
    )

    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()
        == 1
    )
    assert sync_db.execute("SELECT created FROM dialogs WHERE dialog_id=100").fetchone() == (123456789,)


@pytest.mark.asyncio
async def test_recon_light_pass_skips_access_lost_and_clean_rows(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1, hidden=1)
    _seed_dialog(sync_db, 200, needs_refresh=0)

    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()
        == 0
    )
    mock_client.get_entity.assert_not_called()


@pytest.mark.asyncio
async def test_recon_light_pass_never_calls_iter_dialogs(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    mock_client.get_entity.return_value = _user(100)
    mock_client.iter_dialogs.side_effect = AssertionError("light pass must not enumerate dialogs")

    await DialogReconciliationWorker(
        mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
    ).run_light_pass()

    mock_client.iter_dialogs.assert_not_called()


@pytest.mark.asyncio
async def test_recon_light_pass_propagates_flood_and_keeps_excluded_sibling_runnable(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    _seed_dialog(sync_db, 200, needs_refresh=1)
    mock_client.get_entity.side_effect = [TelegramRpcThrottled(retry_after_seconds=1), _user(200, "B")]
    worker = DialogReconciliationWorker(mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db))
    adapter = DialogLightReconciliationDemandAdapter(worker, account_id=123)

    first = adapter.status(0.0)
    assert first is not None and first.selected is not None
    with pytest.raises(TelegramRpcThrottled):
        await adapter.run_slice(RpcAttemptBudget(limit=1, selected=first.selected))
    assert mock_client.get_entity.await_count == 1
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (1,)

    sibling = adapter.status(0.0, excluded=frozenset({first.selected}))
    assert sibling is not None and sibling.selected is not None
    assert sibling.selected.key.target == "200"
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=sibling.selected))

    assert outcome.kind.value == "progressed"
    assert mock_client.get_entity.await_count == 2
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (1,)
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=200").fetchone() == (0,)


@pytest.mark.asyncio
async def test_recon_light_pass_flood_wait_returns_on_shutdown(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    mock_client.get_entity.side_effect = TelegramRpcThrottled(retry_after_seconds=3600)
    shutdown_event.set()

    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()
        == 0
    )
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (1,)


@pytest.mark.asyncio
async def test_recon_light_pass_access_lost_preserves_dialog(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    sync_db.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (100, 'syncing')")
    sync_db.commit()
    mock_client.get_entity.side_effect = ChannelPrivateError(request=None)

    with pytest.raises(DialogLookupDeniedError):
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()

    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=100").fetchone() == ("syncing",)
    assert sync_db.execute("SELECT name FROM dialogs WHERE dialog_id=100").fetchone() == ("Old",)


@pytest.mark.asyncio
async def test_recon_light_pass_peer_invalid_leaves_dirty(
    sync_db: sqlite3.Connection,
    mock_client: _MockClient,
    shutdown_event: asyncio.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    mock_client.get_entity.side_effect = PeerIdInvalidError(request=None)

    with caplog.at_level(logging.WARNING):
        assert (
            await DialogReconciliationWorker(
                mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
            ).run_light_pass()
            == 0
        )

    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (1,)
    assert any("recon_light_pass_peer_invalid" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_recon_light_pass_emits_complete_log(
    sync_db: sqlite3.Connection,
    mock_client: _MockClient,
    shutdown_event: asyncio.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    mock_client.get_entity.return_value = _user(100)

    with caplog.at_level(logging.INFO):
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()

    assert any("recon_light_pass_complete count=1" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_refresh_forum_topics_upserts(sync_db: sqlite3.Connection, shutdown_event: asyncio.Event) -> None:
    entity = MagicMock(forum=True)
    topic = SimpleNamespace(id=1, title="General", icon_emoji_id=None, date=None)
    topic_client = AsyncMock(return_value=SimpleNamespace(topics=[topic]))
    seed_topic_account(sync_db, 999)
    scope = topic_scope()
    worker = DialogReconciliationWorker(
        topic_client,
        sync_db,
        shutdown_event,
        TopicRefresher(
            TelethonTelegramTopicGateway(topic_client),
            SQLiteTopicSnapshotRepository(sync_db),
            writer=inline_writer(sync_db),
            capture_scope=scope.capture,
            claim_scope=scope.claim,
        ),
        writer=inline_writer(sync_db),
    )

    assert await worker._refresh_forum_topics(999, entity) == 1
    assert sync_db.execute("SELECT title FROM topic_metadata WHERE dialog_id=999 AND topic_id=1").fetchone() == (
        "General",
    )


@pytest.mark.asyncio
async def test_light_pass_refreshes_forum_topics(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 777, needs_refresh=1)
    entity = MagicMock(forum=True, first_name=None, last_name=None, title="Forum Group")
    entity.username = None
    entity.participants_count = None
    entity.date = None
    mock_client.get_entity.return_value = entity
    topic_client = AsyncMock(return_value=SimpleNamespace(topics=[]))
    seed_topic_account(sync_db, 777)
    scope = topic_scope()
    worker = DialogReconciliationWorker(
        mock_client,
        sync_db,
        shutdown_event,
        TopicRefresher(
            TelethonTelegramTopicGateway(topic_client),
            SQLiteTopicSnapshotRepository(sync_db),
            writer=inline_writer(sync_db),
            capture_scope=scope.capture,
            claim_scope=scope.claim,
        ),
        writer=inline_writer(sync_db),
    )
    with patch.object(worker, "_refresh_forum_topics", wraps=worker._refresh_forum_topics) as refresh:
        await worker.run_light_pass()

    refresh.assert_called_once_with(777, entity)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "chat", "channel", "min_channel"])
async def test_light_reconciliation_publishes_identity_from_actual_fetched_entity(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event, kind: str
) -> None:
    from mcp_telegram.dialog_identity import read_dialog_identities
    from mcp_telegram.models import DialogType

    now = datetime.now(UTC)
    if kind == "user":
        peer, entity = 301, types.User(id=301, first_name="Fetched user", username="fetched")
        expected_type = DialogType.USER
    elif kind == "chat":
        peer = -301
        entity = types.Chat(
            id=301, title="Fetched group", photo=types.ChatPhotoEmpty(), participants_count=2, date=now, version=1
        )
        expected_type = DialogType.GROUP
    else:
        peer = -1000000000301
        entity = types.Channel(
            id=301,
            title="Fetched channel",
            photo=types.ChatPhotoEmpty(),
            date=now,
            broadcast=True,
            min=kind == "min_channel",
        )
        expected_type = DialogType.SUPERGROUP if kind == "min_channel" else DialogType.CHANNEL
    _seed_dialog(sync_db, peer, needs_refresh=1)
    sync_db.execute("UPDATE dialogs SET name=NULL,type='supergroup' WHERE dialog_id=?", (peer,))
    sync_db.commit()
    mock_client.get_entity.return_value = entity

    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass(refresh_topics=False)
        == 1
    )
    identity = read_dialog_identities(sync_db, [peer])[peer]
    assert identity.name is not None and identity.name.startswith("Fetched")
    assert identity.dialog_type is expected_type
    assert identity.complete is (kind != "min_channel")
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=?", (peer,)).fetchone() == (0,)
    mock_client.get_entity.assert_awaited_once_with(peer)


@pytest.mark.asyncio
async def test_light_reconciliation_does_not_overwrite_identity_refreshed_during_fetch(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    from mcp_telegram.dialog_identity import capture_identity_baseline, publish_dialog_identity, read_dialog_identities
    from mcp_telegram.dialog_identity_contracts import DialogIdentityObservation
    from mcp_telegram.sync_transactions import write_transaction

    _seed_dialog(sync_db, 302, needs_refresh=1)

    async def fetch_entity(peer: int) -> object:
        revision = capture_identity_baseline(sync_db, peer)
        with write_transaction(sync_db):
            assert publish_dialog_identity(
                sync_db,
                peer,
                DialogIdentityObservation(peer, "Directory name", "directory", "user", True, "directory", 100),
                revision,
            )
        return types.User(id=peer, first_name="Older response", username="older")

    mock_client.get_entity.side_effect = fetch_entity
    assert (
        await DialogReconciliationWorker(
            mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)
        ).run_light_pass()
        == 1
    )
    identity = read_dialog_identities(sync_db, [302])[302]
    assert (identity.name, identity.username, identity.source) == ("Directory name", "directory", "directory")
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=302").fetchone() == (0,)


@pytest.mark.asyncio
async def test_denied_profile_lookup_retries_without_revoking_history(
    sync_db: sqlite3.Connection, mock_client: _MockClient, shutdown_event: asyncio.Event
) -> None:
    _seed_dialog(sync_db, 100, needs_refresh=1)
    sync_db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES(100,'syncing')")
    sync_db.commit()
    mock_client.get_entity.side_effect = ChannelPrivateError(request=None)
    adapter = DialogLightReconciliationDemandAdapter(
        DialogReconciliationWorker(mock_client, sync_db, shutdown_event, writer=inline_writer(sync_db)), account_id=123
    )
    status = adapter.status(0.0)
    assert status is not None and status.selected is not None
    outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
    assert outcome.kind.value == "retryable_failure"
    assert sync_db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=100").fetchone() == ("syncing",)
    assert sync_db.execute("SELECT needs_refresh FROM dialogs WHERE dialog_id=100").fetchone() == (1,)
