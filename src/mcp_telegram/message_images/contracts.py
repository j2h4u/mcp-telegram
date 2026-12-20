"""Local media delivery contracts; acquisition credentials remain private."""

from collections.abc import Callable
from dataclasses import dataclass

from ..image_authorization import ActiveSources, ScopeToken

INLINE_IMAGE_MIME_TYPES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_WEBP_MIN_BYTES = 12


def sniff_inline_image_mime(data: bytes) -> str | None:
    """Return the verified inline image MIME type from magic bytes, or None."""
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data.startswith(_PNG_HEADER):
        return "image/png"
    if len(data) >= _WEBP_MIN_BYTES and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True, slots=True)
class ImageScope:
    """Capture on the event loop and compare through a thread-safe live guard."""

    capture: Callable[[], ScopeToken | None]
    is_current: Callable[[ScopeToken], bool]
    sources: ActiveSources


@dataclass(frozen=True, slots=True)
class ImageReadResult:
    """Status and optional validated native image bytes for one local read."""

    status: dict[str, object]
    image_bytes: bytes | None = None
    mime_type: str | None = None
