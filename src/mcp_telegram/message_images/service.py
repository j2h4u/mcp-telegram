"""Explicit bounded-wait media acquisition and local, account-fenced media delivery."""

import asyncio
import hashlib
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import cast

from ..entity_profile.repository import bound_profile_account
from ..image_authorization import ScopeToken
from ..media_tokens import ARTIFACT_NAME_RE, MediaTokenClaims, mint_media_token
from ..observation_order import has_nonchannel_deletion
from ..sqlite_writer import SQLiteWriter
from ..sync_transactions import read_snapshot, write_transaction
from .contracts import ImageReadResult, ImageScope, sniff_inline_image_mime
from .limits import INLINE_IMAGE_MAX_BYTES, MediaLimits
from .repository import ArtifactLeaseKey, EnqueueOptions, ImageSource, current_source, enqueue, extend_artifact_lease

_FETCH_POLL_INTERVAL_SECONDS = 0.1
_MAX_FETCH_WAIT_SECONDS = 15.0
# Writes share one paced account queue, typically waiting several seconds each; earlier polls see no progress.
_PENDING_RETRY_SECONDS = 10
_PERMANENT_UNSUPPORTED_REASONS = frozenset(
    {
        "unsupported_photo",
        "unsupported_media",
        "unsupported_cdn_redirect",
        "unsupported_photo_redirect",
        "unsupported_photo_migration",
        "no_supported_photo_rendition",
    }
)


@dataclass(frozen=True, slots=True)
class MediaServiceOptions:
    """Operator-supplied options injected into MessageImageService by the daemon."""

    limits: MediaLimits = field(default_factory=MediaLimits)
    public_base_url: str | None = None
    wait_seconds: float = 8.0
    hmac_secret_loader: Callable[[], bytes | None] | None = None
    gate_recovery_seconds: Callable[[], int | None] | None = None
    clock: Callable[[], int] | None = None


@dataclass(frozen=True, slots=True)
class _DownloadLink:
    url: str
    expires_at: int


@dataclass(frozen=True, slots=True)
class _ArtifactRow:
    filename: str
    sha256: str
    byte_size: int
    mime_type: str | None
    original_filename: str | None
    width: int | None
    height: int | None
    expires_at: int


@dataclass(frozen=True, slots=True)
class _JobRow:
    state: str
    reason: str | None
    source_generation: int
    object_kind: str | None
    object_id: int | None
    cooldown_until: int | None


def _acquisition_phase(job: _JobRow | None, now: int) -> str:
    if job is not None and job.cooldown_until is not None and job.cooldown_until > now:
        return "retrying_after_failure"
    return "in_progress" if job is not None and job.state == "running" else "queued"


class MessageImageService:
    """Owns explicit media acquisition enqueue, bounded wait, lease extension, and fenced reads."""

    def __init__(  # noqa: PLR0913
        self,
        conn: sqlite3.Connection,
        writer: SQLiteWriter,
        directory: Path,
        scope: ImageScope,
        offer: Callable[[], None],
        *,
        options: MediaServiceOptions = MediaServiceOptions(),
    ) -> None:
        self._conn = conn
        self._writer = writer
        self._directory = directory
        self._scope = scope
        self._offer = offer
        self._options = options

    def _now(self) -> int:
        return int(time.time()) if self._options.clock is None else self._options.clock()

    def _account(self, conn: sqlite3.Connection, captured: ScopeToken | None) -> int | None:
        if (
            captured is None
            or bound_profile_account(conn) != captured.scope.account_id
            or not self._scope.is_current(captured)
        ):
            return None
        return captured.scope.account_id

    async def prepare(self, dialog_id: int, message_id: int) -> dict[str, object]:
        captured = self._scope.capture()
        if self._account(self._conn, captured) is None:
            raise RuntimeError("verified account unavailable")
        prior = await self.read(dialog_id, message_id)
        content = prior.status["content"]
        force = isinstance(content, dict) and cast(dict[str, object], content).get("reason") == "missing_or_corrupt"
        await self._enqueue(captured, dialog_id, message_id, force=force)
        return (await self.read(dialog_id, message_id)).status

    async def _enqueue(self, captured: ScopeToken | None, dialog_id: int, message_id: int, *, force: bool) -> bool:
        def queue(conn: sqlite3.Connection) -> bool:
            with write_transaction(conn):
                if captured is None or bound_profile_account(conn) != captured.scope.account_id:
                    return False
                account = captured.scope.account_id
                return enqueue(
                    conn,
                    account,
                    dialog_id,
                    message_id,
                    options=EnqueueOptions(
                        force=force,
                        revoke=lambda: self._scope.sources.revoke(account, dialog_id, message_id),
                        claim=partial(self._scope.is_current, captured),
                        limits=self._options.limits,
                        now=self._now(),
                    ),
                )

        queued = await self._writer.run(queue)
        if queued:
            self._offer()
        return queued

    async def _delete_corrupt_artifact(self, account: int, dialog_id: int, message_id: int, filename: str) -> None:
        def drop(conn: sqlite3.Connection) -> None:
            with write_transaction(conn):
                conn.execute(
                    "DELETE FROM message_media_artifacts "
                    "WHERE account_id=? AND dialog_id=? AND message_id=? AND filename=?",
                    (account, dialog_id, message_id, filename),
                )

        await self._writer.run(drop)

    async def _extend_lease(self, account: int, dialog_id: int, message_id: int, now: int) -> int | None:
        ttl = self._options.limits.ttl_seconds

        def extend(conn: sqlite3.Connection) -> int | None:
            with write_transaction(conn):
                return extend_artifact_lease(
                    conn, ArtifactLeaseKey(account, dialog_id, message_id), ttl_seconds=ttl, now=now
                )

        return await self._writer.run(extend)

    def _retry_after_seconds(self, cooldown_until: int | None, now: int) -> int:
        local_wait = max(0, cooldown_until - now) if cooldown_until is not None else 0
        gate_wait = 0
        if self._options.gate_recovery_seconds is not None:
            observed = self._options.gate_recovery_seconds()
            if observed is not None and observed > 0:
                gate_wait = observed
        return max(1, local_wait, gate_wait)

    def _build_download_url(self, account: int, dialog_id: int, message_id: int, sha256: str, exp: int) -> str | None:
        base_url = self._options.public_base_url
        loader = self._options.hmac_secret_loader
        if not base_url or loader is None:
            return None
        secret = loader()
        if secret is None:
            return None
        token = mint_media_token(MediaTokenClaims(account, dialog_id, message_id, exp, sha256), secret)
        return f"{base_url}/media/download/{token}"

    def _inspect_source_and_job(
        self, captured: ScopeToken | None, dialog_id: int, message_id: int
    ) -> tuple[int, ImageSource | None, _JobRow | None, _ArtifactRow | None]:
        with read_snapshot(self._conn):
            account = self._account(self._conn, captured)
            if account is None:
                raise RuntimeError("verified account unavailable")
            source = current_source(self._conn, dialog_id, message_id)
            if source is None:
                return account, None, None, None
            job = self._load_job(account, dialog_id, message_id, source)
            artifact = self._load_artifact(account, dialog_id, message_id, source)
            return account, source, job, artifact

    async def fetch(self, dialog_id: int, message_id: int, *, wait_seconds: float | None = None) -> ImageReadResult:
        """Fetch any supported attachment with bounded wait; cancellation only cancels the waiter."""
        captured = self._scope.capture()
        if self._account(self._conn, captured) is None:
            raise RuntimeError("verified account unavailable")
        budget = min(
            self._options.wait_seconds if wait_seconds is None else wait_seconds,
            _MAX_FETCH_WAIT_SECONDS,
        )
        deadline = time.monotonic() + max(0.0, budget)
        enqueued_once = False
        while True:
            result, should_enqueue, force = await self._evaluate_fetch(captured, dialog_id, message_id)
            if result is not None:
                return result
            if should_enqueue and not enqueued_once:
                enqueued_once = True
                await self._enqueue(captured, dialog_id, message_id, force=force)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._pending_result(captured, dialog_id, message_id)
            await asyncio.sleep(min(_FETCH_POLL_INTERVAL_SECONDS, remaining))

    async def _evaluate_fetch(
        self, captured: ScopeToken | None, dialog_id: int, message_id: int
    ) -> tuple[ImageReadResult | None, bool, bool]:
        account, source, job, artifact = self._inspect_source_and_job(captured, dialog_id, message_id)
        if source is None:
            with read_snapshot(self._conn):
                reason = _missing_reason(self._conn, dialog_id, message_id)
            return (
                ImageReadResult(
                    {"status": "missing", "dialog_id": dialog_id, "message_id": message_id, "reason": reason}
                ),
                False,
                False,
            )
        terminal = self._unavailable_reason(source, job)
        if terminal is not None:
            return (
                ImageReadResult(
                    {"status": "unavailable", "dialog_id": dialog_id, "message_id": message_id, "reason": terminal}
                ),
                False,
                False,
            )
        if artifact is not None:
            return await self._handle_live_artifact(account, dialog_id, message_id, artifact)
        if job is not None and job.state in ("queued", "running", "blocked"):
            return None, False, False
        return None, True, False

    def _unavailable_reason(self, source: ImageSource, job: _JobRow | None) -> str | None:
        if not source.supported:
            return "unsupported_media"
        if source.byte_size is not None and source.byte_size > self._options.limits.max_bytes:
            return "too_large"
        if job is not None and job.state == "failed" and job.reason in _PERMANENT_UNSUPPORTED_REASONS:
            return job.reason
        return None

    async def _handle_live_artifact(
        self, account: int, dialog_id: int, message_id: int, artifact: _ArtifactRow
    ) -> tuple[ImageReadResult | None, bool, bool]:
        inline_bytes = await asyncio.to_thread(
            self._read_verified_inline, account, artifact.filename, artifact.sha256, artifact.byte_size
        )
        exists = await asyncio.to_thread(
            self._artifact_file_matches_size, account, artifact.filename, artifact.byte_size
        )
        if not exists:
            await self._delete_corrupt_artifact(account, dialog_id, message_id, artifact.filename)
            return None, True, True
        inline_mime = sniff_inline_image_mime(inline_bytes) if inline_bytes is not None else None
        now = self._now()
        exp = await self._extend_lease(account, dialog_id, message_id, now)
        if exp is None:
            return None, True, False
        url = self._build_download_url(account, dialog_id, message_id, artifact.sha256, exp)
        if url is None and inline_mime is None:
            return (
                ImageReadResult(
                    {
                        "status": "unavailable",
                        "dialog_id": dialog_id,
                        "message_id": message_id,
                        "reason": "download_url_unconfigured",
                    }
                ),
                False,
                False,
            )
        download = _DownloadLink(url, exp) if url is not None else None
        payload = _available_fetch_payload((dialog_id, message_id), artifact, inline_mime, download)
        if inline_mime is not None and inline_bytes is not None:
            return ImageReadResult(payload, inline_bytes, inline_mime), False, False
        return ImageReadResult(payload), False, False

    def _pending_result(self, captured: ScopeToken | None, dialog_id: int, message_id: int) -> ImageReadResult:
        _, _, job, _ = self._inspect_source_and_job(captured, dialog_id, message_id)
        now = self._now()
        cooldown_until = job.cooldown_until if job is not None else None
        retry_after = max(_PENDING_RETRY_SECONDS, self._retry_after_seconds(cooldown_until, now))
        return ImageReadResult(
            {
                "status": "pending",
                "dialog_id": dialog_id,
                "message_id": message_id,
                "retry_after_seconds": retry_after,
                "acquisition": _acquisition_phase(job, now),
            }
        )

    async def read(self, dialog_id: int, message_id: int) -> ImageReadResult:
        """Retained local image read API for existing daemon and image-owner tests."""
        captured = self._scope.capture()
        status: dict[str, object] = {
            "dialog_id": dialog_id,
            "message_id": message_id,
            "content": {"state": "missing"},
            "acquisition": {"state": "idle"},
        }
        with read_snapshot(self._conn):
            account = self._account(self._conn, captured)
            if account is None:
                raise RuntimeError("verified account unavailable")
            source = current_source(self._conn, dialog_id, message_id)
            if source is None:
                status["content"] = {"state": "missing", "reason": _missing_reason(self._conn, dialog_id, message_id)}
                if captured is None or not self._scope.is_current(captured):
                    raise RuntimeError("verified account unavailable")
                return ImageReadResult(status)
            if not source.supported:
                status["content"] = {"state": "unavailable", "reason": "unsupported_media"}
                if captured is None or not self._scope.is_current(captured):
                    raise RuntimeError("verified account unavailable")
                return ImageReadResult(status)
            status["acquisition"] = self._acquisition(account, dialog_id, message_id, source)
        assert captured is not None
        if not self._scope.is_current(captured):
            raise RuntimeError("verified account unavailable")
        return await self._read_artifact(dialog_id, message_id, captured, source, status)

    async def _read_artifact(
        self,
        dialog_id: int,
        message_id: int,
        captured: ScopeToken,
        source: ImageSource,
        status: dict[str, object],
    ) -> ImageReadResult:
        account = captured.scope.account_id
        while True:
            artifact = self._load_artifact(account, dialog_id, message_id, source)
            if artifact is None:
                missing = await self._read_missing_artifact(captured, dialog_id, message_id, source, status)
                if missing is None:
                    continue
                return missing
            image = await asyncio.to_thread(
                self._read_verified_inline, account, artifact.filename, artifact.sha256, artifact.byte_size
            )
            valid, current, current_artifact, acquisition = self._read_snapshot(captured, dialog_id, message_id, source)
            if not valid or not self._scope.is_current(captured):
                raise RuntimeError("verified account unavailable")
            if current != source:
                return await self._refresh_read(captured, dialog_id, message_id)
            if current_artifact != artifact:
                continue
            status["acquisition"] = acquisition
            if image is not None:
                mime = sniff_inline_image_mime(image) or "image/jpeg"
                status["content"] = _available_content(artifact.byte_size, artifact.width, artifact.height, mime)
                return ImageReadResult(status, image, mime)
            status["content"] = {"state": "unavailable", "reason": "missing_or_corrupt"}
            return ImageReadResult(status)

    async def _read_missing_artifact(
        self, captured: ScopeToken, dialog_id: int, message_id: int, source: ImageSource, status: dict[str, object]
    ) -> ImageReadResult | None:
        valid, current, current_artifact, acquisition = self._read_snapshot(captured, dialog_id, message_id, source)
        if not valid or not self._scope.is_current(captured):
            raise RuntimeError("verified account unavailable")
        if current != source:
            return await self._refresh_read(captured, dialog_id, message_id)
        if current_artifact is not None:
            return None
        status["acquisition"] = acquisition
        return ImageReadResult(status)

    async def _refresh_read(self, captured: ScopeToken, dialog_id: int, message_id: int) -> ImageReadResult:
        refreshed = await self.read(dialog_id, message_id)
        if self._account(self._conn, captured) != captured.scope.account_id:
            raise RuntimeError("verified account unavailable")
        return refreshed

    def _read_snapshot(
        self, captured: ScopeToken, dialog_id: int, message_id: int, source: ImageSource
    ) -> tuple[bool, ImageSource | None, _ArtifactRow | None, dict[str, object]]:
        with read_snapshot(self._conn):
            account = captured.scope.account_id
            valid = self._account(self._conn, captured) == account
            current = current_source(self._conn, dialog_id, message_id)
            artifact = self._load_artifact(account, dialog_id, message_id, source)
            acquisition = self._acquisition(account, dialog_id, message_id, source)
            return valid, current, artifact, acquisition

    def _load_artifact(self, account: int, dialog_id: int, message_id: int, source: ImageSource) -> _ArtifactRow | None:
        now = self._now()
        if source.object_kind is not None and source.object_id is not None:
            row = cast(
                tuple[str, str, int, str | None, str | None, int | None, int | None, int] | None,
                self._conn.execute(
                    "SELECT filename,sha256,byte_size,mime_type,original_filename,width,height,expires_at "
                    "FROM message_media_artifacts WHERE account_id=? AND dialog_id=? AND message_id=? "
                    "AND media_object_kind=? AND media_object_id=? AND expires_at>?",
                    (account, dialog_id, message_id, source.object_kind, source.object_id, now),
                ).fetchone(),
            )
        else:
            row = cast(
                tuple[str, str, int, str | None, str | None, int | None, int | None, int] | None,
                self._conn.execute(
                    "SELECT filename,sha256,byte_size,mime_type,original_filename,width,height,expires_at "
                    "FROM message_media_artifacts WHERE account_id=? AND dialog_id=? AND message_id=? "
                    "AND media_object_id IS NULL AND source_generation=? AND expires_at>?",
                    (account, dialog_id, message_id, source.generation, now),
                ).fetchone(),
            )
        return None if row is None else _ArtifactRow(*row)

    def _load_job(self, account: int, dialog_id: int, message_id: int, source: ImageSource) -> _JobRow | None:
        row = cast(
            tuple[str, str | None, int, str | None, int | None, int | None] | None,
            self._conn.execute(
                "SELECT state,reason,source_generation,media_object_kind,media_object_id,cooldown_until "
                "FROM message_media_jobs WHERE account_id=? AND dialog_id=? AND message_id=?",
                (account, dialog_id, message_id),
            ).fetchone(),
        )
        if row is None or not _job_matches_source(row, source):
            return None
        return _JobRow(*row)

    def _acquisition(self, account: int, dialog_id: int, message_id: int, source: ImageSource) -> dict[str, object]:
        job = self._load_job(account, dialog_id, message_id, source)
        return _acquisition_status((job.state, job.reason)) if job is not None else {"state": "idle"}

    def _artifact_file_matches_size(self, account: int, filename: str, size: int) -> bool:
        if not ARTIFACT_NAME_RE.fullmatch(filename) or size <= 0:
            return False
        try:
            descriptor = os.open(self._directory / str(account) / filename, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            return os.fstat(descriptor).st_size == size
        finally:
            os.close(descriptor)

    def _read_verified_inline(self, account: int, filename: str, digest: str, size: int) -> bytes | None:
        if not ARTIFACT_NAME_RE.fullmatch(filename) or not 0 < size <= INLINE_IMAGE_MAX_BYTES:
            return None
        try:
            descriptor = os.open(self._directory / str(account) / filename, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as file:
                data = file.read(INLINE_IMAGE_MAX_BYTES + 1)
        except OSError:
            return None
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            return None
        return data if sniff_inline_image_mime(data) is not None else None


def _missing_reason(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> str:
    if has_nonchannel_deletion(conn, dialog_id, message_id):
        return "message_deleted"
    msg = cast(
        tuple[int] | None,
        conn.execute(
            "SELECT is_deleted FROM messages WHERE dialog_id=? AND message_id=?", (dialog_id, message_id)
        ).fetchone(),
    )
    if msg is not None and msg[0]:
        return "message_deleted"
    obs = cast(
        tuple[int] | None,
        conn.execute(
            "SELECT is_deleted FROM message_observations WHERE dialog_id=? AND message_id=?", (dialog_id, message_id)
        ).fetchone(),
    )
    if obs is not None and obs[0]:
        return "message_deleted"
    return "message_not_retained"


def _acquisition_status(job: tuple[str, str | None]) -> dict[str, object]:
    status: dict[str, object] = {"state": job[0]}
    if job[1] is not None:
        status["reason"] = job[1]
    return status


def _job_matches_source(
    job: tuple[str, str | None, int, str | None, int | None, int | None], source: ImageSource
) -> bool:
    return job[2] == source.generation or (
        source.object_kind is not None
        and source.object_id is not None
        and job[3] == source.object_kind
        and job[4] == source.object_id
    )


def _available_content(size: int, width: int | None, height: int | None, mime_type: str) -> dict[str, object]:
    content: dict[str, object] = {
        "state": "available",
        "mime_type": mime_type,
        "byte_size": size,
        "representation": "telegram_photo",
    }
    if width is not None:
        content["width"] = width
    if height is not None:
        content["height"] = height
    return content


def _available_fetch_payload(
    target: tuple[int, int],
    artifact: _ArtifactRow,
    inline_mime: str | None,
    download: _DownloadLink | None,
) -> dict[str, object]:
    dialog_id, message_id = target
    payload: dict[str, object] = {
        "status": "available",
        "dialog_id": dialog_id,
        "message_id": message_id,
        "byte_size": artifact.byte_size,
        "inline_image": inline_mime is not None,
    }
    mime = inline_mime or artifact.mime_type
    if mime:
        payload["mime_type"] = mime
    if artifact.original_filename:
        payload["file_name"] = artifact.original_filename[:255]
    if artifact.width is not None:
        payload["width"] = artifact.width
    if artifact.height is not None:
        payload["height"] = artifact.height
    if download is not None:
        payload["download_url"] = download.url
        payload["download_expires_at"] = download.expires_at
    return payload
