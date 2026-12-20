"""Private contracts for explicitly requested, bounded Telegram media acquisition."""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from logging import Logger
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, Protocol, SupportsBytes, cast

from telethon.client.downloads import DownloadMethods  # type: ignore[import-untyped]
from telethon.errors import TimedOutError  # type: ignore[import-untyped]
from telethon.tl import (
    functions,  # type: ignore[import-untyped]
    types,  # type: ignore[import-untyped]
)

from .auth_scope import TelegramAuthScope
from .message_images.limits import (
    MEDIA_ABSOLUTE_MAX_BYTES as MEDIA_ABSOLUTE_MAX_BYTES,
)
from .message_images.limits import (
    MEDIA_MAX_SETUP_ATTEMPTS as MEDIA_MAX_SETUP_ATTEMPTS,
)
from .message_images.limits import (
    MEDIA_MAX_SLICE_CONTROLS as MEDIA_MAX_SLICE_CONTROLS,
)
from .message_images.limits import (
    PHOTO_CHUNK_BYTES as PHOTO_CHUNK_BYTES,
)
from .message_images.limits import (
    PHOTO_MAX_ATTEMPTS as PHOTO_MAX_ATTEMPTS,
)
from .message_images.limits import (
    PHOTO_MAX_BYTES as PHOTO_MAX_BYTES,
)
from .message_images.limits import (
    PHOTO_MAX_LEASE_CONTROLS as PHOTO_MAX_LEASE_CONTROLS,
)
from .message_images.limits import (
    PHOTO_MAX_SETUP_ATTEMPTS as PHOTO_MAX_SETUP_ATTEMPTS,
)
from .message_images.limits import (
    PHOTO_MAX_SLICE_REQUESTS as PHOTO_MAX_SLICE_REQUESTS,
)

if TYPE_CHECKING:
    from telethon.client.telegramclient import TelegramClient

_SUPPORTED_LOCATIONS = (types.InputPhotoFileLocation, types.InputDocumentFileLocation)


@dataclass(frozen=True, slots=True)
class PhotoTarget:
    dialog_id: int
    message_id: int


@dataclass(frozen=True, slots=True, repr=False)
class PhotoLocator:
    photo_id: int
    rendition: str
    dc_id: int
    size: int
    width: int | None
    height: int | None
    location: object = field(repr=False)
    object_kind: Literal["photo", "document"] = "photo"
    mime_type: str | None = None
    original_filename: str | None = None


@dataclass(frozen=True, slots=True)
class PhotoWork:
    key: str
    attempt_generation: str
    source_generation: str


@dataclass(frozen=True, slots=True)
class PhotoObservation:
    message: object = field(repr=False)
    locator: PhotoLocator | None
    unsupported_reason: str | None = None


class PhotoUnsupportedError(ValueError):
    """A message does not expose an eligible bounded native Telegram attachment."""


def _is_ephemeral(message: object, media: object) -> bool:
    return any(
        (
            getattr(media, "ttl_seconds", None) is not None,
            getattr(message, "ttl_period", None) is not None,
            bool(getattr(media, "live_photo", False)),
        )
    )


def _still_size(size: object, max_bytes: int) -> tuple[int, int, int, str] | None:
    if type(size) not in (types.PhotoSize, types.PhotoSizeProgressive):
        return None
    photo_size = cast(types.PhotoSize, size)
    if type(size) is types.PhotoSize:
        length = photo_size.size
    else:
        progressive = cast(types.PhotoSizeProgressive, size)
        if not progressive.sizes:
            return None
        length = max(progressive.sizes)
    if not (0 < length <= max_bytes and photo_size.w > 0 and photo_size.h > 0 and photo_size.type):
        return None
    return photo_size.w, photo_size.h, length, photo_size.type


def _photo_locator(raw_photo: object, *, max_bytes: int) -> PhotoLocator:
    if type(raw_photo) is not types.Photo:
        raise PhotoUnsupportedError("unsupported_photo")
    photo = cast(types.Photo, raw_photo)
    if photo.id == 0 or photo.dc_id <= 0 or not isinstance(photo.file_reference, bytes):
        raise PhotoUnsupportedError("invalid_photo_locator")
    choices = [candidate for item in photo.sizes if (candidate := _still_size(item, max_bytes)) is not None]
    if not choices:
        raise PhotoUnsupportedError("no_supported_photo_rendition")
    width, height, length, rendition = max(choices, key=lambda item: (item[0] * item[1], item[2]))
    location = types.InputPhotoFileLocation(
        id=photo.id, access_hash=photo.access_hash, file_reference=photo.file_reference, thumb_size=rendition
    )
    return PhotoLocator(
        photo.id,
        rendition,
        photo.dc_id,
        length,
        width,
        height,
        location,
        object_kind="photo",
        mime_type="image/jpeg",
    )


def _sanitize_doc_filename(raw_name: object) -> str | None:
    if not isinstance(raw_name, str):
        return None
    cleaned = "".join(
        char if char >= " " and char != "\x7f" and char not in "/\\" else "_" for char in raw_name
    ).strip()
    return cleaned[:255] or None


def _positive_dims(attr: object) -> tuple[int, int] | None:
    w = getattr(attr, "w", None)
    h = getattr(attr, "h", None)
    if isinstance(w, int) and w > 0 and isinstance(h, int) and h > 0:
        return w, h
    return None


def _document_filename_and_dims(attrs: Sequence[object]) -> tuple[str | None, int | None, int | None]:
    filename: str | None = None
    width: int | None = None
    height: int | None = None
    for attr in attrs:
        if isinstance(attr, types.DocumentAttributeFilename):
            filename = _sanitize_doc_filename(attr.file_name)
        elif isinstance(attr, (types.DocumentAttributeImageSize, types.DocumentAttributeVideo)):
            dims = _positive_dims(attr)
            if dims is not None:
                width, height = dims
    return filename, width, height


def _document_mime(document: object) -> str | None:
    raw_mime = getattr(document, "mime_type", None)
    return raw_mime.strip().lower()[:128] if isinstance(raw_mime, str) and raw_mime.strip() else None


def _document_locator(raw_document: object, *, max_bytes: int) -> PhotoLocator:
    if type(raw_document) is not types.Document:
        raise PhotoUnsupportedError("unsupported_media")
    document = cast(types.Document, raw_document)
    if document.id == 0 or document.dc_id <= 0 or not isinstance(document.file_reference, bytes):
        raise PhotoUnsupportedError("invalid_media_locator")
    if not isinstance(document.size, int) or document.size <= 0:
        raise PhotoUnsupportedError("unsupported_media")
    if document.size > max_bytes:
        raise PhotoUnsupportedError("too_large")
    raw_attrs = getattr(document, "attributes", [])
    attrs = list(cast(Sequence[object], raw_attrs)) if isinstance(raw_attrs, Sequence) else []
    filename, width, height = _document_filename_and_dims(attrs)
    location = types.InputDocumentFileLocation(
        id=document.id,
        access_hash=document.access_hash,
        file_reference=document.file_reference,
        thumb_size="",
    )
    return PhotoLocator(
        document.id,
        "",
        document.dc_id,
        document.size,
        width,
        height,
        location,
        object_kind="document",
        mime_type=_document_mime(document),
        original_filename=filename,
    )


def photo_locator_from_message(message: object, *, max_bytes: int = MEDIA_ABSOLUTE_MAX_BYTES) -> PhotoLocator:
    """Select an eligible bounded photo rendition or document locator from a message."""
    media = getattr(message, "media", None)
    if _is_ephemeral(message, media):
        raise PhotoUnsupportedError(
            "unsupported_photo" if type(media) is types.MessageMediaPhoto else "unsupported_media"
        )
    if type(media) is types.MessageMediaPhoto:
        return _photo_locator(cast(types.MessageMediaPhoto, media).photo, max_bytes=max_bytes)
    if type(media) is types.MessageMediaDocument:
        return _document_locator(cast(types.MessageMediaDocument, media).document, max_bytes=max_bytes)
    raise PhotoUnsupportedError("unsupported_photo")


class PhotoBudget(Protocol):
    async def reserve(self, *, setup: bool) -> None:
        """Durably spend one physical-attempt allowance before a claim can occur."""
        ...

    async def reserve_redirect(self, dc_id: int) -> None:
        """Durably bind the one server-directed migration to this attempt."""
        ...

    async def current_redirect(self) -> int | None:
        """Return the server-directed destination already bound to this attempt."""
        ...


class PhotoSourceToken(Protocol):
    def is_current(self) -> bool:
        """Synchronously revalidate the captured source at the physical claim."""
        ...


class PhotoSourceFence(Protocol):
    async def prepare(self) -> PhotoSourceToken:
        """Capture the verified account and current canonical source revision."""
        ...


class PhotoDownloadSession(Protocol):
    def chunks(self, *, offset: int) -> AsyncIterator[bytes]:
        """Read at most two approved chunks from a retained capability."""
        ...

    async def close(self) -> None:
        """Revoke the capability and drain the owned transport."""
        ...


class _PhotoSliceExhaustedError(Exception):
    """The pinned iterator reached this slice's physical dispatch limit."""


class _PhotoFileDispatch(Protocol):
    async def get_file(self, request: functions.upload.GetFileRequest) -> object: ...

    async def migrate(self, dc_id: int) -> None: ...


class _PhotoIteratorFacade(DownloadMethods):
    """Give the pinned iterator only an opaque, location-bound dispatch port."""

    def __init__(self, locator: PhotoLocator, dispatch: _PhotoFileDispatch, log: dict[str, Logger]) -> None:
        self._locator = locator
        self._location_bytes = bytes(cast(SupportsBytes, locator.location))
        self._dispatch = dispatch
        self._log = log
        self.session = SimpleNamespace(dc_id=locator.dc_id)
        self._sender = object()
        self._calls = 0
        self._migrated = False

    async def _call(self, sender: object, request: object, **_kwargs: object) -> object:
        if sender is not self._sender or type(request) is not functions.upload.GetFileRequest:
            raise RuntimeError("unsupported photo iterator request")
        self._validate_request(request)
        if self._calls >= PHOTO_MAX_SLICE_REQUESTS:
            raise _PhotoSliceExhaustedError
        self._calls += 1
        try:
            result = await self._dispatch.get_file(request)
        except TimedOutError as exc:
            raise TimeoutError("photo request timed out") from exc
        if type(result) is types.upload.FileCdnRedirect:
            raise PhotoUnsupportedError("unsupported_cdn_redirect")
        if type(result) is not types.upload.File:
            raise PhotoUnsupportedError("unsupported_photo_redirect")
        return result

    def _validate_request(self, request: functions.upload.GetFileRequest) -> None:
        if type(request.location) not in _SUPPORTED_LOCATIONS or bytes(request.location) != self._location_bytes:
            raise RuntimeError("photo iterator request exceeds its capability")
        if request.cdn_supported or request.precise or request.limit != PHOTO_CHUNK_BYTES:
            raise RuntimeError("photo iterator request exceeds its capability")
        if request.offset < 0 or request.offset % PHOTO_CHUNK_BYTES or request.offset >= self._locator.size:
            raise RuntimeError("photo iterator request exceeds its capability")

    async def _borrow_exported_sender(self, dc_id: int) -> object:
        if self._migrated or type(dc_id) is not int or dc_id <= 0:
            raise PhotoUnsupportedError("unsupported_photo_migration")
        self._migrated = True
        await self._dispatch.migrate(dc_id)
        return self._sender

    async def _return_exported_sender(self, sender: object) -> None:
        if sender is not self._sender:
            raise RuntimeError("unknown photo iterator capability")


def _validate_offset(offset: int, size: int) -> None:
    if type(offset) is not int or offset < 0 or offset % PHOTO_CHUNK_BYTES or offset >= size:
        raise ValueError("invalid photo download offset")


def _validate_locator(locator: PhotoLocator, offset: int, *, max_bytes: int) -> None:
    raw_location = locator.location
    if type(raw_location) not in _SUPPORTED_LOCATIONS:
        raise ValueError("invalid photo locator")
    location = cast(types.InputPhotoFileLocation | types.InputDocumentFileLocation, raw_location)
    if location.id != locator.photo_id or location.thumb_size != locator.rendition:
        raise ValueError("invalid photo locator")
    if type(locator.dc_id) is not int or locator.dc_id <= 0 or type(locator.size) is not int:
        raise ValueError("invalid photo locator")
    if not 0 < locator.size <= max_bytes:
        raise ValueError("invalid photo locator")
    _validate_offset(offset, locator.size)


async def iter_photo_chunks(
    locator: PhotoLocator,
    *,
    offset: int,
    dispatch: _PhotoFileDispatch,
    log: dict[str, Logger],
    max_bytes: int = MEDIA_ABSOLUTE_MAX_BYTES,
) -> AsyncIterator[bytes]:
    """Run one two-request slice using Telethon's pinned iterator."""
    _validate_locator(locator, offset, max_bytes=max_bytes)
    facade = _PhotoIteratorFacade(locator, dispatch, log)
    iterator = cast("TelegramClient", cast(object, facade)).iter_download(
        cast(types.InputPhotoFileLocation | types.InputDocumentFileLocation, locator.location),
        offset=offset,
        limit=min(PHOTO_MAX_SLICE_REQUESTS, (locator.size - offset + PHOTO_CHUNK_BYTES - 1) // PHOTO_CHUNK_BYTES),
        chunk_size=PHOTO_CHUNK_BYTES,
        request_size=PHOTO_CHUNK_BYTES,
        file_size=locator.size,
        dc_id=locator.dc_id,
    )
    total = offset
    try:
        async for raw in iterator:
            chunk = bytes(raw)
            total += len(chunk)
            if total < locator.size and len(chunk) < PHOTO_CHUNK_BYTES:
                raise PhotoUnsupportedError("photo_size_mismatch")
            if total > locator.size or total > max_bytes:
                raise PhotoUnsupportedError("photo_size_exceeded")
            yield chunk
            if facade._calls >= PHOTO_MAX_SLICE_REQUESTS:
                break
    except _PhotoSliceExhaustedError:
        pass
    finally:
        await iterator.close()


class TelegramImageGateway(Protocol):
    async def resolve_photo(
        self,
        target: PhotoTarget,
        *,
        scope: TelegramAuthScope,
        observation_order: int,
        budget: PhotoBudget,
        source_fence: PhotoSourceFence,
    ) -> PhotoObservation:
        """Resolve the exact source message for canonical application."""
        ...

    async def open_photo_download(
        self,
        locator: PhotoLocator,
        *,
        scope: TelegramAuthScope,
        work: PhotoWork,
        budget: PhotoBudget,
        source_fence: PhotoSourceFence,
    ) -> PhotoDownloadSession:
        """Open only the approved rendition through a bounded owned capability."""
        ...
