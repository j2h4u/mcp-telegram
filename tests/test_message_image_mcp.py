"""Unified fetch_message_media MCP tool, IPC inline images (JPEG/PNG/WebP), and service tests."""

import asyncio
import base64
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from jsonschema import validate
from mcp.types import ImageContent, TextContent

from mcp_telegram import server
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.daemon_api import DaemonAPIServer
from mcp_telegram.daemon_client import DaemonConnection
from mcp_telegram.daemon_ipc import REQUEST_LIMIT, write_response
from mcp_telegram.image_authorization import ActiveSources, ScopeCell
from mcp_telegram.message_images.contracts import ImageReadResult, ImageScope
from mcp_telegram.message_images.limits import MediaLimits
from mcp_telegram.message_images.service import MediaServiceOptions, MessageImageService
from mcp_telegram.message_images.store import publish_image
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.tools import ToolResult, message_images

_PNG_SAMPLE = b"\x89PNG\r\n\x1a\n" + b"png-data"
_WEBP_SAMPLE = b"RIFF\x10\x00\x00\x00WEBPvp8 "


class _FakeMediaService:
    def __init__(self, image: bytes, mime_type: str = "image/jpeg") -> None:
        self.image = image
        self.mime_type = mime_type

    async def fetch(self, dialog_id: int, message_id: int) -> ImageReadResult:
        return ImageReadResult(
            {
                "status": "available",
                "dialog_id": dialog_id,
                "message_id": message_id,
                "mime_type": self.mime_type,
                "byte_size": len(self.image),
                "download_url": "https://mcp.example.com/media/download/" + "a" * 40 + "." + "b" * 43,
                "download_expires_at": 1700000900,
                "inline_image": True,
                "path": "private",
            },
            self.image,
            self.mime_type,
        )


@pytest.mark.asyncio
async def test_fetch_message_media_real_framed_ipc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = b"\xff\xd8\xff" + b"x" * (4 * 1024 * 1024 - 5) + b"\xff\xd9"
    api = DaemonAPIServer.__new__(DaemonAPIServer)
    api.bind_message_image_service(_FakeMediaService(image))
    socket = tmp_path / "daemon.sock"

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = cast(dict[str, object], json.loads(await reader.readline()))
        await write_response(writer, await api._dispatch(request))
        writer.close()
        await writer.wait_closed()

    listener = await asyncio.start_unix_server(handle, path=socket, limit=REQUEST_LIMIT)

    @asynccontextmanager
    async def connection():
        reader, writer = await asyncio.open_unix_connection(socket, limit=REQUEST_LIMIT)
        try:
            yield DaemonConnection(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr(message_images, "daemon_connection", connection)
    try:
        result = await server.call_tool("fetch_message_media", {"exact_dialog_id": -123, "message_id": 7})
        assert not result.is_error
        assert len(result.content) == 1 and isinstance(result.content[0], ImageContent)
        assert result.content[0].mime_type == "image/jpeg"
        assert base64.b64decode(result.content[0].data) == image
        metadata = cast(dict[str, object], result.structured_content)
        assert metadata["status"] == "available"
        assert "private" not in str(metadata)
        assert isinstance(metadata["download_expires_at"], str)
        assert metadata["download_expires_at"].startswith("2023-11-14T")
        tool = next(item for item in await server.list_tools() if item.name == "fetch_message_media")
        assert tool.output_schema is not None
        validate(instance=metadata, schema=tool.output_schema)
    finally:
        listener.close()
        await listener.wait_closed()


@pytest.mark.parametrize(
    ("raw", "expected_mime"),
    [
        (b"\xff\xd8\xffjpeg\xff\xd9", "image/jpeg"),
        (_PNG_SAMPLE, "image/png"),
        (_WEBP_SAMPLE, "image/webp"),
    ],
)
def test_decode_image_accepts_jpeg_png_webp(raw: bytes, expected_mime: str) -> None:
    encoded = base64.b64encode(raw).decode("ascii")
    assert message_images.decode_image(encoded, expected_mime, expected_size=len(raw)) == (raw, expected_mime)


@pytest.mark.parametrize(
    "encoded", ["!!!", base64.b64encode(b"not image").decode(), "A" * (message_images.MAX_ENCODED_BYTES + 4)]
)
def test_invalid_private_image_payload_rejected(encoded: str) -> None:
    with pytest.raises(ValueError):
        message_images.decode_image(encoded, "image/jpeg", expected_size=8)


def test_server_rejects_forged_native_content() -> None:
    status: dict[str, object] = {
        "status": "available",
        "dialog_id": -123,
        "message_id": 7,
        "byte_size": 5,
        "inline_image": True,
    }
    invalid = [
        [TextContent(type="text", text="not an image")],
        [ImageContent(data="!!!", mime_type="image/jpeg")],
        [ImageContent(data="/9j//9k=", mime_type="image/png")],
        [ImageContent(data="/9j//9k=", mime_type="image/jpeg")] * 2,
        [],
    ]
    for content in invalid:
        with pytest.raises(ValueError):
            server._project_tool_result(
                "fetch_message_media", ToolResult(content=content, structured_content=status), server._CallTelemetry()
            )
    other = server._project_tool_result(
        "list_messages", ToolResult(content=invalid[0], structured_content={}), server._CallTelemetry()
    )
    assert other.content == []


def _seed_service_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
    return db_path, conn


@dataclass(frozen=True)
class _DocSpec:
    object_id: int
    mime_type: str
    byte_size: int = 0
    obs_order: int = 10
    expires_at: int = 2000


def _insert_doc(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    spec: _DocSpec,
) -> None:
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES(?,?,1,'document','{}')",
            (dialog_id, message_id),
        )
        conn.execute(
            "INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(?,?,?)",
            (dialog_id, message_id, spec.obs_order),
        )
        conn.execute(
            "INSERT INTO message_media_sources("
            "dialog_id,message_id,media_object_kind,media_object_id,mime_type,byte_size,observation_order,eligible"
            ") VALUES(?,?,'document',?,?,?,?,1)",
            (dialog_id, message_id, spec.object_id, spec.mime_type, spec.byte_size, spec.obs_order),
        )


def _insert_artifact(
    conn: sqlite3.Connection,
    media_dir: Path,
    target: tuple[int, int],
    payload: bytes,
    spec: _DocSpec,
) -> str:
    dialog_id, message_id = target
    stored = publish_image(media_dir, 42, payload, max_bytes=len(payload) + 16)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,?,?,'document',?,10,?,?,?,?,'file.bin',NULL,NULL,?)",
            (
                dialog_id,
                message_id,
                spec.object_id,
                stored.filename,
                stored.sha256,
                stored.byte_size,
                spec.mime_type,
                spec.expires_at,
            ),
        )
    return stored.filename


def _seed_fetch_cases(conn: sqlite3.Connection, media_dir: Path) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO nonchannel_message_deletions(message_id,deleted_at) VALUES(50,900)")
        conn.execute(
            "INSERT INTO message_observations(dialog_id,message_id,observation_order,is_deleted) VALUES(7,51,1,1)"
        )
    png_spec = _DocSpec(101, "image/png", byte_size=len(_PNG_SAMPLE), expires_at=1500)
    _insert_doc(conn, 7, 1, png_spec)
    _insert_artifact(conn, media_dir, (7, 1), _PNG_SAMPLE, png_spec)
    # Re-observe same document (bump observation_order) — MUST still reuse artifact!
    with write_transaction(conn):
        conn.execute("UPDATE message_media_sources SET observation_order=99 WHERE dialog_id=7 AND message_id=1")
    pdf_spec = _DocSpec(102, "application/pdf", byte_size=6)
    _insert_doc(conn, 7, 2, pdf_spec)
    _insert_artifact(conn, media_dir, (7, 2), b"%PDF-1", pdf_spec)
    _insert_doc(conn, 7, 3, _DocSpec(103, "application/pdf", byte_size=999999))
    bad_spec = _DocSpec(104, "application/pdf", byte_size=6)
    _insert_doc(conn, 7, 4, bad_spec)
    bad_file = _insert_artifact(conn, media_dir, (7, 4), b"%PDF-4", bad_spec)
    (media_dir / "42" / bad_file).unlink()


@pytest.mark.asyncio
async def test_fetch_service_missing_config_conditional_corrupt_and_pending(tmp_path: Path) -> None:
    db_path, conn = _seed_service_db(tmp_path)
    media_dir = tmp_path / "media"
    _seed_fetch_cases(conn, media_dir)

    writer = await SQLiteWriter.open(db_path)
    cell, sources = ScopeCell(), ActiveSources()
    cell.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, 42, 2, 100))
    await writer.run(sources.bind)
    offered: list[bool] = []
    options = MediaServiceOptions(
        limits=MediaLimits(max_bytes=4096, ttl_seconds=900),
        public_base_url=None,
        wait_seconds=0.0,
        gate_recovery_seconds=lambda: 12,
        clock=lambda: 1000,
    )
    service = MessageImageService(
        conn,
        writer,
        media_dir,
        ImageScope(cell.capture, cell.claim, sources),
        lambda: offered.append(True),
        options=options,
    )
    try:
        # Deleted-before-retention & observation deletion vs never retained
        assert (await service.fetch(7, 50)).status["reason"] == "message_deleted"
        assert (await service.fetch(7, 51)).status["reason"] == "message_deleted"
        assert (await service.fetch(7, 52)).status["reason"] == "message_not_retained"

        # Inline-only available for PNG even with public_base_url=None & bumped observation_order
        png = await service.fetch(7, 1)
        assert png.status["status"] == "available" and png.status["inline_image"] is True
        assert "download_url" not in png.status and png.mime_type == "image/png" and png.image_bytes == _PNG_SAMPLE

        # Non-inline PDF with public_base_url=None -> download_url_unconfigured (no failed job written)
        pdf = await service.fetch(7, 2)
        assert pdf.status == {
            "status": "unavailable",
            "dialog_id": 7,
            "message_id": 2,
            "reason": "download_url_unconfigured",
        }
        assert conn.execute("SELECT COUNT(*) FROM message_media_jobs WHERE message_id=2").fetchone() == (0,)

        # Oversized doc -> too_large (no failed job written)
        big = await service.fetch(7, 3)
        assert big.status == {"status": "unavailable", "dialog_id": 7, "message_id": 3, "reason": "too_large"}
        assert conn.execute("SELECT COUNT(*) FROM message_media_jobs WHERE message_id=3").fetchone() == (0,)

        # Missing file with live artifact row -> delete row, force re-enqueue, return pending with gate recovery
        corrupt = await service.fetch(7, 4)
        assert corrupt.status == {
            "status": "pending",
            "dialog_id": 7,
            "message_id": 4,
            "retry_after_seconds": 12,
            "acquisition": "queued",
        }
        assert conn.execute("SELECT COUNT(*) FROM message_media_artifacts WHERE message_id=4").fetchone() == (0,)
        assert conn.execute("SELECT state FROM message_media_jobs WHERE message_id=4").fetchone() == ("queued",)
        assert len(offered) == 1
    finally:
        await writer.run(sources.unbind)
        await writer.aclose()
        conn.close()
