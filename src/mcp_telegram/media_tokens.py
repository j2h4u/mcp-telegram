"""Stateless HMAC-SHA256 media capability tokens, key management, and HTTP header sanitization."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote

MEDIA_HMAC_KEY_FILENAME = "media-hmac.key"
MEDIA_HMAC_ENV = "MCP_TELEGRAM_MEDIA_HMAC_SECRET"
MEDIA_HMAC_PREVIOUS_ENV = "MCP_TELEGRAM_MEDIA_HMAC_SECRET_PREVIOUS"
MIN_HMAC_KEY_BYTES = 32
_SHA256_DIGEST_BYTES = 32
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,512}\.[A-Za-z0-9_-]{43}$")
ARTIFACT_NAME_RE = re.compile(r"^[0-9a-f]{32}\.bin$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ASCII_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_CLAIM_KEYS = frozenset({"a", "d", "e", "h", "m"})
_MAX_ASCII_FILENAME = 120
_MAX_UTF8_FILENAME = 255
_BYTE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

ALLOWED_MEDIA_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "application/pdf",
        "video/mp4",
        "video/webm",
        "audio/mpeg",
        "audio/ogg",
        "audio/mp4",
        "audio/flac",
        "audio/wav",
        "text/plain",
        "application/zip",
        "application/gzip",
    }
)


@dataclass(frozen=True, slots=True)
class MediaTokenClaims:
    """Validated claims carried by a temporary media download capability token."""

    account_id: int
    dialog_id: int
    message_id: int
    expires_at: int
    sha256: str


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes | None:
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(encoded + padding)
    except binascii.Error, ValueError:
        return None
    return decoded if _b64url_encode(decoded) == encoded else None


def _decode_env_secret(raw: str | None) -> bytes | None:
    if not raw:
        return None
    value = raw.strip()
    decoded = _b64url_decode(value)
    if decoded is not None and len(decoded) >= MIN_HMAC_KEY_BYTES:
        return decoded
    encoded = value.encode("utf-8")
    return encoded if len(encoded) >= MIN_HMAC_KEY_BYTES else None


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_key_file(state_dir: Path) -> bytes | None:
    try:
        dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fd = os.open(MEDIA_HMAC_KEY_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size < MIN_HMAC_KEY_BYTES:
            return None
        data = os.read(fd, 4096).strip()
        decoded = _b64url_decode(data.decode("ascii")) if data else None
        if decoded is not None and len(decoded) >= MIN_HMAC_KEY_BYTES:
            return decoded
        return data if len(data) >= MIN_HMAC_KEY_BYTES else None
    except OSError, UnicodeDecodeError:
        return None
    finally:
        os.close(fd)


def _write_new_key_file(state_dir: Path, secret: bytes) -> bytes:
    encoded = (_b64url_encode(secret) + "\n").encode("ascii")
    tmp_name = f".{MEDIA_HMAC_KEY_FILENAME}.{secrets.token_hex(8)}.tmp"
    dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp_name, MEDIA_HMAC_KEY_FILENAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(dir_fd)
    _fsync_dir(state_dir)
    return secret


def ensure_media_hmac_key(state_dir: Path) -> bytes:
    """Return the active signing secret, creating state_dir/media-hmac.key atomically if absent."""
    env_key = _decode_env_secret(os.environ.get(MEDIA_HMAC_ENV))
    if env_key is not None:
        return env_key
    existing = _read_key_file(state_dir)
    if existing is not None:
        return existing
    state_dir.mkdir(parents=True, exist_ok=True)
    return _write_new_key_file(state_dir, secrets.token_bytes(MIN_HMAC_KEY_BYTES))


def load_verification_keys(state_dir: Path) -> tuple[bytes, ...]:
    """Read active and optional previous HMAC keys lazily without creating files."""
    keys: list[bytes] = []
    env_primary = _decode_env_secret(os.environ.get(MEDIA_HMAC_ENV))
    if env_primary is not None:
        keys.append(env_primary)
    env_previous = _decode_env_secret(os.environ.get(MEDIA_HMAC_PREVIOUS_ENV))
    if env_previous is not None and env_previous not in keys:
        keys.append(env_previous)
    file_key = _read_key_file(state_dir)
    if file_key is not None and file_key not in keys:
        keys.append(file_key)
    return tuple(keys)


def _canonical_payload(claims: MediaTokenClaims) -> bytes:
    body = {
        "a": claims.account_id,
        "d": claims.dialog_id,
        "e": claims.expires_at,
        "h": claims.sha256,
        "m": claims.message_id,
    }
    return json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode("ascii")


def mint_media_token(claims: MediaTokenClaims, secret: bytes) -> str:
    """Mint a stateless HMAC-SHA256 media capability token."""
    if len(secret) < MIN_HMAC_KEY_BYTES:
        raise ValueError("media HMAC secret must be at least 32 bytes")
    if not _SHA256_HEX_RE.fullmatch(claims.sha256):
        raise ValueError("media token sha256 must be 64 lowercase hex characters")
    payload_bytes = _canonical_payload(claims)
    sig = hmac.new(secret, payload_bytes, hashlib.sha256).digest()
    return f"{_b64url_encode(payload_bytes)}.{_b64url_encode(sig)}"


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _strict_int(value: object) -> int | None:
    return value if type(value) is int else None


def _claims_from_mapping(data: dict[str, object], *, now: int) -> MediaTokenClaims | None:
    account_id, dialog_id = _strict_int(data["a"]), _strict_int(data["d"])
    message_id, expires_at = _strict_int(data["m"]), _strict_int(data["e"])
    sha256 = data["h"]
    if None in (account_id, dialog_id, message_id, expires_at) or not isinstance(sha256, str):
        return None
    assert account_id is not None and dialog_id is not None and message_id is not None and expires_at is not None
    if min(account_id, message_id) <= 0 or dialog_id == 0 or expires_at <= now:
        return None
    return (
        MediaTokenClaims(account_id, dialog_id, message_id, expires_at, sha256)
        if _SHA256_HEX_RE.fullmatch(sha256)
        else None
    )


def _parse_claims(payload_bytes: bytes, *, now: int) -> MediaTokenClaims | None:
    try:
        raw_obj = cast(object, json.loads(payload_bytes.decode("ascii"), object_pairs_hook=_no_duplicate_keys))
    except UnicodeDecodeError, ValueError:
        return None
    if not isinstance(raw_obj, dict):
        return None
    data = cast(dict[str, object], raw_obj)
    if data.keys() != _CLAIM_KEYS:
        return None
    claims = _claims_from_mapping(data, now=now)
    return claims if claims is not None and _canonical_payload(claims) == payload_bytes else None


def verify_media_token(token: str, secrets_pool: tuple[bytes, ...], *, now: int) -> MediaTokenClaims | None:
    """Strictly verify canonical token encoding, HMAC signature, schema, and expiry."""
    if not secrets_pool or not TOKEN_RE.fullmatch(token):
        return None
    payload_b64, sig_b64 = token.split(".", 1)
    payload_bytes = _b64url_decode(payload_b64)
    sig_bytes = _b64url_decode(sig_b64)
    if payload_bytes is None or sig_bytes is None or len(sig_bytes) != _SHA256_DIGEST_BYTES:
        return None
    if not any(
        hmac.compare_digest(hmac.new(key, payload_bytes, hashlib.sha256).digest(), sig_bytes) for key in secrets_pool
    ):
        return None
    return _parse_claims(payload_bytes, now=now)


def safe_mime_type(raw_mime: str | None) -> str:
    """Return an allowlisted safe MIME type or application/octet-stream."""
    if not raw_mime:
        return "application/octet-stream"
    normalized = raw_mime.split(";", 1)[0].strip().lower()
    return normalized if normalized in ALLOWED_MEDIA_MIME_TYPES else "application/octet-stream"


def _clean_utf8_filename(raw_name: str | None) -> str:
    if not raw_name:
        return ""
    cleaned = "".join(ch if ch >= " " and ch != "\x7f" and ch not in '/\\";' else "_" for ch in raw_name).strip()
    return cleaned[:_MAX_UTF8_FILENAME].lstrip(".")


def sanitize_content_disposition(original_filename: str | None) -> str:
    """Build a safe attachment Content-Disposition header with ASCII fallback and RFC 5987 filename*."""
    utf8_name = _clean_utf8_filename(original_filename)
    if not utf8_name:
        return "attachment"
    ascii_candidate = _ASCII_SAFE_NAME_RE.sub("_", utf8_name).strip(" .")[:_MAX_ASCII_FILENAME]
    fallback = ascii_candidate or "attachment"
    encoded = quote(utf8_name, safe="")
    if fallback == utf8_name:
        return f'attachment; filename="{fallback}"'
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _resolve_range_bounds(start_s: str, end_s: str, total_size: int) -> tuple[int, int] | Literal["invalid"]:
    if not start_s and not end_s:
        return "invalid"
    if not start_s:
        suffix = int(end_s)
        return "invalid" if suffix <= 0 else (max(0, total_size - suffix), total_size - 1)
    start = int(start_s)
    end = total_size - 1 if not end_s else min(int(end_s), total_size - 1)
    return "invalid" if start >= total_size or start > end else (start, end)


def parse_single_byte_range(header: str | None, total_size: int) -> tuple[int, int] | Literal["full", "invalid"]:
    """Parse one RFC 9110 bytes range; multi-range or non-bytes headers return 'full'."""
    if not header:
        return "full"
    value = header.strip()
    if not value.startswith("bytes=") or "," in value:
        return "full"
    match = _BYTE_RANGE_RE.fullmatch(value) if total_size > 0 else None
    if match is None:
        return "invalid"
    return _resolve_range_bounds(match.group(1), match.group(2), total_size)
