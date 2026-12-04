"""Low-level filesystem durability operations."""

import os
from pathlib import Path


def sync_directory(path: Path) -> None:
    """Persist directory entry changes before reporting publication complete."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
