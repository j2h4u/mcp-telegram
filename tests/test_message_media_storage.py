"""TG-423 contract tests for v115 media migration, purge, and streaming partial storage."""

import hashlib
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
from telethon.tl import types

import mcp_telegram.sync_db as sync_db
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.image_authorization import ActiveSources, ScopeCell
from mcp_telegram.message_images.contracts import ImageScope
from mcp_telegram.message_images.repository import current_source
from mcp_telegram.message_images.store import (
    PartialChunk,
    append_partial_chunk,
    cleanup_unpublished,
    finalize_partial,
    generate_partial_filename,
    hash_partial_prefix,
    truncate_partial,
)
from mcp_telegram.message_images.worker import MessageImageWorker
from mcp_telegram.messages.sqlite_bundle import (
    insert_messages_with_fts,
    record_message_deletions,
    record_nonchannel_deletions,
)
from mcp_telegram.messages.telegram_adapter import extract_message_row
from mcp_telegram.observation_order import allocate_observation_order
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_image_download import TelegramImageGateway


def _doc_message(
    message_id: int,
    doc_id: int,
    *,
    filename: str = "report.pdf",
    caption: str = "",
    ephemeral: tuple[int | None, int | None] = (None, None),
) -> types.Message:
    ttl, period = ephemeral
    now = datetime.now(UTC)
    doc = types.Document(
        id=doc_id,
        access_hash=777,
        file_reference=b"ref",
        date=now,
        mime_type="application/pdf",
        size=1024,
        dc_id=2,
        attributes=[types.DocumentAttributeFilename(filename)],
    )
    return types.Message(
        id=message_id,
        peer_id=types.PeerUser(55),
        date=now,
        message=caption,
        media=types.MessageMediaDocument(document=doc, ttl_seconds=ttl),
        ttl_period=period,
    )


def test_v114_document_row_migrates_with_null_kind_and_is_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "v114.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 114)
        ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) "
            'VALUES(55,10,100,\'document\',\'{"file_name":"old.pdf","size":2048}\')'
        )
        conn.execute("INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(55,10,5)")
        conn.execute("INSERT INTO message_image_sources VALUES(55,10,NULL,5,1)")
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES(55,11,100,'photo','{}')"
        )
        conn.execute("INSERT INTO message_image_sources VALUES(55,11,999,6,1)")
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn:
        doc_source = current_source(conn, 55, 10)
        assert doc_source is not None
        assert doc_source.object_kind is None
        assert doc_source.object_id is None
        assert doc_source.supported is True
        photo_source = current_source(conn, 55, 11)
        assert photo_source is not None
        assert photo_source.object_kind == "photo"
        assert photo_source.object_id == 999
        assert photo_source.supported is True


@pytest.mark.parametrize(("ttl", "period"), [(30, None), (None, 86400)])
def test_ephemeral_document_is_ineligible_but_metadata_preserved(
    tmp_path: Path, ttl: int | None, period: int | None
) -> None:
    path = tmp_path / "ephemeral.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        extracted = replace(
            extract_message_row(55, _doc_message(10, 501, filename="secret/../../a.pdf", ephemeral=(ttl, period))),
            observation_order=allocate_observation_order(conn),
        )
        insert_messages_with_fts(conn, [extracted])
        source = current_source(conn, 55, 10)
        assert source is not None
        assert source.supported is False
        assert source.object_kind == "document"
        assert source.object_id == 501
        assert source.mime_type == "application/pdf"
        assert source.byte_size == 1024
        assert source.original_filename is not None
        assert "/" not in source.original_filename
        assert conn.execute("SELECT media_kind FROM messages WHERE dialog_id=55 AND message_id=10").fetchone() == (
            "document",
        )


def test_deletion_and_replacement_purge_jobs_and_artifacts_while_caption_edit_keeps_them(tmp_path: Path) -> None:
    path = tmp_path / "purge.db"
    ensure_sync_schema(path)
    now = int(time.time())
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        doc1 = replace(
            extract_message_row(55, _doc_message(10, 501, caption="v1")),
            observation_order=allocate_observation_order(conn),
        )
        insert_messages_with_fts(conn, [doc1])
        conn.execute(
            "INSERT INTO message_media_jobs(account_id,dialog_id,message_id,state,attempt_generation,"
            "source_generation,media_object_kind,media_object_id,remaining,setup_remaining) "
            "VALUES(42,55,10,'complete',1,1,'document',501,10,5)"
        )
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,55,10,'document',501,1,?,?,1024,'application/pdf','report.pdf',NULL,NULL,?)",
            ("a" * 32 + ".bin", "0" * 64, now + 900),
        )
        # Caption edit keeps artifact & job intact.
        caption_edit = replace(
            extract_message_row(55, _doc_message(10, 501, caption="v2")),
            observation_order=allocate_observation_order(conn),
        )
        insert_messages_with_fts(conn, [caption_edit], reaction_source="message_edit")
        assert conn.execute("SELECT COUNT(*) FROM message_media_artifacts").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM message_media_jobs").fetchone() == (1,)
        # Replacing attachment identity purges both.
        replaced = replace(
            extract_message_row(55, _doc_message(10, 502, caption="v3")),
            observation_order=allocate_observation_order(conn),
        )
        insert_messages_with_fts(conn, [replaced], reaction_source="message_edit")
        assert conn.execute("SELECT COUNT(*) FROM message_media_artifacts").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM message_media_jobs").fetchone() == (0,)
        # Re-insert and test dialog deletion purge.
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,55,10,'document',502,3,?,?,1024,'application/pdf','report.pdf',NULL,NULL,?)",
            ("b" * 32 + ".bin", "0" * 64, now + 900),
        )
        conn.execute(
            "INSERT INTO message_media_jobs(account_id,dialog_id,message_id,state,attempt_generation,"
            "source_generation,media_object_kind,media_object_id,remaining,setup_remaining) "
            "VALUES(42,55,10,'running',2,3,'document',502,10,5)"
        )
        record_message_deletions(conn, 55, [10])
        assert conn.execute("SELECT COUNT(*) FROM message_media_artifacts").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM message_media_jobs").fetchone() == (0,)
        # Non-channel deletion purge.
        doc2 = replace(
            extract_message_row(66, _doc_message(12, 601)),
            observation_order=allocate_observation_order(conn),
        )
        insert_messages_with_fts(conn, [doc2])
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,66,12,'document',601,5,?,?,1024,'application/pdf','report.pdf',NULL,NULL,?)",
            ("c" * 32 + ".bin", "0" * 64, now + 900),
        )
        record_nonchannel_deletions(conn, [12], now)
        assert conn.execute("SELECT COUNT(*) FROM message_media_artifacts").fetchone() == (0,)


def test_streaming_partial_append_truncate_hash_and_finalize(tmp_path: Path) -> None:
    media_dir = tmp_path / "message-media"
    partial_name = generate_partial_filename()
    first = b"hello-"
    second = b"world!"
    append_partial_chunk(media_dir, 42, partial_name, PartialChunk(0, first), max_bytes=1024)
    # Simulate uncommitted tail written before crash (fsync before SQLite commit).
    append_partial_chunk(media_dir, 42, partial_name, PartialChunk(len(first), b"GARBAGE-TAIL"), max_bytes=1024)
    result = hash_partial_prefix(media_dir, 42, partial_name, len(first))
    assert result is not None
    assert result[0] == len(first) + len(b"GARBAGE-TAIL")
    assert result[1] == hashlib.sha256(first).hexdigest()
    truncate_partial(media_dir, 42, partial_name, len(first))
    append_partial_chunk(media_dir, 42, partial_name, PartialChunk(len(first), second), max_bytes=1024)
    stored = finalize_partial(media_dir, 42, partial_name, len(first) + len(second), max_bytes=1024)
    assert stored.filename.endswith(".bin")
    assert stored.sha256 == hashlib.sha256(first + second).hexdigest()
    assert (media_dir / "42" / stored.filename).read_bytes() == first + second
    assert not (media_dir / "42" / partial_name).exists()


@pytest.mark.asyncio
async def test_reconcile_files_preserves_active_partial_reclaims_orphan_bin_and_legacy_dir(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    media_dir = tmp_path / "message-media"
    acct_dir = media_dir / "42"
    acct_dir.mkdir(parents=True)
    legacy_acct_dir = tmp_path / "message-images" / "42"
    legacy_acct_dir.mkdir(parents=True)

    names = {
        "live": "a" * 32 + ".bin",
        "orphan": "b" * 32 + ".bin",
        "expired": "c" * 32 + ".bin",
        "active_partial": "d" * 32 + ".partial",
        "orphan_partial": "e" * 32 + ".partial",
    }
    for name in names.values():
        (acct_dir / name).write_bytes(b"data")
    (legacy_acct_dir / ("f" * 32 + ".jpg")).write_bytes(b"data")

    now = int(time.time())
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,55,1,'photo',1,1,?,?,4,'image/jpeg',NULL,10,10,?)",
            (names["live"], "0" * 64, now + 900),
        )
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,55,2,'photo',2,1,?,?,4,'image/jpeg',NULL,10,10,?)",
            (names["expired"], "0" * 64, now - 10),
        )
        conn.execute(
            "INSERT INTO message_media_jobs(account_id,dialog_id,message_id,state,attempt_generation,"
            "source_generation,media_object_kind,media_object_id,remaining,setup_remaining,partial_filename) "
            "VALUES(42,55,3,'running',1,1,'document',3,10,5,?)",
            (names["active_partial"],),
        )
    writer = await SQLiteWriter.open(db_path)
    cell, sources = ScopeCell(), ActiveSources()
    assert cell.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    await writer.run(sources.bind)
    worker = MessageImageWorker(conn, writer, media_dir, ImageScope(cell.capture, cell.claim, sources), cast_gateway())
    try:
        await worker.reconcile_files()
        assert (acct_dir / names["live"]).exists()
        assert (acct_dir / names["active_partial"]).exists()
        assert not (acct_dir / names["orphan"]).exists()
        assert not (acct_dir / names["expired"]).exists()
        assert not (acct_dir / names["orphan_partial"]).exists()
        assert not (tmp_path / "message-images").exists()
        assert conn.execute("SELECT filename FROM message_media_artifacts").fetchall() == [(names["live"],)]
    finally:
        await worker.close()
        await writer.run(sources.unbind)
        await writer.aclose()
        conn.close()


def cast_gateway() -> TelegramImageGateway:
    return cast(TelegramImageGateway, MagicMock())


def test_cleanup_unpublished_preserves_referenced_partials(tmp_path: Path) -> None:
    media_dir = tmp_path / "message-media"
    acct_dir = media_dir / "42"
    acct_dir.mkdir(parents=True)
    keep_partial = acct_dir / ("1" * 32 + ".partial")
    drop_partial = acct_dir / ("2" * 32 + ".partial")
    keep_partial.write_bytes(b"keep")
    drop_partial.write_bytes(b"drop")
    cleanup_unpublished(media_dir, 42, frozenset(), referenced_partials=frozenset({keep_partial.name}))
    assert keep_partial.exists()
    assert not drop_partial.exists()
