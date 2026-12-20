"""Explicit image preparation and local, account-fenced image delivery."""

import asyncio
import hashlib
import os
import sqlite3
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import cast

from ..entity_profile.repository import bound_profile_account
from ..image_authorization import ScopeToken
from ..sqlite_writer import SQLiteWriter
from ..sync_transactions import read_snapshot, write_transaction
from .contracts import ImageReadResult, ImageScope
from .limits import PHOTO_MAX_BYTES
from .repository import EnqueueOptions, ImageSource, current_source, enqueue

_ARTIFACT_FILENAME_LENGTH = 36
_HEX_CHARS = frozenset("0123456789abcdef")


class MessageImageService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        writer: SQLiteWriter,
        directory: Path,
        scope: ImageScope,
        offer: Callable[[], None],
    ) -> None:
        self._conn = conn
        self._writer = writer
        self._directory = directory
        self._scope = scope
        self._offer = offer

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
                    ),
                )

        if await self._writer.run(queue):
            self._offer()
        return (await self.read(dialog_id, message_id)).status

    async def read(self, dialog_id: int, message_id: int) -> ImageReadResult:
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
            artifact = self._artifact(account, dialog_id, message_id, source.photo_id)
            if artifact is None:
                missing = await self._read_missing_artifact(captured, dialog_id, message_id, source, status)
                if missing is None:
                    continue
                return missing
            filename, digest, size, width, height = artifact
            image = await asyncio.to_thread(self._read_file, account, filename, digest, size)
            valid, current, current_artifact, acquisition = self._read_snapshot(captured, dialog_id, message_id, source)
            if not valid or not self._scope.is_current(captured):
                raise RuntimeError("verified account unavailable")
            if current != source:
                return await self._refresh_read(captured, dialog_id, message_id)
            if current_artifact != artifact:
                continue
            status["acquisition"] = acquisition
            if image is not None:
                break
            status["content"] = {"state": "unavailable", "reason": "missing_or_corrupt"}
            return ImageReadResult(status)
        status["content"] = _available_content(size, width, height)
        return ImageReadResult(status, image, "image/jpeg")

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
    ) -> tuple[bool, ImageSource | None, tuple[str, str, int, int | None, int | None] | None, dict[str, object]]:
        with read_snapshot(self._conn):
            account = captured.scope.account_id
            valid = self._account(self._conn, captured) == account
            current = current_source(self._conn, dialog_id, message_id)
            artifact = self._artifact(account, dialog_id, message_id, source.photo_id)
            acquisition = self._acquisition(account, dialog_id, message_id, source)
            return valid, current, artifact, acquisition

    def _artifact(
        self, account: int, dialog_id: int, message_id: int, photo_id: int | None
    ) -> tuple[str, str, int, int | None, int | None] | None:
        if photo_id is None:
            return None
        return cast(
            tuple[str, str, int, int | None, int | None] | None,
            self._conn.execute(
                "SELECT filename,sha256,byte_size,width,height FROM message_media_artifacts "
                "WHERE account_id=? AND dialog_id=? AND message_id=? "
                "AND media_object_kind='photo' AND media_object_id=? AND expires_at>?",
                (account, dialog_id, message_id, photo_id, int(time.time())),
            ).fetchone(),
        )

    def _acquisition(self, account: int, dialog_id: int, message_id: int, source: ImageSource) -> dict[str, object]:
        job = cast(
            tuple[str, str | None, int, str | None, int | None] | None,
            self._conn.execute(
                "SELECT state,reason,source_generation,media_object_kind,media_object_id FROM message_media_jobs "
                "WHERE account_id=? AND dialog_id=? AND message_id=?",
                (account, dialog_id, message_id),
            ).fetchone(),
        )
        if job is not None and _job_matches_source(job, source):
            return _acquisition_status((job[0], job[1]))
        return {"state": "idle"}

    def _read_file(self, account: int, filename: str, digest: str, size: int) -> bytes | None:
        if not _valid_artifact_name(filename) or not 0 < size <= PHOTO_MAX_BYTES:
            return None
        try:
            path = self._directory / str(account) / filename
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as file:
                data = file.read(PHOTO_MAX_BYTES + 1)
        except OSError:
            return None
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            return None
        if not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
            return None
        return data


def _valid_artifact_name(filename: str) -> bool:
    return (
        filename.isascii()
        and len(filename) == _ARTIFACT_FILENAME_LENGTH
        and filename.endswith(".bin")
        and all(c in _HEX_CHARS for c in filename[:-4])
    )


def _missing_reason(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> str:
    row = cast(
        tuple[int] | None,
        conn.execute(
            "SELECT is_deleted FROM messages WHERE dialog_id=? AND message_id=?", (dialog_id, message_id)
        ).fetchone(),
    )
    return "message_deleted" if row is not None and row[0] else "message_not_found"


def _acquisition_status(job: tuple[str, str | None]) -> dict[str, object]:
    status: dict[str, object] = {"state": job[0]}
    if job[1] is not None:
        status["reason"] = job[1]
    return status


def _job_matches_source(job: tuple[str, str | None, int, str | None, int | None], source: ImageSource) -> bool:
    return job[2] == source.generation or (
        source.object_kind is not None
        and source.object_id is not None
        and job[3] == source.object_kind
        and job[4] == source.object_id
    )


def _available_content(size: int, width: int | None, height: int | None) -> dict[str, object]:
    content: dict[str, object] = {
        "state": "available",
        "mime_type": "image/jpeg",
        "byte_size": size,
        "representation": "telegram_photo",
    }
    if width is not None:
        content["width"] = width
    if height is not None:
        content["height"] = height
    return content
