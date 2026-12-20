"""Private media job and canonical source metadata in the daemon database."""

import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import cast

from ..media_fact import decode_media_fact
from ..observation_order import has_nonchannel_deletion
from .limits import MediaLimits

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
    limits: MediaLimits = field(default_factory=MediaLimits)


def _payload_size(payload: Mapping[str, object]) -> int | None:
    size = payload.get("size")
    return size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else None


def _is_supported_fact(eligible: int | None, fact: object) -> bool:
    if eligible == 0 or fact is None:
        return False
    kind = getattr(fact, "kind", None)
    payload = cast(dict[str, object], getattr(fact, "payload", {}))
    if kind == "other" and not payload:
        return True
    return kind in _DOWNLOADABLE_MEDIA_KINDS and not payload.get("ttl_seconds") and not payload.get("live_photo")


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
    supported = _is_supported_fact(eligible, fact)
    resolved_size = byte_size if byte_size is not None else (_payload_size(fact.payload) if fact is not None else None)
    return ImageSource(object_kind, object_id, generation, kind, supported, mime_type, filename, resolved_size)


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
        tuple[str, int, int, str | None, str | None, int | None, int | None] | None,
        conn.execute(
            "SELECT state,attempt_generation,source_generation,reason,"
            "media_object_kind,media_object_id,cooldown_until "
            "FROM message_media_jobs WHERE account_id=? AND dialog_id=? AND message_id=?",
            (account_id, dialog_id, message_id),
        ).fetchone(),
    )
    if _already_pending(existing, source, current_time):
        return False
    if not options.force and _has_live_artifact(conn, (account_id, dialog_id, message_id), source, current_time):
        return False
    attempt = int(existing[1]) + 1 if existing is not None else 1
    if not options.claim():
        return False
    options.revoke()
    initial_remaining = options.limits.max_setup_attempts + 16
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
            initial_remaining,
            options.limits.max_setup_attempts,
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


def _same_media_object(
    existing: tuple[str, int, int, str | None, str | None, int | None, int | None],
    source: ImageSource,
) -> bool:
    same_object = (
        source.object_kind is not None
        and source.object_id is not None
        and existing[4] == source.object_kind
        and existing[5] == source.object_id
    )
    return existing[2] == source.generation or same_object


def _already_pending(
    existing: tuple[str, int, int, str | None, str | None, int | None, int | None] | None,
    source: ImageSource,
    now: int,
) -> bool:
    if existing is None or not _same_media_object(existing, source):
        return False
    state, reason, cooldown_until = existing[0], existing[3], existing[6]
    if state in ("queued", "running", "blocked"):
        return True
    if state != "failed":
        return False
    if reason in ("unsupported_photo", "unsupported_media", "unsupported_cdn_redirect"):
        return True
    return (
        reason in ("acquisition_failed", "integrity_mismatch") and cooldown_until is not None and now < cooldown_until
    )


@dataclass(frozen=True, slots=True)
class ArtifactLeaseKey:
    """Identifies one live account-scoped media artifact lease."""

    account_id: int
    dialog_id: int
    message_id: int


def extend_artifact_lease(
    conn: sqlite3.Connection,
    key: ArtifactLeaseKey,
    *,
    ttl_seconds: int,
    now: int,
) -> int | None:
    """Atomically extend a live artifact lease in the caller's write tx and return expires_at."""
    target_expiry = now + ttl_seconds
    row = cast(
        tuple[int] | None,
        conn.execute(
            "UPDATE message_media_artifacts SET expires_at=MAX(expires_at, ?) "
            "WHERE account_id=? AND dialog_id=? AND message_id=? AND expires_at>? "
            "RETURNING expires_at",
            (target_expiry, key.account_id, key.dialog_id, key.message_id, now),
        ).fetchone(),
    )
    return None if row is None else row[0]
