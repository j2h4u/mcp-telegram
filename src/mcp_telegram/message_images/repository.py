"""Private media job and canonical source metadata in the daemon database."""

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

from ..media_fact import decode_media_fact
from ..observation_order import has_nonchannel_deletion
from .limits import PHOTO_MAX_ATTEMPTS, PHOTO_MAX_SETUP_ATTEMPTS

_DOWNLOADABLE_MEDIA_KINDS = frozenset({"photo", "document", "video", "audio", "voice", "animation", "sticker"})


@dataclass(frozen=True, slots=True)
class ImageSource:
    object_kind: str | None = field(repr=False)
    object_id: int | None = field(repr=False)
    generation: int
    kind: str | None
    supported: bool
    mime_type: str | None = None
    original_filename: str | None = None
    byte_size: int | None = None

    @property
    def photo_id(self) -> int | None:
        return self.object_id if self.object_kind == "photo" else None


@dataclass(frozen=True, slots=True)
class EnqueueOptions:
    force: bool
    revoke: Callable[[], None]
    claim: Callable[[], bool]
    now: int | None = None


def current_source(conn: sqlite3.Connection, dialog_id: int, message_id: int) -> ImageSource | None:
    if has_nonchannel_deletion(conn, dialog_id, message_id):
        return None
    row = cast(
        tuple[str | None, int | None, int, str | None, str | None, int | None, str | None, str | None, int | None]
        | None,
        conn.execute(
            "SELECT s.media_object_kind,s.media_object_id,COALESCE(s.observation_order,0),"
            "m.media_kind,m.media_payload,s.eligible,s.mime_type,s.original_filename,s.byte_size "
            "FROM messages m "
            "LEFT JOIN message_observations o USING(dialog_id,message_id) "
            "LEFT JOIN message_media_sources s USING(dialog_id,message_id) "
            "WHERE m.dialog_id=? AND m.message_id=? AND m.is_deleted=0 AND COALESCE(o.is_deleted,0)=0",
            (dialog_id, message_id),
        ).fetchone(),
    )
    if row is None:
        return None
    object_kind, object_id, generation, kind, payload, eligible, mime_type, filename, byte_size = row
    fact = decode_media_fact(kind, payload)
    supported = bool(
        (eligible is None or eligible != 0)
        and fact is not None
        and (
            (fact.kind == "other" and not fact.payload)
            or (
                fact.kind in _DOWNLOADABLE_MEDIA_KINDS
                and not fact.payload.get("ttl_seconds")
                and not fact.payload.get("live_photo")
            )
        )
    )
    return ImageSource(object_kind, object_id, generation, kind, supported, mime_type, filename, byte_size)


def enqueue(
    conn: sqlite3.Connection,
    account_id: int,
    dialog_id: int,
    message_id: int,
    *,
    options: EnqueueOptions,
) -> bool:
    source = current_source(conn, dialog_id, message_id)
    if source is None or not source.supported:
        return False
    current_time = int(time.time()) if options.now is None else options.now
    existing = cast(
        tuple[str, int, int, str | None, str | None, int | None] | None,
        conn.execute(
            "SELECT state,attempt_generation,source_generation,reason,media_object_kind,media_object_id "
            "FROM message_media_jobs WHERE account_id=? AND dialog_id=? AND message_id=?",
            (account_id, dialog_id, message_id),
        ).fetchone(),
    )
    if _already_pending(existing, source):
        return False
    if not options.force and _has_live_artifact(conn, (account_id, dialog_id, message_id), source, current_time):
        return False
    attempt = int(existing[1]) + 1 if existing is not None else 1
    if not options.claim():
        return False
    options.revoke()
    conn.execute(
        "INSERT INTO message_media_jobs("
        "account_id,dialog_id,message_id,state,attempt_generation,source_generation,"
        "media_object_kind,media_object_id,remaining,setup_remaining,expected_byte_size,updated_at"
        ") VALUES(?,?,?,'queued',?,?,?,?,?,?,?,?) "
        "ON CONFLICT(account_id,dialog_id,message_id) DO UPDATE SET state='queued',"
        "attempt_generation=excluded.attempt_generation,source_generation=excluded.source_generation,"
        "media_object_kind=excluded.media_object_kind,media_object_id=excluded.media_object_id,"
        "remaining=excluded.remaining,setup_remaining=excluded.setup_remaining,"
        "budget_sized=0,partial_resets=0,offset=0,expected_byte_size=excluded.expected_byte_size,"
        "rendition=NULL,partial_filename=NULL,partial_prefix_sha256=NULL,"
        "retry_count=0,preemption_count=0,cooldown_until=NULL,updated_at=excluded.updated_at,"
        "reference_refreshes=0,redirect_dc=NULL,reason=NULL",
        (
            account_id,
            dialog_id,
            message_id,
            attempt,
            source.generation,
            source.object_kind,
            source.object_id,
            PHOTO_MAX_ATTEMPTS,
            PHOTO_MAX_SETUP_ATTEMPTS,
            source.byte_size,
            current_time,
        ),
    )
    return True


def _has_live_artifact(
    conn: sqlite3.Connection,
    key: tuple[int, int, int],
    source: ImageSource,
    now: int,
) -> bool:
    if source.object_kind is None or source.object_id is None:
        return False
    account_id, dialog_id, message_id = key
    return (
        conn.execute(
            "SELECT 1 FROM message_media_artifacts "
            "WHERE account_id=? AND dialog_id=? AND message_id=? "
            "AND media_object_kind=? AND media_object_id=? AND expires_at>?",
            (account_id, dialog_id, message_id, source.object_kind, source.object_id, now),
        ).fetchone()
        is not None
    )


def _already_pending(
    existing: tuple[str, int, int, str | None, str | None, int | None] | None,
    source: ImageSource,
) -> bool:
    if existing is None:
        return False
    same_object = (
        source.object_kind is not None
        and source.object_id is not None
        and existing[4] == source.object_kind
        and existing[5] == source.object_id
    )
    if existing[0] in ("queued", "running", "blocked") and (existing[2] == source.generation or same_object):
        return True
    return existing[3] in ("unsupported_photo", "unsupported_media") and (
        existing[2] == source.generation or same_object
    )
