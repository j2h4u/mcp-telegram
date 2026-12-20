"""Fixed bounds and runtime limits shared by media acquisition and temporary storage."""

from dataclasses import dataclass

PHOTO_MAX_BYTES = 4 * 1024 * 1024
INLINE_IMAGE_MAX_BYTES = 4 * 1024 * 1024
MEDIA_ABSOLUTE_MAX_BYTES = 50 * 1024 * 1024
PHOTO_CHUNK_BYTES = 512 * 1024
PHOTO_MAX_ATTEMPTS = 32
PHOTO_MAX_SETUP_ATTEMPTS = 16
MEDIA_MAX_SETUP_ATTEMPTS = 100
PHOTO_MAX_SLICE_REQUESTS = 2
PHOTO_MAX_LEASE_CONTROLS = 32
MEDIA_MAX_SLICE_CONTROLS = 16
MEDIA_MAX_JOB_RETRIES = 8
MEDIA_MAX_PREEMPTIONS = 4
MEDIA_DEFAULT_TTL_SECONDS = 900
MEDIA_DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class MediaLimits:
    """Runtime limits injected from operator config into download, worker, and store owners."""

    max_bytes: int = MEDIA_ABSOLUTE_MAX_BYTES
    inline_image_max_bytes: int = INLINE_IMAGE_MAX_BYTES
    chunk_bytes: int = PHOTO_CHUNK_BYTES
    max_setup_attempts: int = MEDIA_MAX_SETUP_ATTEMPTS
    max_slice_controls: int = MEDIA_MAX_SLICE_CONTROLS
    max_job_retries: int = MEDIA_MAX_JOB_RETRIES
    max_preemptions: int = MEDIA_MAX_PREEMPTIONS
    ttl_seconds: int = MEDIA_DEFAULT_TTL_SECONDS
    max_total_bytes: int = MEDIA_DEFAULT_MAX_TOTAL_BYTES
