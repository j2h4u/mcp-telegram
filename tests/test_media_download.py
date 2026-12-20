"""Unit and HTTP integration tests for HMAC media capability tokens and /media/download/{token}."""

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from mcp_telegram.media_download import MediaDbBusyError, MediaDownloadHandler, create_media_download_handler
from mcp_telegram.media_tokens import (
    MEDIA_HMAC_ENV,
    MEDIA_HMAC_KEY_FILENAME,
    MEDIA_HMAC_PREVIOUS_ENV,
    MediaTokenClaims,
    ensure_media_hmac_key,
    load_verification_keys,
    mint_media_token,
    parse_single_byte_range,
    safe_mime_type,
    sanitize_content_disposition,
    verify_media_token,
)
from mcp_telegram.message_images.repository import ArtifactLeaseKey, extend_artifact_lease
from mcp_telegram.message_images.store import publish_image
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction


@dataclass(frozen=True)
class _SeedOptions:
    object_kind: str = "document"
    object_id: int = 55
    mime_type: str = "application/pdf"
    original_filename: str | None = "отчёт report.pdf"
    expires_at: int = 2000
    observation_order: int = 10


def _seed_media(
    state_dir: Path,
    payload: bytes,
    options: _SeedOptions = _SeedOptions(),
) -> tuple[Path, str, str]:
    db_path = state_dir / "sync.db"
    ensure_sync_schema(db_path)
    stored = publish_image(state_dir / "message-media", 42, payload, max_bytes=len(payload) + 16)
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES(7,8,1,?,'{}')",
            (options.object_kind,),
        )
        conn.execute(
            "INSERT INTO message_observations(dialog_id,message_id,observation_order) VALUES(7,8,?)",
            (options.observation_order,),
        )
        conn.execute(
            "INSERT INTO message_media_sources("
            "dialog_id,message_id,media_object_kind,media_object_id,mime_type,original_filename,"
            "byte_size,observation_order,eligible"
            ") VALUES(7,8,?,?,?,?,?,?,1)",
            (
                options.object_kind,
                options.object_id,
                options.mime_type,
                options.original_filename,
                stored.byte_size,
                options.observation_order,
            ),
        )
        conn.execute(
            "INSERT INTO message_media_artifacts VALUES(42,7,8,?,?,?,?,?,?,?,?,NULL,NULL,?)",
            (
                options.object_kind,
                options.object_id,
                options.observation_order,
                stored.filename,
                stored.sha256,
                stored.byte_size,
                options.mime_type,
                options.original_filename,
                options.expires_at,
            ),
        )
    conn.close()
    return db_path, stored.filename, stored.sha256


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign(payload: bytes, secret: bytes) -> str:
    return f"{_b64(payload)}.{_b64(hmac.new(secret, payload, hashlib.sha256).digest())}"


def test_hmac_key_creation_mode_and_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MEDIA_HMAC_ENV, raising=False)
    monkeypatch.delenv(MEDIA_HMAC_PREVIOUS_ENV, raising=False)
    assert load_verification_keys(tmp_path) == ()
    assert not (tmp_path / MEDIA_HMAC_KEY_FILENAME).exists()

    secret = ensure_media_hmac_key(tmp_path)
    key_path = tmp_path / MEDIA_HMAC_KEY_FILENAME
    assert len(secret) >= 32
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert ensure_media_hmac_key(tmp_path) == secret

    new_secret = os.urandom(32)
    monkeypatch.setenv(MEDIA_HMAC_ENV, _b64(new_secret))
    monkeypatch.setenv(MEDIA_HMAC_PREVIOUS_ENV, _b64(secret))
    keys = load_verification_keys(tmp_path)
    assert new_secret in keys and secret in keys
    claims = MediaTokenClaims(42, 7, 8, 2000, "a" * 64)
    old_token = mint_media_token(claims, secret)
    assert verify_media_token(old_token, keys, now=1000) == claims


def test_token_verification_rejects_noncanonical_and_malformed() -> None:
    secret = os.urandom(32)
    claims = MediaTokenClaims(42, -100123, 9, 2000, "0123abcd" * 8)
    valid = mint_media_token(claims, secret)
    assert verify_media_token(valid, (secret,), now=1000) == claims
    assert verify_media_token(valid, (secret,), now=2000) is None
    assert verify_media_token(valid + "x", (secret,), now=1000) is None

    bad_payloads = [
        b'{"a":42,"d":7,"e":2000,"h":"' + b"a" * 64 + b'","m":true}',
        b'{"a":42,"d":7,"e":2000,"h":"' + b"a" * 64 + b'","m":9,"x":1}',
        b'{"a":42,"a":42,"d":7,"e":2000,"h":"' + b"a" * 64 + b'","m":9}',
        json.dumps({"m": 9, "a": 42, "d": 7, "e": 2000, "h": "a" * 64}).encode("ascii"),
    ]
    for raw in bad_payloads:
        assert verify_media_token(_sign(raw, secret), (secret,), now=1000) is None


def test_header_sanitization_and_byte_range_parsing() -> None:
    assert safe_mime_type("application/pdf; charset=binary") == "application/pdf"
    assert safe_mime_type("text/html") == "application/octet-stream"
    assert safe_mime_type("image/svg+xml") == "application/octet-stream"

    hostile = sanitize_content_disposition('../../etc/passwd\r\nX-Evil: 1";test')
    assert "\r" not in hostile and "\n" not in hostile and "/" not in hostile
    assert hostile.startswith('attachment; filename="')
    assert "filename*=UTF-8''" in hostile
    assert sanitize_content_disposition("...") == "attachment"
    assert sanitize_content_disposition("report.pdf") == 'attachment; filename="report.pdf"'

    assert parse_single_byte_range(None, 10) == "full"
    assert parse_single_byte_range("bytes=0-1, 4-5", 10) == "full"
    assert parse_single_byte_range("bytes=0-3", 10) == (0, 3)
    assert parse_single_byte_range("bytes=6-", 10) == (6, 9)
    assert parse_single_byte_range("bytes=-4", 10) == (6, 9)
    assert parse_single_byte_range("bytes=10-12", 10) == "invalid"
    assert parse_single_byte_range("bytes=5-2", 10) == "invalid"
    assert parse_single_byte_range("bytes=-0", 10) == "invalid"


def _build_client(state_dir: Path, *, now: int = 1000) -> tuple[TestClient, MediaDownloadHandler]:
    handler = create_media_download_handler(state_dir, clock=lambda: now)
    app = Starlette(routes=[Route("/media/download/{token}", endpoint=handler.handle, methods=["GET", "HEAD"])])
    return TestClient(app), handler


def _assert_revocation_and_deletion(client: TestClient, db_path: Path, token: str) -> None:
    conn = sqlite3.connect(db_path)
    with write_transaction(conn):
        conn.execute("UPDATE message_media_sources SET observation_order=99 WHERE dialog_id=7 AND message_id=8")
        assert extend_artifact_lease(conn, ArtifactLeaseKey(42, 7, 8), ttl_seconds=1500, now=1000) == 2500
    assert client.get(f"/media/download/{token}").status_code == 200
    with write_transaction(conn):
        conn.execute("UPDATE message_media_sources SET media_object_id=999 WHERE dialog_id=7 AND message_id=8")
    assert client.get(f"/media/download/{token}").status_code == 404
    with write_transaction(conn):
        conn.execute("UPDATE message_media_sources SET media_object_id=55 WHERE dialog_id=7 AND message_id=8")
        conn.execute("INSERT INTO nonchannel_message_deletions(message_id,deleted_at) VALUES(8,1000)")
    assert client.get(f"/media/download/{token}").status_code == 404
    conn.close()


def test_http_download_identity_range_head_and_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MEDIA_HMAC_ENV, raising=False)
    monkeypatch.delenv(MEDIA_HMAC_PREVIOUS_ENV, raising=False)
    payload = b"0123456789ABCDEF"
    db_path, filename, digest = _seed_media(tmp_path, payload, _SeedOptions(expires_at=2000, observation_order=10))
    secret = ensure_media_hmac_key(tmp_path)
    token = mint_media_token(MediaTokenClaims(42, 7, 8, 2000, digest), secret)
    client, handler = _build_client(tmp_path, now=1000)
    try:
        resp = client.get(f"/media/download/{token}")
        assert resp.status_code == 200 and resp.content == payload
        assert resp.headers["accept-ranges"] == "bytes"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["content-type"] == "application/pdf"
        assert "filename*=UTF-8''" in resp.headers["content-disposition"]

        head = client.head(f"/media/download/{token}")
        assert head.status_code == 200 and head.headers["content-length"] == str(len(payload)) and not head.content

        partial = client.get(f"/media/download/{token}", headers={"Range": "bytes=4-7"})
        assert partial.status_code == 206 and partial.content == b"4567"
        assert partial.headers["content-range"] == "bytes 4-7/16"

        unsat = client.get(f"/media/download/{token}", headers={"Range": "bytes=99-100"})
        assert unsat.status_code == 416 and unsat.headers["content-range"] == "bytes */16"

        multi = client.get(f"/media/download/{token}", headers={"Range": "bytes=0-1, 4-5"})
        assert multi.status_code == 200 and multi.content == payload

        _assert_revocation_and_deletion(client, db_path, token)
        assert client.get("/media/download/..%2F..%2Fetc%2Fpasswd").status_code == 404
        assert (tmp_path / "message-media" / "42" / filename).is_file()
    finally:
        handler.close()


def test_http_download_maps_busy_db_to_503_and_rejects_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"PDFDATA"
    _, filename, digest = _seed_media(tmp_path, payload, _SeedOptions(mime_type="text/html", expires_at=2000))
    secret = ensure_media_hmac_key(tmp_path)
    token = mint_media_token(MediaTokenClaims(42, 7, 8, 2000, digest), secret)
    client, handler = _build_client(tmp_path, now=1000)
    try:
        # Unsafe MIME downgraded to octet-stream
        resp = client.get(f"/media/download/{token}")
        assert resp.status_code == 200 and resp.headers["content-type"] == "application/octet-stream"

        # Symlink artifact rejected with 404
        artifact_path = tmp_path / "message-media" / "42" / filename
        outside = tmp_path / "outside.bin"
        outside.write_bytes(payload)
        artifact_path.unlink()
        artifact_path.symlink_to(outside)
        assert client.get(f"/media/download/{token}").status_code == 404

        # Busy DB returns 503 with Retry-After: 1
        def _busy(*_args: object, **_kwargs: object) -> None:
            raise MediaDbBusyError("locked")

        import mcp_telegram.media_download as md

        monkeypatch.setattr(md, "resolve_media_file", _busy)
        busy_resp = client.get(f"/media/download/{token}")
        assert busy_resp.status_code == 503 and busy_resp.headers["retry-after"] == "1"
    finally:
        handler.close()
