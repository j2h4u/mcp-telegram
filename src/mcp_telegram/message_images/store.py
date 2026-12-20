"""Private bounded media artifact publication and streaming partial storage."""

import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

from .limits import PHOTO_MAX_BYTES

_ARTIFACT_STEM_LENGTH = 32
_HEX_CHARS = frozenset("0123456789abcdef")
_ARTIFACT_SUFFIX = ".bin"
_PARTIAL_SUFFIX = ".partial"
_LEGACY_IMAGE_DIRNAME = "message-images"
_HASH_CHUNK_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class StoredImage:
    filename: str
    sha256: str
    byte_size: int


def is_valid_stem(stem: str) -> bool:
    return len(stem) == _ARTIFACT_STEM_LENGTH and all(c in _HEX_CHARS for c in stem)


def is_valid_artifact_filename(filename: str) -> bool:
    return (
        filename.isascii() and filename.endswith(_ARTIFACT_SUFFIX) and is_valid_stem(filename[: -len(_ARTIFACT_SUFFIX)])
    )


def is_valid_partial_filename(filename: str) -> bool:
    return (
        filename.isascii() and filename.endswith(_PARTIAL_SUFFIX) and is_valid_stem(filename[: -len(_PARTIAL_SUFFIX)])
    )


def generate_partial_filename() -> str:
    return secrets.token_hex(16) + _PARTIAL_SUFFIX


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_fd(descriptor: int) -> None:
    os.fsync(descriptor)


def _prepare_account_directory(directory: Path, account_id: int) -> Path:
    directory.mkdir(exist_ok=True, mode=0o700)
    if directory.is_symlink():
        raise OSError("invalid media storage directory")
    directory.chmod(0o700)
    _fsync_directory(directory.parent)
    account_dir = directory / str(account_id)
    account_dir.mkdir(exist_ok=True, mode=0o700)
    if account_dir.is_symlink():
        raise OSError("invalid media storage directory")
    account_dir.chmod(0o700)
    _fsync_directory(directory)
    return account_dir


def _open_account_dir_fd(directory: Path, account_id: int) -> int:
    media_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        account_fd = os.open(str(account_id), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=media_fd)
    finally:
        os.close(media_fd)
    return account_fd


def _is_owned_file(path: Path) -> bool:
    return (
        path.suffix in {_ARTIFACT_SUFFIX, _PARTIAL_SUFFIX}
        and is_valid_stem(path.stem)
        and not path.is_symlink()
        and path.is_file()
    )


def _cleanup_legacy_account_dir(entry: Path) -> None:
    if entry.is_symlink() or not entry.is_dir():
        return
    for item in entry.iterdir():
        if item.suffix in {".jpg", _PARTIAL_SUFFIX} and is_valid_stem(item.stem) and not item.is_symlink():
            item.unlink(missing_ok=True)
    if not any(entry.iterdir()):
        entry.rmdir()


def _cleanup_legacy_images(directory: Path) -> None:
    legacy_dir = directory.parent / _LEGACY_IMAGE_DIRNAME
    if legacy_dir == directory or legacy_dir.is_symlink() or not legacy_dir.is_dir():
        return
    for entry in legacy_dir.iterdir():
        _cleanup_legacy_account_dir(entry)
    if not any(legacy_dir.iterdir()):
        legacy_dir.rmdir()


def cleanup_unpublished(
    directory: Path,
    account_id: int,
    referenced: frozenset[str],
    *,
    referenced_partials: frozenset[str] = frozenset(),
) -> None:
    """Remove unreferenced owned artifacts, unreferenced partials, and legacy image files."""
    _cleanup_legacy_images(directory)
    account_dir = directory / str(account_id)
    if directory.is_symlink() or not account_dir.is_dir() or account_dir.is_symlink():
        return
    keep = referenced | referenced_partials
    for path in account_dir.iterdir():
        if _is_owned_file(path) and path.name not in keep:
            path.unlink(missing_ok=True)


def retire_image(directory: Path, account_id: int, filename: str) -> None:
    """Remove one unreferenced owned artifact or partial after DB commit."""
    account_dir = directory / str(account_id)
    if directory.is_symlink() or account_dir.is_symlink() or Path(filename).name != filename:
        return
    if not (is_valid_artifact_filename(filename) or is_valid_partial_filename(filename)):
        return
    path = account_dir / filename
    if not path.is_symlink() and path.is_file():
        path.unlink(missing_ok=True)


def open_partial(directory: Path, account_id: int, partial_filename: str) -> int:
    """Open or create an owned partial file strictly without following symlinks."""
    if not is_valid_partial_filename(partial_filename):
        raise ValueError("invalid partial filename")
    _prepare_account_directory(directory, account_id)
    dir_fd = _open_account_dir_fd(directory, account_id)
    try:
        descriptor = os.open(
            partial_filename,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError("partial path is not a regular file")
    return descriptor


@dataclass(frozen=True, slots=True)
class PartialChunk:
    offset: int
    data: bytes


def append_partial_chunk(
    directory: Path,
    account_id: int,
    partial_filename: str,
    chunk: PartialChunk,
    *,
    max_bytes: int = PHOTO_MAX_BYTES,
) -> None:
    """Write a chunk at offset and fsync before the caller commits offset in SQLite."""
    if chunk.offset < 0 or chunk.offset + len(chunk.data) > max_bytes:
        raise ValueError("partial write exceeds allowed media size")
    descriptor = open_partial(directory, account_id, partial_filename)
    try:
        os.lseek(descriptor, chunk.offset, os.SEEK_SET)
        view = memoryview(chunk.data)
        written = 0
        while written < len(view):
            written += os.write(descriptor, view[written:])
        _fsync_fd(descriptor)
    finally:
        os.close(descriptor)


def truncate_partial(directory: Path, account_id: int, partial_filename: str, offset: int) -> None:
    """Truncate uncommitted tail bytes beyond offset and fsync."""
    if offset < 0:
        raise ValueError("invalid partial offset")
    descriptor = open_partial(directory, account_id, partial_filename)
    try:
        os.ftruncate(descriptor, offset)
        _fsync_fd(descriptor)
    finally:
        os.close(descriptor)


def _open_existing_partial_readonly(directory: Path, account_id: int, partial_filename: str) -> int | None:
    account_dir = directory / str(account_id)
    if directory.is_symlink() or not account_dir.is_dir() or account_dir.is_symlink():
        return None
    try:
        dir_fd = _open_account_dir_fd(directory, account_id)
    except OSError:
        return None
    try:
        return os.open(partial_filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)


def hash_partial_prefix(directory: Path, account_id: int, partial_filename: str, offset: int) -> tuple[int, str] | None:
    """Return (st_size, sha256_hex_of_0_to_offset) for an existing partial, or None."""
    if not is_valid_partial_filename(partial_filename) or offset < 0:
        return None
    descriptor = _open_existing_partial_readonly(directory, account_id, partial_filename)
    if descriptor is None:
        return None
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            return None
        digest = hashlib.sha256()
        remaining = min(offset, file_stat.st_size)
        pos = 0
        while remaining > 0:
            chunk = os.pread(descriptor, min(_HASH_CHUNK_BYTES, remaining), pos)
            if not chunk:
                break
            digest.update(chunk)
            pos += len(chunk)
            remaining -= len(chunk)
        return file_stat.st_size, digest.hexdigest()
    finally:
        os.close(descriptor)


def finalize_partial(
    directory: Path,
    account_id: int,
    partial_filename: str,
    expected_size: int,
    *,
    max_bytes: int = PHOTO_MAX_BYTES,
) -> StoredImage:
    """Verify size, fsync, atomically promote .partial to .bin, and fsync directory."""
    if not is_valid_partial_filename(partial_filename) or not 0 < expected_size <= max_bytes:
        raise ValueError("invalid media partial finalization")
    account_dir = _prepare_account_directory(directory, account_id)
    partial = account_dir / partial_filename
    final_name = partial_filename[: -len(_PARTIAL_SUFFIX)] + _ARTIFACT_SUFFIX
    final = account_dir / final_name
    dir_fd = _open_account_dir_fd(directory, account_id)
    try:
        descriptor = os.open(partial_filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    digest = hashlib.sha256()
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size != expected_size:
            raise ValueError("media partial size mismatch")
        pos = 0
        while pos < expected_size:
            chunk = os.pread(descriptor, min(_HASH_CHUNK_BYTES, expected_size - pos), pos)
            if not chunk:
                raise ValueError("media partial truncated")
            digest.update(chunk)
            pos += len(chunk)
        _fsync_fd(descriptor)
    finally:
        os.close(descriptor)
    partial.replace(final)
    _fsync_directory(account_dir)
    return StoredImage(final.name, digest.hexdigest(), expected_size)


def restore_partial(directory: Path, account_id: int, artifact_filename: str, partial_filename: str) -> None:
    """Move an uncommitted finalized .bin artifact back to its .partial name without following symlinks."""
    if not is_valid_artifact_filename(artifact_filename) or not is_valid_partial_filename(partial_filename):
        raise ValueError("invalid media restore filename")
    account_dir = _prepare_account_directory(directory, account_id)
    dir_fd = _open_account_dir_fd(directory, account_id)
    try:
        os.replace(artifact_filename, partial_filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    _fsync_directory(account_dir)


def publish_image(
    directory: Path,
    account_id: int,
    image: bytes,
    *,
    max_bytes: int = PHOTO_MAX_BYTES,
) -> StoredImage:
    """Durably write one opaque server-named .bin artifact and return private metadata."""
    if not 0 < len(image) <= max_bytes:
        raise ValueError("invalid media artifact size")
    account_dir = _prepare_account_directory(directory, account_id)
    name = secrets.token_hex(16)
    partial = account_dir / (name + _PARTIAL_SUFFIX)
    final = account_dir / (name + _ARTIFACT_SUFFIX)
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(image)
            output.flush()
            os.fsync(output.fileno())
        partial.replace(final)
        _fsync_directory(account_dir)
    except BaseException:
        partial.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
        raise
    return StoredImage(final.name, hashlib.sha256(image).hexdigest(), len(image))
