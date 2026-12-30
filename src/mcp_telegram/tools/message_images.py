"""Unified explicit media retrieval for any supported Telegram attachment up to 50 MiB."""

import base64
import binascii
from typing import cast

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from mcp.types import ImageContent, ToolAnnotations
from pydantic import Field, StrictInt, model_validator

from ..message_images.contracts import sniff_inline_image_mime
from ._base import (
    DaemonNotRunningError,
    ToolArgs,
    ToolResult,
    _check_daemon_response,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    structured_result,
)

MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_ENCODED_BYTES = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
_MAX_MEDIA_BYTES = 50 * 1024 * 1024


class MessageImage(ToolArgs):
    """Select one message by its exact dialog and message identifiers."""

    exact_dialog_id: StrictInt = Field(description="dialog_id from a message result.")
    message_id: int = Field(strict=True, gt=0, description="msg_id from that message result.")

    @model_validator(mode="after")
    def nonzero_dialog(self) -> MessageImage:
        if self.exact_dialog_id == 0:
            raise ValueError("exact_dialog_id must be nonzero")
        return self


class FetchMessageMedia(MessageImage):
    """Fetch any supported Telegram attachment (photo, PDF, document, video, audio, voice,
    sticker) up to the configured limit (max 50 MiB). Pass dialog_id and msg_id from a message
    result as exact_dialog_id and message_id. Waits briefly for active acquisition; when pending,
    retry after retry_after_seconds; acquisition says whether the download is queued, in progress,
    or waiting to retry after a failed attempt. Returns a temporary download_url (and download_expires_at)
    when public downloads are configured; images <= 4 MiB (JPEG/PNG/WebP) are also returned as
    a native ImageContent block."""


FETCH_MEDIA_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "status": {"enum": ["available", "pending", "missing", "unavailable"]},
        "dialog_id": {"type": "integer"},
        "message_id": {"type": "integer", "minimum": 1},
        "mime_type": {"type": "string", "minLength": 1, "maxLength": 128},
        "byte_size": {"type": "integer", "minimum": 1, "maximum": _MAX_MEDIA_BYTES},
        "file_name": {"type": "string", "minLength": 1, "maxLength": 255},
        "width": {"type": "integer", "minimum": 1},
        "height": {"type": "integer", "minimum": 1},
        "download_url": {"type": "string", "format": "uri"},
        "download_expires_at": {"type": "integer"},
        "inline_image": {"type": "boolean"},
        "retry_after_seconds": {"type": "integer", "minimum": 1},
        "acquisition": {"enum": ["queued", "in_progress", "retrying_after_failure"]},
        "reason": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
    },
    "required": ["status", "dialog_id", "message_id"],
    "allOf": [
        {
            "if": {"properties": {"status": {"const": "missing"}}, "required": ["status"]},
            "then": {
                "properties": {"reason": {"enum": ["message_not_retained", "message_deleted"]}},
                "required": ["reason"],
            },
        },
        {
            "if": {"properties": {"status": {"const": "pending"}}, "required": ["status"]},
            "then": {"required": ["retry_after_seconds", "acquisition"]},
        },
        {
            "if": {"properties": {"status": {"const": "unavailable"}}, "required": ["status"]},
            "then": {"required": ["reason"]},
        },
        {
            "if": {"properties": {"status": {"const": "available"}}, "required": ["status"]},
            "then": {"required": ["byte_size", "inline_image"]},
        },
    ],
    "additionalProperties": False,
}

_PUBLIC_FIELDS = (
    "status",
    "dialog_id",
    "message_id",
    "mime_type",
    "byte_size",
    "file_name",
    "width",
    "height",
    "download_url",
    "download_expires_at",
    "inline_image",
    "retry_after_seconds",
    "acquisition",
    "reason",
)


def _decode_canonical_b64(encoded: object) -> bytes:
    if not isinstance(encoded, str) or len(encoded) > MAX_ENCODED_BYTES:
        raise ValueError("invalid image payload")
    try:
        image = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("invalid image payload") from exc
    if not 0 < len(image) <= MAX_IMAGE_BYTES or base64.b64encode(image).decode("ascii") != encoded:
        raise ValueError("invalid image payload")
    return image


def decode_image(
    encoded: object, expected_mime: object = None, *, expected_size: int | None = None
) -> tuple[bytes, str]:
    """Validate an IPC inline image payload (JPEG/PNG/WebP <= 4 MiB) via magic bytes."""
    image = _decode_canonical_b64(encoded)
    mime = sniff_inline_image_mime(image)
    if mime is None or (expected_mime is not None and mime != expected_mime):
        raise ValueError("invalid image payload")
    if expected_size is not None and len(image) != expected_size:
        raise ValueError("invalid image payload")
    return image, mime


def _sanitize_payload(raw: object, args: MessageImage) -> dict[str, object]:
    if (
        not isinstance(raw, dict)
        or raw.get("dialog_id") != args.exact_dialog_id
        or raw.get("message_id") != args.message_id
    ):
        raise ValueError("invalid media status")
    raw_map = cast(dict[str, object], raw)
    payload = {key: raw_map[key] for key in _PUBLIC_FIELDS if key in raw_map and raw_map[key] is not None}
    typed_payload = cast(dict[str, str | int | float | bool | None], payload)
    if not Draft202012Validator(FETCH_MEDIA_OUTPUT_SCHEMA).is_valid(typed_payload):
        raise ValueError("invalid media status")
    return payload


@mcp_tool(
    name="fetch_message_media",
    title="Fetch Message Media",
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
    output_schema=FETCH_MEDIA_OUTPUT_SCHEMA,
)
async def fetch_message_media(args: FetchMessageMedia) -> ToolResult:
    """Explicitly acquire or retrieve any supported Telegram attachment up to 50 MiB."""
    try:
        async with daemon_connection() as conn:
            response = await conn.request(
                {"method": "fetch_message_media", "dialog_id": args.exact_dialog_id, "message_id": args.message_id}
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")
    if err := _check_daemon_response(response):
        return err
    try:
        payload = _sanitize_payload(response.get("data"), args)
        encoded = response.get("image_base64")
        if payload.get("status") == "available" and payload.get("inline_image") is True:
            byte_size = payload.get("byte_size")
            expected_size = byte_size if type(byte_size) is int else None
            _image, mime = decode_image(encoded, response.get("image_mime_type"), expected_size=expected_size)
            projected = structured_result(payload).structured_content
            return ToolResult(
                content=[ImageContent(type="image", data=cast(str, encoded), mime_type=mime)],
                structured_content=projected,
            )
        if encoded is not None:
            raise ValueError("unexpected image payload")
        return structured_result(payload)
    except ValueError:
        return error_result(
            "Invalid media response.\nAction: retry or inspect sync status.", error_code="invalid_media_response"
        )
