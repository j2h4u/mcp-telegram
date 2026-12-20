"""Transport, config, streaming partial resume, quota, and aux-DC recovery tests for TG-424."""

import asyncio
import hashlib
import logging
import sqlite3
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from aiolimiter import AsyncLimiter
from telethon import types

from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.config import ConfigError, MediaConfig, _parse_media
from mcp_telegram.image_authorization import ActiveSources, ScopeCell
from mcp_telegram.message_images.contracts import ImageScope
from mcp_telegram.message_images.limits import (
    MEDIA_ABSOLUTE_MAX_BYTES,
    MEDIA_MAX_SLICE_CONTROLS,
    PHOTO_CHUNK_BYTES,
    MediaLimits,
)
from mcp_telegram.message_images.store import (
    PartialChunk,
    append_partial_chunk,
    generate_partial_filename,
    publish_image,
)
from mcp_telegram.message_images.worker import MessageImageWorker
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import (
    RpcAttemptBudgetExhaustedError,
    RpcReadTimeoutError,
)
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind
from mcp_telegram.telegram_image_download import (
    PhotoBudget,
    PhotoDownloadSession,
    PhotoLocator,
    PhotoObservation,
    PhotoSourceFence,
    PhotoTarget,
    PhotoUnsupportedError,
    PhotoWork,
    TelegramImageGateway,
    iter_photo_chunks,
    photo_locator_from_message,
)
from mcp_telegram.telegram_transport import GuardedConnectionTcpFull
from tests.demand_adapter_helpers import run_ready_slice
from tests.test_message_images_multislice import _answer_plain, _install_aux_socket, _wire_request
from tests.test_telegram_rpc_wire_integration import _WireHarness
from tests.test_telegram_rpc_wire_integration import image_wire as image_wire
from tests.test_telegram_rpc_wire_integration import wire as wire
from tests.test_telegram_transport import _Writer


async def _bind_scope(writer: SQLiteWriter, scope: TelegramAuthScope) -> ImageScope:
    cell = ScopeCell()
    cell.publish(scope)
    sources = ActiveSources()
    await writer.run(sources.bind)
    return ImageScope(cell.capture, cell.claim, sources)


def _setup_db(tmp_path: Path, name: str = "media.db") -> tuple[Path, sqlite3.Connection]:
    db_path = tmp_path / name
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute("INSERT INTO daemon_state(key,value) VALUES('canonical_observation_sequence','10')")
    return db_path, conn


@dataclass(frozen=True)
class _JobSpec:
    object_kind: str = "document"
    object_id: int = 100
    size: int = 1024
    offset: int = 0
    partial_filename: str | None = None
    prefix_sha256: str | None = None
    rendition: str = ""
    state: str = "queued"
    remaining: int = 10
    setup_remaining: int = 5
    budget_sized: int = 1
    retry_count: int = 0
    preemption_count: int = 0
    cooldown_until: int | None = None
    updated_at: int = 100


def _insert_message_and_job(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    spec: _JobSpec = _JobSpec(),
) -> None:
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES(?,?,1,?,'{}')",
            (dialog_id, message_id, spec.object_kind),
        )
        conn.execute(
            "INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(?,?,10)",
            (dialog_id, message_id),
        )
        conn.execute(
            "INSERT INTO message_media_sources("
            "dialog_id,message_id,media_object_kind,media_object_id,mime_type,original_filename,"
            "byte_size,observation_order,eligible"
            ") VALUES(?,?,?,?,'application/pdf','report.pdf',?,10,1)",
            (dialog_id, message_id, spec.object_kind, spec.object_id, spec.size),
        )
        conn.execute(
            "INSERT INTO message_media_jobs("
            "account_id,dialog_id,message_id,state,attempt_generation,source_generation,"
            "media_object_kind,media_object_id,remaining,setup_remaining,offset,budget_sized,"
            "partial_filename,partial_prefix_sha256,expected_byte_size,rendition,"
            "retry_count,preemption_count,cooldown_until,updated_at"
            ") VALUES(42,?,?,?,1,10,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                dialog_id,
                message_id,
                spec.state,
                spec.object_kind,
                spec.object_id,
                spec.remaining,
                spec.setup_remaining,
                spec.offset,
                spec.budget_sized,
                spec.partial_filename,
                spec.prefix_sha256,
                spec.size,
                spec.rendition,
                spec.retry_count,
                spec.preemption_count,
                spec.cooldown_until,
                spec.updated_at,
            ),
        )


@dataclass(frozen=True)
class _DocOptions:
    mime_type: str = "application/pdf"
    filename: str = "bad/name\x00report.pdf"
    width: int | None = None
    height: int | None = None
    ttl_seconds: int | None = None
    ttl_period: int | None = None


def _doc_message(
    doc_id: int,
    size: int,
    options: _DocOptions = _DocOptions(),
) -> types.Message:
    attrs: list[types.TypeDocumentAttribute] = [types.DocumentAttributeFilename(options.filename)]
    if options.width is not None and options.height is not None:
        attrs.append(types.DocumentAttributeVideo(duration=1.0, w=options.width, h=options.height))
    doc = types.Document(
        id=doc_id,
        access_hash=9,
        file_reference=b"ref",
        date=datetime.now(UTC),
        mime_type=options.mime_type,
        size=size,
        dc_id=2,
        attributes=attrs,
    )
    media = types.MessageMediaDocument(document=doc, ttl_seconds=options.ttl_seconds)
    msg = types.Message(id=7, peer_id=types.PeerUser(100), date=datetime.now(UTC), message="", media=media)
    if options.ttl_period is not None:
        msg.ttl_period = options.ttl_period
    return msg


def test_document_locator_and_cdn_redirect_rejection() -> None:
    pdf = _doc_message(55, 2048, _DocOptions(mime_type="application/pdf", filename="a/b\\c\nreport.pdf"))
    locator = photo_locator_from_message(pdf)
    assert locator.object_kind == "document"
    assert locator.photo_id == 55
    assert locator.size == 2048
    assert locator.mime_type == "application/pdf"
    assert locator.original_filename == "a_b_c_report.pdf"
    assert type(locator.location) is types.InputDocumentFileLocation

    video = _doc_message(56, 4096, _DocOptions(mime_type="video/mp4", filename="clip.mp4", width=1280, height=720))
    vloc = photo_locator_from_message(video)
    assert (vloc.width, vloc.height, vloc.mime_type) == (1280, 720, "video/mp4")

    with pytest.raises(PhotoUnsupportedError, match="too_large"):
        photo_locator_from_message(_doc_message(57, MEDIA_ABSOLUTE_MAX_BYTES + 1))
    with pytest.raises(PhotoUnsupportedError, match="unsupported_media"):
        photo_locator_from_message(_doc_message(58, 100, _DocOptions(ttl_seconds=5)))
    with pytest.raises(PhotoUnsupportedError, match="unsupported_media"):
        photo_locator_from_message(_doc_message(59, 100, _DocOptions(ttl_period=30)))


@pytest.mark.asyncio
async def test_iter_photo_chunks_rejects_cdn_redirect() -> None:
    locator = photo_locator_from_message(_doc_message(77, 1024))

    class _RedirectDispatch:
        async def get_file(self, request: object) -> object:
            del request
            return types.upload.FileCdnRedirect(
                dc_id=2, file_token=b"t", encryption_key=b"k" * 32, encryption_iv=b"i" * 16, file_hashes=[]
            )

        async def migrate(self, dc_id: int) -> None:
            del dc_id
            raise AssertionError("unexpected migration")

    with pytest.raises(PhotoUnsupportedError, match="unsupported_cdn_redirect"):
        async for _chunk in iter_photo_chunks(
            locator,
            offset=0,
            dispatch=_RedirectDispatch(),
            log={"telethon.client.downloads": logging.getLogger("telethon.client.downloads")},
        ):
            pass


def test_media_config_validation() -> None:
    cfg = _parse_media(
        {
            "media": {
                "max_bytes": MEDIA_ABSOLUTE_MAX_BYTES,
                "ttl_seconds": 86400,
                "max_total_bytes": MEDIA_ABSOLUTE_MAX_BYTES,
                "wait_seconds": 15.0,
                "public_base_url": "https://mcp.example.com",
            }
        },
        Path("config.toml"),
    )
    assert cfg.max_bytes == MEDIA_ABSOLUTE_MAX_BYTES
    assert cfg.public_base_url == "https://mcp.example.com"

    bad_cases: list[dict[str, object]] = [
        {"max_bytes": MEDIA_ABSOLUTE_MAX_BYTES + 1},
        {"ttl_seconds": 86401},
        {"max_bytes": 1024, "max_total_bytes": 512},
        {"wait_seconds": 15.5},
        {"public_base_url": "http://mcp.example.com"},
        {"public_base_url": "https://mcp.example.com/path"},
        {"public_base_url": "https://mcp.example.com?q=1"},
        {"public_base_url": "https://user:pass@mcp.example.com"},
    ]
    for case in bad_cases:
        with pytest.raises(ConfigError):
            _parse_media({"media": case}, Path("config.toml"))
    with pytest.raises(ValueError, match="max_bytes"):
        MediaConfig(max_bytes=0)


def _make_resume_gateway(payload: bytes, offsets_requested: dict[int, list[int]]) -> TelegramImageGateway:
    class _Gateway:
        async def resolve_photo(
            self,
            target: PhotoTarget,
            *,
            scope: TelegramAuthScope,
            observation_order: int,
            budget: PhotoBudget,
            source_fence: PhotoSourceFence,
        ) -> PhotoObservation:
            assert (await source_fence.prepare()).is_current()
            await budget.reserve(setup=True)
            doc_id = 101 if target.message_id == 1 else 102
            msg = _doc_message(doc_id, len(payload))
            msg.id = target.message_id
            return PhotoObservation(msg, photo_locator_from_message(msg))

        async def open_photo_download(
            self,
            locator: PhotoLocator,
            *,
            scope: TelegramAuthScope,
            work: PhotoWork,
            budget: PhotoBudget,
            source_fence: PhotoSourceFence,
        ) -> PhotoDownloadSession:
            assert (await source_fence.prepare()).is_current()
            await budget.reserve(setup=False)
            msg_id = 1 if locator.photo_id == 101 else 2

            class _Session:
                def chunks(self, *, offset: int) -> AsyncIterator[bytes]:
                    async def _gen() -> AsyncIterator[bytes]:
                        offsets_requested[msg_id].append(offset)
                        yield payload[offset:]

                    return _gen()

                async def close(self) -> None:
                    pass

            return _Session()

    return cast(TelegramImageGateway, _Gateway())


@pytest.mark.asyncio
async def test_partial_resume_truncates_tail_and_resets_once_on_mismatch(tmp_path: Path) -> None:
    db_path, conn = _setup_db(tmp_path)
    media_dir = tmp_path / "message-media"
    payload = b"A" * 1024 + b"B" * 512
    good_partial = generate_partial_filename()
    append_partial_chunk(media_dir, 42, good_partial, PartialChunk(0, payload[:1024] + b"GARBAGE"), max_bytes=4096)
    _insert_message_and_job(
        conn,
        7,
        1,
        _JobSpec(
            object_id=101,
            size=len(payload),
            offset=1024,
            partial_filename=good_partial,
            prefix_sha256=hashlib.sha256(payload[:1024]).hexdigest(),
        ),
    )
    bad_partial = generate_partial_filename()
    append_partial_chunk(media_dir, 42, bad_partial, PartialChunk(0, b"X" * 1024), max_bytes=4096)
    _insert_message_and_job(
        conn,
        7,
        2,
        _JobSpec(
            object_id=102,
            size=len(payload),
            offset=1024,
            partial_filename=bad_partial,
            prefix_sha256="0" * 64,
        ),
    )
    writer = await SQLiteWriter.open(db_path)
    scope = await _bind_scope(writer, TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    offsets_requested: dict[int, list[int]] = {1: [], 2: []}
    limits = MediaLimits(max_bytes=4096, chunk_bytes=512, max_total_bytes=16384)
    worker = MessageImageWorker(
        conn, writer, media_dir, scope, _make_resume_gateway(payload, offsets_requested), limits=limits
    )
    try:
        out1 = await run_ready_slice(worker, limit=4, now=200)
        assert out1 is not None and out1.kind is SliceOutcomeKind.TERMINAL
        assert offsets_requested[1] == [1024]
        assert conn.execute("SELECT remaining FROM message_media_jobs WHERE message_id=1").fetchone() == (8,)

        out2 = await run_ready_slice(worker, limit=4, now=200)
        assert out2 is not None and out2.kind is SliceOutcomeKind.PROGRESSED
        out3 = await run_ready_slice(worker, limit=4, now=200)
        assert out3 is not None and out3.kind is SliceOutcomeKind.TERMINAL
        assert offsets_requested[2] == [0]
        assert conn.execute(
            "SELECT partial_resets,remaining FROM message_media_jobs WHERE message_id=2"
        ).fetchone() == (
            1,
            10,
        )
    finally:
        await worker.close()
        await writer.run(scope.sources.unbind)
        await writer.aclose()
        conn.close()


@pytest.mark.asyncio
async def test_partial_slot_cap_preemption_and_status_filters(tmp_path: Path) -> None:
    db_path, conn = _setup_db(tmp_path)
    media_dir = tmp_path / "message-media"
    p1 = generate_partial_filename()
    p2 = generate_partial_filename()
    append_partial_chunk(media_dir, 42, p1, PartialChunk(0, b"1" * 16), max_bytes=4096)
    append_partial_chunk(media_dir, 42, p2, PartialChunk(0, b"2" * 16), max_bytes=4096)
    _insert_message_and_job(
        conn, 7, 1, _JobSpec(object_id=1, size=5000, offset=16, partial_filename=p1, state="blocked", updated_at=10)
    )
    _insert_message_and_job(
        conn, 7, 2, _JobSpec(object_id=2, size=5000, offset=16, partial_filename=p2, state="queued", updated_at=20)
    )
    _insert_message_and_job(conn, 7, 3, _JobSpec(object_id=3, size=64, updated_at=30))
    _insert_message_and_job(conn, 7, 4, _JobSpec(object_id=4, size=64, cooldown_until=500, updated_at=40))

    writer = await SQLiteWriter.open(db_path)
    scope = await _bind_scope(writer, TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    limits = MediaLimits(inline_image_max_bytes=1024, max_bytes=10000, chunk_bytes=512, max_total_bytes=10000)
    worker = MessageImageWorker(
        conn, writer, media_dir, scope, cast(TelegramImageGateway, SimpleNamespace()), limits=limits
    )
    try:
        # Ready job 3 must release_at == now even though job 4 is on cooldown until 500
        status = worker.status(100.0)
        assert status is not None and status.release_at == 100.0 and status.selected is not None
        assert status.selected.key.target == "7:3"
        # Excluding ready jobs leaves cooldown job 4's release_at
        second = worker.status(100.0, excluded=frozenset({status.selected}))
        assert second is not None and second.selected is not None
        excluded = frozenset({status.selected, second.selected})
        waiting = worker.status(100.0, excluded=excluded)
        assert waiting is not None and waiting.release_at == 500.0 and waiting.selected is None

        # 2-slot cap reclaims oldest partial (job 1, even though state='blocked') before creating job 3's partial
        await worker._reclaim_partial_slot_if_needed(42, PhotoTarget(7, 3), 1)
        row1 = cast(
            tuple[int, str | None] | None,
            conn.execute("SELECT offset,partial_filename FROM message_media_jobs WHERE message_id=1").fetchone(),
        )
        assert row1 == (0, None)
        assert not (media_dir / "42" / p1).exists()
        assert (media_dir / "42" / p2).exists()
    finally:
        await worker.close()
        await writer.run(scope.sources.unbind)
        await writer.aclose()
        conn.close()


@pytest.mark.asyncio
async def test_retryable_budget_exhaustion_and_quota_eviction(tmp_path: Path) -> None:
    db_path, conn = _setup_db(tmp_path)
    media_dir = tmp_path / "message-media"
    old_blob = publish_image(media_dir, 42, b"Z" * 1000, max_bytes=4096)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,7,99,'document',99,1,?,?,?,'application/pdf',NULL,NULL,NULL,?)",
            (old_blob.filename, old_blob.sha256, old_blob.byte_size, int(time.time()) + 100),
        )
    _insert_message_and_job(conn, 7, 1, _JobSpec(object_id=11, size=600))

    writer = await SQLiteWriter.open(db_path)
    scope = await _bind_scope(writer, TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    calls = [0]

    class _FlakyGateway:
        async def resolve_photo(
            self,
            target: PhotoTarget,
            *,
            scope: TelegramAuthScope,
            observation_order: int,
            budget: PhotoBudget,
            source_fence: PhotoSourceFence,
        ) -> PhotoObservation:
            assert (await source_fence.prepare()).is_current()
            await budget.reserve(setup=True)
            msg = _doc_message(11, 600)
            msg.id = target.message_id
            return PhotoObservation(msg, photo_locator_from_message(msg))

        async def open_photo_download(
            self,
            locator: PhotoLocator,
            *,
            scope: TelegramAuthScope,
            work: PhotoWork,
            budget: PhotoBudget,
            source_fence: PhotoSourceFence,
        ) -> PhotoDownloadSession:
            assert (await source_fence.prepare()).is_current()
            await budget.reserve(setup=False)
            calls[0] += 1
            if calls[0] == 1:
                raise RpcAttemptBudgetExhaustedError("slice budget exhausted")

            class _Session:
                def chunks(self, *, offset: int) -> AsyncIterator[bytes]:
                    async def _gen() -> AsyncIterator[bytes]:
                        yield b"P" * (600 - offset)

                    return _gen()

                async def close(self) -> None:
                    pass

            return _Session()

    limits = MediaLimits(max_bytes=4096, chunk_bytes=512, max_total_bytes=1000)
    worker = MessageImageWorker(
        conn, writer, media_dir, scope, cast(TelegramImageGateway, _FlakyGateway()), limits=limits
    )
    try:
        out1 = await run_ready_slice(worker, limit=4, now=100)
        assert out1 is not None and out1.kind is SliceOutcomeKind.PROGRESSED
        retry_row = cast(
            tuple[str, int, int | None] | None,
            conn.execute(
                "SELECT state,retry_count,cooldown_until FROM message_media_jobs WHERE message_id=1"
            ).fetchone(),
        )
        assert retry_row is not None and retry_row[0] == "queued" and retry_row[1] == 1 and retry_row[2] is not None
        out2 = await run_ready_slice(worker, limit=4, now=retry_row[2] + 1)
        assert out2 is not None and out2.kind is SliceOutcomeKind.TERMINAL
        # New 600-byte artifact survived and evicted older 1000-byte artifact to respect max_total_bytes=1000
        assert conn.execute("SELECT message_id FROM message_media_artifacts").fetchall() == [(1,)]
        assert not (media_dir / "42" / old_blob.filename).exists()
    finally:
        await worker.close()
        await writer.run(scope.sources.unbind)
        await writer.aclose()
        conn.close()


async def _authorize_aux_doc(
    image_wire: _WireHarness, aux_sink: _Writer, ready: asyncio.Event, total_size: int
) -> tuple[object, GuardedConnectionTcpFull]:
    gate, main, main_conn, _ = image_wire
    state = await _wire_request(main, main_conn)
    msg = _doc_message(5, total_size)
    assert isinstance(msg.media, types.MessageMediaDocument) and isinstance(msg.media.document, types.Document)
    msg.media.document.dc_id = 3
    state.future.set_result(types.messages.Messages(messages=[msg], chats=[], users=[], topics=[]))
    await asyncio.wait_for(ready.wait(), 5)
    await _answer_plain(gate, aux_sink)
    assert gate._photo_aux_lease is not None and gate._photo_aux_lease.sender is not None
    aux_conn = cast(GuardedConnectionTcpFull, gate._photo_aux_lease.sender._connection)
    assert aux_conn._send_task is not None
    aux_conn._send_task.cancel()
    await asyncio.gather(aux_conn._send_task, return_exceptions=True)
    state = await _wire_request(main, main_conn)
    state.future.set_result(types.auth.ExportedAuthorization(id=12, bytes=b"private"))
    assert gate._photo_aux_lease is not None and gate._photo_aux_lease.sender is not None
    aux = gate._photo_aux_lease.sender
    aux_conn = cast(GuardedConnectionTcpFull, aux._connection)
    state = await _wire_request(aux, aux_conn)
    state.future.set_result(types.auth.Authorization(user=types.User(id=42)))
    return aux, aux_conn


@pytest.mark.asyncio
async def test_aux_dc_get_file_timeout_keeps_account_safety_clean(
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = image_wire[0]
    gate._admission_scheduler._minimum_spacing_seconds = 0.0
    assert gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _id: types.InputPeerUser(100, 9))
    aux_sink, ready = _Writer(), asyncio.Event()
    _install_aux_socket(gate, monkeypatch, aux_sink, ready)
    db_path, conn = _setup_db(tmp_path)
    _insert_message_and_job(
        conn, 100, 7, _JobSpec(object_id=5, size=PHOTO_CHUNK_BYTES, budget_sized=0, remaining=116, setup_remaining=100)
    )
    writer = await SQLiteWriter.open(db_path)
    sources = ActiveSources()
    await writer.run(sources.bind)
    scope = ImageScope(gate.capture_image_scope, gate.claim_image_scope, sources)
    worker = MessageImageWorker(conn, writer, tmp_path / "media", scope, cast(TelegramImageGateway, gate))

    async def _drive() -> None:
        aux, aux_conn = await _authorize_aux_doc(image_wire, aux_sink, ready, PHOTO_CHUNK_BYTES)
        state = await _wire_request(aux, aux_conn)
        state.future.set_exception(RpcReadTimeoutError("aux get_file timed out"))

    task = asyncio.create_task(run_ready_slice(worker, limit=MEDIA_MAX_SLICE_CONTROLS, now=100))
    try:
        await asyncio.wait_for(_drive(), 15)
        outcome = await asyncio.wait_for(task, 15)
        assert outcome is not None and outcome.kind is SliceOutcomeKind.PROGRESSED
        assert gate.account_safety_status() is None
        assert gate._photo_aux_lease is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await worker.close()
        await writer.run(sources.unbind)
        await writer.aclose()
        conn.close()


def test_preemption_cap_limits_large_job_switches() -> None:
    from mcp_telegram.message_images.worker import _QueuedJob, _select_candidate

    limits = MediaLimits(inline_image_max_bytes=1024, max_preemptions=4)
    large_ok = _QueuedJob(7, 1, 1, 1, 512, 5000, "a" * 32 + ".partial", 0, 3, None, 10)
    large_capped = _QueuedJob(7, 1, 1, 1, 512, 5000, "a" * 32 + ".partial", 0, 4, None, 10)
    small = _QueuedJob(7, 2, 1, 1, 0, 100, None, 0, 0, None, 20)

    picked, preempted = _select_candidate([large_ok, small], (7, 1, 1), limits) or (None, False)
    assert picked is small and preempted is True

    picked_capped, preempted_capped = _select_candidate([large_capped, small], (7, 1, 1), limits) or (None, False)
    assert picked_capped is large_capped and preempted_capped is False


async def _cleanup_wire_worker(
    task: asyncio.Task[object],
    worker: MessageImageWorker,
    writer: SQLiteWriter,
    sources: ActiveSources,
    conn: sqlite3.Connection,
) -> None:
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await worker.close()
    await writer.run(sources.unbind)
    await writer.aclose()
    conn.close()


@pytest.mark.asyncio
async def test_hundred_chunk_cross_dc_refreshes_scope_and_control_budget(
    image_wire: _WireHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = image_wire[0]
    gate._admission_scheduler._minimum_spacing_seconds = 0.0
    gate._admission_scheduler._limiter = AsyncLimiter(500, 1.0)
    assert gate.session is not None
    monkeypatch.setattr(gate.session, "get_input_entity", lambda _id: types.InputPeerUser(100, 9))
    aux_sink, ready = _Writer(), asyncio.Event()
    _install_aux_socket(gate, monkeypatch, aux_sink, ready)
    total_size = MEDIA_ABSOLUTE_MAX_BYTES
    db_path, conn = _setup_db(tmp_path)
    _insert_message_and_job(
        conn, 100, 7, _JobSpec(object_id=5, size=total_size, budget_sized=0, remaining=116, setup_remaining=100)
    )
    writer = await SQLiteWriter.open(db_path)
    sources = ActiveSources()
    await writer.run(sources.bind)
    scope = ImageScope(gate.capture_image_scope, gate.claim_image_scope, sources)
    worker = MessageImageWorker(conn, writer, tmp_path / "media", scope, cast(TelegramImageGateway, gate))
    chunk = b"M" * PHOTO_CHUNK_BYTES

    async def _drain() -> None:
        for _ in range(50):
            outcome = await run_ready_slice(worker, limit=32, now=100)
            assert outcome is not None
            if outcome.kind is SliceOutcomeKind.TERMINAL:
                return
        raise AssertionError("100-chunk transfer did not terminate in 50 slices")

    async def _drive() -> None:
        aux, aux_conn = await _authorize_aux_doc(image_wire, aux_sink, ready, total_size)
        seen_scopes: set[int] = set()
        for _ in range(total_size // PHOTO_CHUNK_BYTES):
            lease = gate._photo_aux_lease
            assert lease is not None and lease.control_budget.remaining == MEDIA_MAX_SLICE_CONTROLS
            seen_scopes.add(id(lease.rpc_scope))
            state = await _wire_request(aux, aux_conn)
            state.future.set_result(types.upload.File(type=types.storage.FileUnknown(), mtime=0, bytes=chunk))
        assert len(seen_scopes) >= 2

    task = asyncio.create_task(_drain())
    try:
        await asyncio.wait_for(_drive(), 30)
        await asyncio.wait_for(task, 30)
        assert conn.execute("SELECT state,offset FROM message_media_jobs WHERE message_id=7").fetchone() == (
            "complete",
            total_size,
        )
        assert conn.execute("SELECT byte_size FROM message_media_artifacts WHERE message_id=7").fetchone() == (
            total_size,
        )
        assert gate._photo_aux_lease is None
    finally:
        await _cleanup_wire_worker(task, worker, writer, sources, conn)
