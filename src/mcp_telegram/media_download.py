"""FD-based read-only HTTP media delivery for temporary HMAC-authorized Telegram attachments.

Trusted-storage assumption: artifact SHA-256 digests are verified at publication time by the
sync daemon; the HTTP endpoint validates token claims, retention, deletion state, attachment
identity, expiry, and regular-file integrity without re-hashing up to 50 MiB on every download.
"""

import asyncio
import os
import sqlite3
import stat
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from .media_tokens import (
    ARTIFACT_NAME_RE,
    MediaTokenClaims,
    load_verification_keys,
    parse_single_byte_range,
    safe_mime_type,
    sanitize_content_disposition,
    verify_media_token,
)
from .own_only_contracts import is_channel_peer_id

_MEDIA_SUBDIR = "message-media"
_READ_CHUNK_BYTES = 256 * 1024
_DB_BUSY_TIMEOUT_MS = 2000
_DB_MAX_WORKERS = 4
_SYNC_DB_FILENAME = "sync.db"


class MediaDbBusyError(Exception):
    """Raised when sync.db cannot be read within the bounded HTTP busy timeout."""


@dataclass(frozen=True, slots=True)
class ResolvedMediaFile:
    """Authorized regular artifact metadata ready for FD-based streaming."""

    account_id: int
    filename: str
    byte_size: int
    mime_type: str
    original_filename: str | None


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=_DB_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute(f"PRAGMA busy_timeout={_DB_BUSY_TIMEOUT_MS}")
    return conn


def _matches_identity(
    artifact: tuple[str | None, int | None, int],
    source: tuple[str | None, int | None, int],
) -> bool:
    if artifact[1] is not None and source[1] is not None:
        return artifact[0] == source[0] and artifact[1] == source[1]
    return artifact == source


def _query_artifact(conn: sqlite3.Connection, claims: MediaTokenClaims, *, now: int) -> ResolvedMediaFile | None:
    account_row = cast(
        tuple[int | None] | None,
        conn.execute("SELECT account_id FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    if account_row is None or account_row[0] != claims.account_id:
        return None
    if not is_channel_peer_id(claims.dialog_id):
        deleted = cast(
            tuple[int] | None,
            conn.execute(
                "SELECT 1 FROM nonchannel_message_deletions WHERE message_id=?",
                (claims.message_id,),
            ).fetchone(),
        )
        if deleted is not None:
            return None
    row = cast(
        tuple[str, str, int, str | None, str | None, str | None, int | None, int, str | None, int | None, int] | None,
        conn.execute(
            "SELECT a.filename,a.sha256,a.byte_size,a.mime_type,a.original_filename,"
            "a.media_object_kind,a.media_object_id,a.source_generation,"
            "s.media_object_kind,s.media_object_id,s.observation_order "
            "FROM message_media_artifacts a "
            "JOIN messages m ON m.dialog_id=a.dialog_id AND m.message_id=a.message_id "
            "LEFT JOIN message_observations o ON o.dialog_id=a.dialog_id AND o.message_id=a.message_id "
            "JOIN message_media_sources s ON s.dialog_id=a.dialog_id AND s.message_id=a.message_id "
            "WHERE a.account_id=? AND a.dialog_id=? AND a.message_id=? "
            "AND a.expires_at>? AND m.is_deleted=0 AND COALESCE(o.is_deleted,0)=0",
            (claims.account_id, claims.dialog_id, claims.message_id, now),
        ).fetchone(),
    )
    if row is None:
        return None
    filename, digest, byte_size, mime_type, original_filename = row[0], row[1], row[2], row[3], row[4]
    if digest != claims.sha256 or byte_size <= 0 or not ARTIFACT_NAME_RE.fullmatch(filename):
        return None
    if not _matches_identity((row[5], row[6], row[7]), (row[8], row[9], row[10])):
        return None
    return ResolvedMediaFile(claims.account_id, filename, byte_size, safe_mime_type(mime_type), original_filename)


def resolve_media_file(db_path: Path, claims: MediaTokenClaims, *, now: int) -> ResolvedMediaFile | None:
    """Validate token claims against read-only sync.db using attachment identity, not generation."""
    if not db_path.is_file():
        return None
    try:
        conn = _open_readonly_db(db_path)
    except sqlite3.OperationalError as exc:
        if _is_busy_error(exc):
            raise MediaDbBusyError("sync.db busy") from exc
        return None
    try:
        return _query_artifact(conn, claims, now=now)
    except sqlite3.OperationalError as exc:
        if _is_busy_error(exc):
            raise MediaDbBusyError("sync.db busy") from exc
        return None
    finally:
        conn.close()


def open_verified_media_fd(media_dir: Path, account_id: int, filename: str) -> tuple[int, int] | None:
    """Open an opaque artifact without following symlinks and verify regular file size."""
    if not ARTIFACT_NAME_RE.fullmatch(filename):
        return None
    try:
        root_fd = os.open(media_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        account_fd = os.open(str(account_id), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    except OSError:
        return None
    finally:
        os.close(root_fd)
    try:
        file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=account_fd)
    except OSError:
        return None
    finally:
        os.close(account_fd)
    info = os.fstat(file_fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        os.close(file_fd)
        return None
    return file_fd, info.st_size


async def _stream_fd_range(file_fd: int, start: int, end: int) -> AsyncIterator[bytes]:
    pos = start
    try:
        while pos <= end:
            count = min(_READ_CHUNK_BYTES, end - pos + 1)
            chunk = await asyncio.to_thread(os.pread, file_fd, count, pos)
            if not chunk:
                break
            pos += len(chunk)
            yield chunk
    finally:
        os.close(file_fd)


def _base_headers(resolved: ResolvedMediaFile) -> dict[str, str]:
    return {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Type": resolved.mime_type,
        "Content-Disposition": sanitize_content_disposition(resolved.original_filename),
    }


def _not_found() -> Response:
    return Response(status_code=404, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _service_unavailable() -> Response:
    return Response(
        status_code=503,
        headers={"Retry-After": "1", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _build_range_response(
    request: Request,
    resolved: ResolvedMediaFile,
    opened: tuple[int, int],
) -> Response:
    file_fd, file_size = opened
    parsed = parse_single_byte_range(request.headers.get("range"), file_size)
    headers = _base_headers(resolved)
    if parsed == "invalid":
        os.close(file_fd)
        headers["Content-Range"] = f"bytes */{file_size}"
        return Response(status_code=416, headers=headers)
    if parsed == "full":
        status_code, start, end = 200, 0, file_size - 1
    else:
        status_code, (start, end) = 206, parsed
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    headers["Content-Length"] = str(end - start + 1)
    if request.method == "HEAD":
        os.close(file_fd)
        return Response(status_code=status_code, headers=headers)
    return StreamingResponse(
        _stream_fd_range(file_fd, start, end),
        status_code=status_code,
        headers=headers,
    )


@dataclass(frozen=True, slots=True)
class MediaDownloadHandler:
    """Bounded thread-pool backed GET/HEAD /media/download/{token} endpoint."""

    state_dir: Path
    executor: ThreadPoolExecutor
    clock: Callable[[], int]

    async def handle(self, request: Request) -> Response:
        raw_token = cast(object, request.path_params.get("token", ""))
        token = raw_token if isinstance(raw_token, str) else ""
        now = self.clock()
        loop = asyncio.get_running_loop()
        keys = await loop.run_in_executor(self.executor, load_verification_keys, self.state_dir)
        claims = verify_media_token(token, keys, now=now)
        if claims is None:
            return _not_found()
        db_path = self.state_dir / _SYNC_DB_FILENAME
        try:
            resolved = await loop.run_in_executor(self.executor, lambda: resolve_media_file(db_path, claims, now=now))
        except MediaDbBusyError:
            return _service_unavailable()
        if resolved is None:
            return _not_found()
        media_dir = self.state_dir / _MEDIA_SUBDIR
        opened = await loop.run_in_executor(
            self.executor, open_verified_media_fd, media_dir, resolved.account_id, resolved.filename
        )
        if opened is None or opened[1] != resolved.byte_size:
            if opened is not None:
                os.close(opened[0])
            return _not_found()
        return _build_range_response(request, resolved, opened)

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)


def create_media_download_handler(state_dir: Path, *, clock: Callable[[], int] | None = None) -> MediaDownloadHandler:
    """Create a GET/HEAD media download endpoint with a 4-worker read-only DB/FD pool."""
    executor = ThreadPoolExecutor(max_workers=_DB_MAX_WORKERS, thread_name_prefix="media-dl")
    return MediaDownloadHandler(state_dir, executor, clock or (lambda: int(time.time())))
