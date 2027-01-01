"""Typed operator configuration loaded from XDG config home."""

from __future__ import annotations

import logging
import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

from xdg_base_dirs import xdg_config_home  # type: ignore[import-error]

from .mention_matcher import MentionProfile, MentionSignal, fold_term
from .telegram_rpc_rate_limit import validate_rpc_rate_limit

_VALID_HTTP_PORTS = range(1, 65_536)
_MAX_FACT_HYDRATION_BATCH_SIZE = 100
_MAX_TELEGRAM_RPC_SCHEDULER_WEIGHT = 100
_MAX_TELEMETRY_WRITER_BUSY_TIMEOUT_MS = 50
ENTITY_PROFILE_DAEMON_TIMEOUT_SECONDS: Final[float] = 30.0
ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS: Final[float] = 20.0
ENTITY_PROFILE_RPC_TIMEOUT_CAP_SECONDS: Final[float] = 8.0
ENTITY_PROFILE_REFRESH_TIMEOUT_CAP_SECONDS: Final[float] = 25.0
logger = logging.getLogger(__name__)


class ConfigError(RuntimeError):
    """Raised when required operator config is missing or invalid."""


_MENTION_PROFILE_ID = re.compile(r"[a-z0-9-]+")


@dataclass(frozen=True, slots=True)
class StateConfig:
    """Persistent local-state location."""

    dir: Path


@dataclass(frozen=True, slots=True)
class ReadReceiptsConfig:
    """Freshness policy for Telegram read-receipt facts."""

    read_at_ttl_seconds: int = 600


@dataclass(frozen=True, slots=True)
class InboxConfig:
    """Visibility policy for noteworthy items in the current inbox."""

    deleted_message_visibility_seconds: int = 86_400


@dataclass(frozen=True, slots=True)
class EntitiesConfig:
    """Freshness policy for cached entity and resolver facts."""

    detail_ttl_seconds: int = 300
    user_directory_ttl_seconds: int = 2_592_000
    group_directory_ttl_seconds: int = 604_800
    resolver_enrichment_ttl_seconds: int = 300


@dataclass(frozen=True, slots=True)
class EntityProfileConfig:
    """Budgets for the progressive entity-profile projection."""

    # Pair the eligible FullUser projections by default. Set false to roll back
    # on a release that understands the additive v62 schema.
    full_user_pair_enabled: bool = True

    foreground_resolve_seconds: float = 3.0
    foreground_refresh_wait_seconds: float = 15.0
    rpc_timeout_seconds: float = 8.0
    # Deprecated compatibility input; it does not limit durable acquisition.
    refresh_timeout_seconds: float = 25.0

    def __post_init__(self) -> None:
        self._validate_durations()
        self._validate_caps()

    def _validate_durations(self) -> None:
        durations = (
            self.foreground_resolve_seconds,
            self.foreground_refresh_wait_seconds,
            self.rpc_timeout_seconds,
            self.refresh_timeout_seconds,
        )
        if any(not math.isfinite(value) or value <= 0 for value in durations):
            raise ValueError("entity profile budgets must be finite and positive")
        if self.foreground_resolve_seconds > self.rpc_timeout_seconds:
            raise ValueError("entity profile foreground budget cannot exceed RPC budget")
        if self.foreground_refresh_wait_seconds > self.refresh_timeout_seconds:
            raise ValueError("entity profile foreground refresh wait cannot exceed refresh budget")
        if self.rpc_timeout_seconds > self.refresh_timeout_seconds:
            raise ValueError("entity profile RPC budget cannot exceed refresh budget")
        if (
            self.foreground_resolve_seconds + self.foreground_refresh_wait_seconds
            > ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS
        ):
            raise ValueError("entity profile foreground budgets cannot exceed endpoint budget")

    def _validate_caps(self) -> None:
        if self.refresh_timeout_seconds >= ENTITY_PROFILE_DAEMON_TIMEOUT_SECONDS:
            raise ValueError("entity profile refresh budget must stay below daemon IPC timeout")
        cap_errors = (
            (self.rpc_timeout_seconds, ENTITY_PROFILE_RPC_TIMEOUT_CAP_SECONDS, "RPC"),
            (self.refresh_timeout_seconds, ENTITY_PROFILE_REFRESH_TIMEOUT_CAP_SECONDS, "refresh"),
        )
        for value, cap, name in cap_errors:
            if value > cap:
                raise ValueError(f"entity profile {name} budget cannot exceed {cap:g} seconds")


@dataclass(frozen=True, slots=True)
class DraftRecoveryConfig:
    """Retry cadence for recovery of the account-wide draft projection."""

    retry_delays_seconds: tuple[int, ...] = (1, 2, 4, 8, 16, 32, 60)

    def __post_init__(self) -> None:
        if not self.retry_delays_seconds or any(
            isinstance(delay, bool) or not isinstance(delay, int) or delay < 1 for delay in self.retry_delays_seconds
        ):
            raise ValueError("draft recovery retry schedule must contain positive integers")


@dataclass(frozen=True, slots=True)
class FolderProjectionConfig:
    """Daemon-owned schedule and health policy for folder projections."""

    refresh_interval_seconds: float = 900.0
    jitter_ratio: float = 0.10
    retry_delays_seconds: tuple[int, ...] = (60, 120, 240, 480)
    retry_cap_seconds: int = 900
    warning_failure_threshold: int = 3
    stale_after_seconds: int | None = None

    @property
    def stale_threshold_seconds(self) -> int:
        """Derive the stale boundary unless the operator configured one."""
        if self.stale_after_seconds is not None:
            return self.stale_after_seconds
        return int(self.refresh_interval_seconds + self.retry_cap_seconds)


@dataclass(frozen=True, slots=True)
class FreshnessConfig:
    """All Telegram-derived fact freshness policies."""

    read_receipts: ReadReceiptsConfig = field(default_factory=ReadReceiptsConfig)
    inbox: InboxConfig = field(default_factory=InboxConfig)
    entities: EntitiesConfig = field(default_factory=EntitiesConfig)


@dataclass(frozen=True, slots=True)
class RuntimeObservationConfig:
    """Bounded asynchronous persistence policy for runtime observations."""

    prune_every_writes: int = 1_000
    writer_busy_timeout_ms: int = 50
    queue_capacity: int = 1_024
    writer_startup_wait_seconds: float = 1.0
    shutdown_drain_grace_seconds: float = 2.0
    row_cap: int = 340_000
    rpc_summary_interval_seconds: float = 300.0

    def __post_init__(self) -> None:
        positive_integers = (
            self.prune_every_writes,
            self.writer_busy_timeout_ms,
            self.queue_capacity,
            self.row_cap,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in positive_integers):
            raise ValueError("runtime observation integer settings must be positive")
        if self.writer_busy_timeout_ms > _MAX_TELEMETRY_WRITER_BUSY_TIMEOUT_MS:
            raise ValueError(
                f"runtime observation writer_busy_timeout_ms must be <= {_MAX_TELEMETRY_WRITER_BUSY_TIMEOUT_MS}"
            )
        durations = (
            self.writer_startup_wait_seconds,
            self.shutdown_drain_grace_seconds,
            self.rpc_summary_interval_seconds,
        )
        if any(not math.isfinite(value) or value <= 0 for value in durations):
            raise ValueError("runtime observation durations must be finite and positive")


@dataclass(frozen=True, slots=True)
class TelemetryConfig:
    """Retention and bounded persistence policy for local telemetry."""

    retention_ttl_seconds: int = 2_592_000
    runtime_observations: RuntimeObservationConfig = field(default_factory=RuntimeObservationConfig)


@dataclass(frozen=True, slots=True)
class FloodWaitConfig:
    """Account-level FloodWait storm kill-switch policy."""

    kill_switch_enabled: bool = True
    kill_switch_window_seconds: int = 600
    kill_switch_max_events: int = 5
    kill_switch_max_wait_seconds: int = 900
    fallback_wait_seconds: int = 60
    cooldown_buffer_seconds: float = 1.0
    auto_resume_enabled: bool = True


def _validate_scheduler_positive_integers(values: tuple[int, ...]) -> None:
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values):
        raise ValueError("Telegram RPC scheduler integer settings must be positive")


def _validate_scheduler_weights(weights: tuple[int, ...]) -> None:
    if any(weight > _MAX_TELEGRAM_RPC_SCHEDULER_WEIGHT for weight in weights):
        raise ValueError(f"Telegram RPC scheduler weights must be <= {_MAX_TELEGRAM_RPC_SCHEDULER_WEIGHT}")


def _validate_scheduler_durations(durations: tuple[float, ...]) -> None:
    if any(not math.isfinite(value) or value <= 0 for value in durations):
        raise ValueError("Telegram RPC scheduler durations must be finite and positive")


@dataclass(frozen=True, slots=True)
class TelegramRpcSchedulerConfig:
    """Bounded weighted-fair admission policy for account RPC attempts."""

    interactive_weight: int = 6
    live_sync_weight: int = 3
    background_weight: int = 1
    interactive_queue_capacity: int = 64
    live_sync_queue_capacity: int = 256
    background_queue_capacity: int = 512
    interactive_deadline_seconds: float = 15.0
    live_sync_deadline_seconds: float = 60.0
    background_deadline_seconds: float = 900.0
    admission_retry_seconds: int = 1
    update_loop_retry_seconds: float = 5.0

    def __post_init__(self) -> None:
        weights = (
            self.interactive_weight,
            self.live_sync_weight,
            self.background_weight,
        )
        capacities = (
            self.interactive_queue_capacity,
            self.live_sync_queue_capacity,
            self.background_queue_capacity,
            self.admission_retry_seconds,
        )
        _validate_scheduler_positive_integers((*weights, *capacities))
        _validate_scheduler_weights(weights)
        durations = (
            self.interactive_deadline_seconds,
            self.live_sync_deadline_seconds,
            self.background_deadline_seconds,
            self.update_loop_retry_seconds,
        )
        _validate_scheduler_durations(durations)


@dataclass(frozen=True, slots=True)
class TelegramRpcConfig:
    """Account-level Telegram RPC budget and retry policy.

    Retry delays are additional application delays. Telethon itself sleeps two
    seconds for each server-transient failure before re-raising when
    ``request_retries=0``.
    """

    max_calls_per_period: int = 30
    period_seconds: float = 60.0
    transient_retry_delays_seconds: tuple[float, ...] = (0.0,)
    scheduler: TelegramRpcSchedulerConfig = field(default_factory=TelegramRpcSchedulerConfig)
    transport_contract_version: int = 1

    def __post_init__(self) -> None:
        if type(self.transport_contract_version) is not int or self.transport_contract_version != 1:
            raise ValueError("transport_contract_version must be integer 1")
        validate_rpc_rate_limit(self.max_calls_per_period, self.period_seconds)


@dataclass(frozen=True, slots=True)
class FactHydrationConfig:
    """Bounded policy for lazy Telegram media-fact hydration."""

    interval_seconds: float = 300.0
    max_requests_per_cycle: int = 4
    max_jobs_per_cycle: int = 300
    batch_size: int = 100
    pause_between_requests_seconds: float = 5.0
    retry_delay_seconds: int = 21_600
    circuit_retry_seconds: int = 1_800
    max_attempts: int = 3
    transcription_recheck_delay_seconds: int = 86_400
    backfill_debt_limit: int = 1

    def __post_init__(self) -> None:
        if any(
            value <= 0
            for value in (
                self.interval_seconds,
                self.max_requests_per_cycle,
                self.max_jobs_per_cycle,
                self.batch_size,
                self.pause_between_requests_seconds,
                self.retry_delay_seconds,
                self.circuit_retry_seconds,
                self.max_attempts,
                self.transcription_recheck_delay_seconds,
                self.backfill_debt_limit,
            )
        ):
            raise ValueError("fact hydration configuration values must be positive")
        if self.batch_size > _MAX_FACT_HYDRATION_BATCH_SIZE:
            raise ValueError("fact hydration batch_size must be <= 100")


@dataclass(frozen=True, slots=True)
class ActivityHotSweepConfig:
    """Adaptive cadence and bounded-pass policy for own-message hot sweeps."""

    loop_interval_seconds: float = 3_600.0
    max_peers_per_pass: int = 16
    base_due_seconds: float = 3_600.0
    max_due_seconds: float = 604_800.0
    jitter_max_seconds: float = 300.0
    initial_spread_seconds: float = 86_400.0

    def __post_init__(self) -> None:
        positive = (
            self.loop_interval_seconds,
            self.base_due_seconds,
            self.max_due_seconds,
            self.initial_spread_seconds,
        )
        if any(not math.isfinite(value) or value <= 0 for value in positive):
            raise ValueError("activity hot sweep durations must be finite and > 0")
        if (
            not isinstance(self.max_peers_per_pass, int)
            or isinstance(self.max_peers_per_pass, bool)
            or self.max_peers_per_pass < 1
        ):
            raise ValueError("activity hot sweep max_peers_per_pass must be an integer > 0")
        if not math.isfinite(self.jitter_max_seconds) or self.jitter_max_seconds < 0:
            raise ValueError("activity hot sweep jitter_max_seconds must be finite and >= 0")
        if self.max_due_seconds < self.base_due_seconds:
            raise ValueError("activity hot sweep max_due_seconds must be >= base_due_seconds")


@dataclass(frozen=True, slots=True)
class AutomaticGroupHistoryConfig:
    """Bounded history policy for automatic full sync of small recent groups."""

    max_members: int = 100
    recent_days: int = 365
    max_messages: int = 5_000
    probe_retry_seconds: int = 60


@dataclass(frozen=True, slots=True)
class RecentHistoryConfig:
    """Bounds for collecting recent message history."""

    min_messages: int = 100
    days: int = 7


@dataclass(frozen=True, slots=True)
class MessageRetentionConfig:
    """Retention periods of the policies and the context kept around protected messages."""

    non_member_days: int = 7
    context_messages: int = 5
    context_inaccessible_retry_days: int = 3


@dataclass(frozen=True, slots=True)
class SchedulingConfig:
    """Intervals for local daemon maintenance loops."""

    self_profile_refresh_seconds: float = 86_400.0
    read_position_reconciliation_seconds: float = 900.0
    read_position_reconciliation_max_dialogs_per_pass: int = 100
    read_position_reconciliation_failure_cooldown_seconds: float = 3_600.0
    read_position_reconciliation_batch_size: int = 15
    read_position_reconciliation_batch_pause_seconds: float = 1.5
    reconciliation_hourly_seconds: float = 3_600.0
    reconnect_catch_up_interval_seconds: float = 5.0
    access_probe_enabled: bool = True
    access_probe_cooldown_seconds: int = 604_800
    message_fact_refresh_reaction_max_messages_per_cycle: int = 5
    reaction_detail_max_pages_per_cycle: int = 5
    reaction_detail_cycle_seconds: int = 600
    reaction_detail_unavailable_retry_seconds: int = 600
    message_fact_refresh_read_at_max_messages_per_cycle: int = 5
    message_fact_refresh_pause_seconds: float = 1.0
    activity_rpc_timeout_seconds: float = 120.0
    activity_cold_backfill_seconds: float = 300.0
    activity_cold_backfill_batch_pause_seconds: float = 5.0
    activity_cold_enroll_seconds: float = 1_800.0
    activity_cold_access_retry_seconds: float = 3_600.0
    fact_hydration: FactHydrationConfig = field(default_factory=FactHydrationConfig)
    draft_recovery: DraftRecoveryConfig = field(default_factory=DraftRecoveryConfig)
    folder_projection: FolderProjectionConfig = field(default_factory=FolderProjectionConfig)
    activity_hot_sweep: ActivityHotSweepConfig = field(default_factory=ActivityHotSweepConfig)
    automatic_group_history: AutomaticGroupHistoryConfig = field(default_factory=AutomaticGroupHistoryConfig)
    recent_history: RecentHistoryConfig = field(default_factory=RecentHistoryConfig)
    message_retention: MessageRetentionConfig = field(default_factory=MessageRetentionConfig)


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Process logging policy."""

    level: str = "INFO"
    daemon_api_slow_request_seconds: float = 1.0


@dataclass(frozen=True, slots=True)
class ResponseConfig:
    """Bounded response policy for locally projected MCP reads."""

    draft_response_budget_bytes: int = 256 * 1024


@dataclass(frozen=True, slots=True)
class HttpServerConfig:
    """HTTP transport settings, including safe local-only defaults."""

    host: str = "127.0.0.1"
    port: int = 3100
    allow_unsafe: bool = False
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()


HTTP_LOOPBACK_ALLOWED_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "::1",
    "[::1]",
    "[::1]:*",
)
HTTP_LOOPBACK_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "https://127.0.0.1",
    "https://127.0.0.1:*",
    "http://localhost",
    "http://localhost:*",
    "https://localhost",
    "https://localhost:*",
    "http://[::1]",
    "http://[::1]:*",
    "https://[::1]",
    "https://[::1]:*",
)


_MAX_MEDIA_BYTES: Final[int] = 50 * 1024 * 1024
_MAX_MEDIA_TTL_SECONDS: Final[int] = 86_400
_MAX_MEDIA_TOTAL_BYTES: Final[int] = 512 * 1024 * 1024
_MAX_MEDIA_WAIT_SECONDS: Final[float] = 15.0


def _validate_media_public_base_url(value: str | None) -> None:
    if value is None:
        return
    parts = urlsplit(value)
    has_extra_parts = bool(parts.path or parts.query or parts.fragment)
    has_credentials = parts.username is not None or parts.password is not None
    if parts.scheme != "https" or not parts.hostname or has_extra_parts or has_credentials:
        raise ValueError("media.public_base_url must be a strict https origin with no path, query, or fragment")


@dataclass(frozen=True, slots=True)
class MediaConfig:
    """Bounds and link settings for temporary Telegram media downloads."""

    max_bytes: int = _MAX_MEDIA_BYTES
    ttl_seconds: int = 900
    max_total_bytes: int = _MAX_MEDIA_TOTAL_BYTES
    wait_seconds: float = 8.0
    public_base_url: str | None = None

    def __post_init__(self) -> None:
        if type(self.max_bytes) is not int or not 0 < self.max_bytes <= _MAX_MEDIA_BYTES:
            raise ValueError(f"media.max_bytes must be between 1 and {_MAX_MEDIA_BYTES}")
        if type(self.ttl_seconds) is not int or not 0 < self.ttl_seconds <= _MAX_MEDIA_TTL_SECONDS:
            raise ValueError(f"media.ttl_seconds must be between 1 and {_MAX_MEDIA_TTL_SECONDS}")
        if type(self.max_total_bytes) is not int or self.max_total_bytes < self.max_bytes:
            raise ValueError("media.max_total_bytes must be at least media.max_bytes")
        if not math.isfinite(self.wait_seconds) or not 0 < self.wait_seconds <= _MAX_MEDIA_WAIT_SECONDS:
            raise ValueError(f"media.wait_seconds must be finite and between 0 and {_MAX_MEDIA_WAIT_SECONDS}")
        _validate_media_public_base_url(self.public_base_url)


@dataclass(frozen=True, slots=True)
class MentionsConfig:
    """Search profiles for messages of groups and channels, loaded from their own file."""

    profiles: tuple[MentionProfile, ...] = ()


@dataclass(frozen=True, slots=True)
class McpTelegramConfig:
    """Complete operator configuration for one mcp-telegram runtime."""

    state: StateConfig
    freshness: FreshnessConfig = field(default_factory=FreshnessConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    flood_wait: FloodWaitConfig = field(default_factory=FloodWaitConfig)
    telegram_rpc: TelegramRpcConfig = field(default_factory=TelegramRpcConfig)
    entity_profile: EntityProfileConfig = field(default_factory=EntityProfileConfig)
    scheduling: SchedulingConfig = field(default_factory=SchedulingConfig)
    response: ResponseConfig = field(default_factory=ResponseConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    mentions: MentionsConfig = field(default_factory=MentionsConfig)
    http: HttpServerConfig = field(default_factory=HttpServerConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def get_config_path() -> Path:
    """Return the default mcp-telegram operator config path."""
    return xdg_config_home() / "mcp-telegram" / "config.toml"


def _read_config(path: Path) -> dict[str, object]:
    if not path.exists():
        raise ConfigError(
            f'Missing mcp-telegram config: {path}. Create it with:\n[state]\ndir = "/path/to/mcp-telegram-state"'
        )
    try:
        with path.open("rb") as config_file:
            return cast(dict[str, object], tomllib.load(config_file))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read config {path}: {exc}") from exc


def _table(data: dict[str, object], key: str, path: Path, *, required: bool) -> dict[str, object] | None:
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, dict):
        qualifier = "Missing" if value is None else "Invalid"
        raise ConfigError(f"{qualifier} [{key}] section in {path}")
    return cast(dict[str, object], value)


def _reject_unknown_keys(data: dict[str, object], allowed: set[str], section: str, path: Path) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"Unknown key(s) in [{section}] in {path}: {', '.join(unknown)}")


def _positive_int(data: dict[str, object], key: str, section: str, path: Path, default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected integer >= 1")
    return value


def _positive_float(data: dict[str, object], key: str, section: str, path: Path, default: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected number > 0")
    return float(value)


def _at_least_one_float(data: dict[str, object], key: str, section: str, path: Path, default: float) -> float:
    value = _positive_float(data, key, section, path, default)
    if value < 1:
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected number >= 1")
    return value


def _non_negative_int(data: dict[str, object], key: str, section: str, path: Path, default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected integer >= 0")
    return value


def _bool(data: dict[str, object], key: str, section: str, path: Path, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected boolean")
    return value


def _non_empty_str(data: dict[str, object], key: str, section: str, path: Path, default: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected non-empty string")
    return value


def _retry_schedule(
    data: dict[str, object], key: str, section: str, path: Path, default: tuple[int, ...]
) -> tuple[int, ...]:
    value = data.get(key, default)
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in value)
    ):
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected a non-empty array of integers >= 1")
    return tuple(value)


def _retry_delays_float(
    data: dict[str, object], key: str, section: str, path: Path, default: tuple[float, ...]
) -> tuple[float, ...]:
    value = data.get(key, default)
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(
            isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)) or item < 0
            for item in value
        )
    ):
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected a non-empty array of finite numbers >= 0")
    return tuple(float(item) for item in value)


def _http_port(value: object, *, error_type: type[Exception] = ConfigError) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in _VALID_HTTP_PORTS:
        raise error_type("HTTP port must be between 1 and 65535")
    return value


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


def _env_positive_float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number > 0") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a number > 0")
    return value


def _env_at_least_one_float(environ: Mapping[str, str], name: str, default: float) -> float:
    value = _env_positive_float(environ, name, default)
    if value < 1:
        raise ConfigError(f"{name} must be a number >= 1")
    return value


def _env_non_negative_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer >= 0") from exc
    if value < 0:
        raise ConfigError(f"{name} must be an integer >= 0")
    return value


def _env_positive_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer > 0") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be an integer > 0")
    return value


def _env_non_negative_float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a finite number >= 0") from exc
    if not math.isfinite(value) or value < 0:
        raise ConfigError(f"{name} must be a finite number >= 0")
    return value


def _env_fact_hydration_batch_size(environ: Mapping[str, str], default: int) -> int:
    value = _env_positive_int(environ, "FACT_HYDRATION_BATCH_SIZE", default)
    if value > _MAX_FACT_HYDRATION_BATCH_SIZE:
        raise ConfigError("FACT_HYDRATION_BATCH_SIZE must be an integer <= 100")
    return value


def _env_fact_hydration_max_requests(environ: Mapping[str, str], default: int) -> int:
    return _env_positive_int(environ, "FACT_HYDRATION_MAX_REQUESTS_PER_CYCLE", default)


def _resolve_activity_hot_sweep_config(
    config: ActivityHotSweepConfig, env: Mapping[str, str]
) -> ActivityHotSweepConfig:
    try:
        return ActivityHotSweepConfig(
            loop_interval_seconds=_env_positive_float(
                env, "ACTIVITY_HOT_SWEEP_LOOP_INTERVAL_SECONDS", config.loop_interval_seconds
            ),
            max_peers_per_pass=_env_positive_int(
                env, "ACTIVITY_HOT_SWEEP_MAX_PEERS_PER_PASS", config.max_peers_per_pass
            ),
            base_due_seconds=_env_positive_float(env, "ACTIVITY_HOT_SWEEP_BASE_DUE_SECONDS", config.base_due_seconds),
            max_due_seconds=_env_positive_float(env, "ACTIVITY_HOT_SWEEP_MAX_DUE_SECONDS", config.max_due_seconds),
            jitter_max_seconds=_env_non_negative_float(
                env, "ACTIVITY_HOT_SWEEP_JITTER_MAX_SECONDS", config.jitter_max_seconds
            ),
            initial_spread_seconds=_env_positive_float(
                env, "ACTIVITY_HOT_SWEEP_INITIAL_SPREAD_SECONDS", config.initial_spread_seconds
            ),
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def resolve_scheduling_config(
    config: SchedulingConfig,
    environ: Mapping[str, str] | None = None,
) -> SchedulingConfig:
    """Apply documented environment overrides to daemon scheduling policy."""
    env = os.environ if environ is None else environ
    return replace(
        config,
        read_position_reconciliation_seconds=_env_positive_float(
            env, "READ_POSITION_RECONCILIATION_SECONDS", config.read_position_reconciliation_seconds
        ),
        read_position_reconciliation_max_dialogs_per_pass=_env_positive_int(
            env,
            "READ_POSITION_RECONCILIATION_MAX_DIALOGS_PER_PASS",
            config.read_position_reconciliation_max_dialogs_per_pass,
        ),
        read_position_reconciliation_failure_cooldown_seconds=_env_at_least_one_float(
            env,
            "READ_POSITION_RECONCILIATION_FAILURE_COOLDOWN_SECONDS",
            config.read_position_reconciliation_failure_cooldown_seconds,
        ),
        read_position_reconciliation_batch_size=_env_positive_int(
            env,
            "READ_POSITION_RECONCILIATION_BATCH_SIZE",
            config.read_position_reconciliation_batch_size,
        ),
        read_position_reconciliation_batch_pause_seconds=_env_positive_float(
            env,
            "READ_POSITION_RECONCILIATION_BATCH_PAUSE_SECONDS",
            config.read_position_reconciliation_batch_pause_seconds,
        ),
        reconciliation_hourly_seconds=_env_positive_float(
            env, "RECON_HOURLY_SECONDS", config.reconciliation_hourly_seconds
        ),
        reconnect_catch_up_interval_seconds=_env_positive_float(
            env, "RECONNECT_CATCH_UP_INTERVAL_SECONDS", config.reconnect_catch_up_interval_seconds
        ),
        access_probe_enabled=env.get("ACCESS_PROBE_ENABLED", str(config.access_probe_enabled)).strip().lower()
        in {"1", "true", "yes", "on"},
        access_probe_cooldown_seconds=_env_non_negative_int(
            env, "ACCESS_PROBE_COOLDOWN_SECONDS", config.access_probe_cooldown_seconds
        ),
        message_fact_refresh_reaction_max_messages_per_cycle=_env_non_negative_int(
            env,
            "MESSAGE_FACT_REFRESH_REACTION_MAX_MESSAGES_PER_CYCLE",
            config.message_fact_refresh_reaction_max_messages_per_cycle,
        ),
        reaction_detail_max_pages_per_cycle=_env_positive_int(
            env,
            "REACTION_DETAIL_MAX_PAGES_PER_CYCLE",
            config.reaction_detail_max_pages_per_cycle,
        ),
        reaction_detail_cycle_seconds=_env_positive_int(
            env,
            "REACTION_DETAIL_CYCLE_SECONDS",
            config.reaction_detail_cycle_seconds,
        ),
        reaction_detail_unavailable_retry_seconds=_env_positive_int(
            env,
            "REACTION_DETAIL_UNAVAILABLE_RETRY_SECONDS",
            config.reaction_detail_unavailable_retry_seconds,
        ),
        message_fact_refresh_read_at_max_messages_per_cycle=_env_non_negative_int(
            env,
            "MESSAGE_FACT_REFRESH_READ_AT_MAX_MESSAGES_PER_CYCLE",
            config.message_fact_refresh_read_at_max_messages_per_cycle,
        ),
        message_fact_refresh_pause_seconds=_env_positive_float(
            env,
            "MESSAGE_FACT_REFRESH_PAUSE_SECONDS",
            config.message_fact_refresh_pause_seconds,
        ),
        activity_hot_sweep=_resolve_activity_hot_sweep_config(config.activity_hot_sweep, env),
        activity_rpc_timeout_seconds=_env_positive_float(
            env, "ACTIVITY_RPC_TIMEOUT_SECONDS", config.activity_rpc_timeout_seconds
        ),
        activity_cold_backfill_seconds=_env_positive_float(
            env, "ACTIVITY_COLD_BACKFILL_SECONDS", config.activity_cold_backfill_seconds
        ),
        activity_cold_backfill_batch_pause_seconds=_env_positive_float(
            env, "ACTIVITY_COLD_BACKFILL_BATCH_PAUSE", config.activity_cold_backfill_batch_pause_seconds
        ),
        activity_cold_enroll_seconds=_env_positive_float(
            env, "ACTIVITY_COLD_ENROLL_SECONDS", config.activity_cold_enroll_seconds
        ),
        activity_cold_access_retry_seconds=_env_positive_float(
            env, "ACTIVITY_COLD_ACCESS_RETRY_SECONDS", config.activity_cold_access_retry_seconds
        ),
        fact_hydration=FactHydrationConfig(
            interval_seconds=_env_positive_float(
                env, "FACT_HYDRATION_INTERVAL_SECONDS", config.fact_hydration.interval_seconds
            ),
            max_requests_per_cycle=_env_fact_hydration_max_requests(env, config.fact_hydration.max_requests_per_cycle),
            max_jobs_per_cycle=_env_positive_int(
                env, "FACT_HYDRATION_MAX_JOBS_PER_CYCLE", config.fact_hydration.max_jobs_per_cycle
            ),
            batch_size=_env_fact_hydration_batch_size(env, config.fact_hydration.batch_size),
            pause_between_requests_seconds=_env_positive_float(
                env,
                "FACT_HYDRATION_PAUSE_BETWEEN_REQUESTS_SECONDS",
                config.fact_hydration.pause_between_requests_seconds,
            ),
            retry_delay_seconds=_env_positive_int(
                env, "FACT_HYDRATION_RETRY_DELAY_SECONDS", config.fact_hydration.retry_delay_seconds
            ),
            circuit_retry_seconds=_env_positive_int(
                env, "FACT_HYDRATION_CIRCUIT_RETRY_SECONDS", config.fact_hydration.circuit_retry_seconds
            ),
            max_attempts=_env_positive_int(env, "FACT_HYDRATION_MAX_ATTEMPTS", config.fact_hydration.max_attempts),
            transcription_recheck_delay_seconds=_env_positive_int(
                env,
                "FACT_HYDRATION_TRANSCRIPTION_RECHECK_DELAY_SECONDS",
                config.fact_hydration.transcription_recheck_delay_seconds,
            ),
            backfill_debt_limit=config.fact_hydration.backfill_debt_limit,
        ),
    )


def resolve_logging_config(environ: Mapping[str, str] | None = None) -> LoggingConfig:
    """Return the normalized process log level from its environment override."""
    env = os.environ if environ is None else environ
    defaults = LoggingConfig()
    return LoggingConfig(
        level=env.get("LOG_LEVEL", defaults.level).upper(),
        daemon_api_slow_request_seconds=_env_positive_float(
            env,
            "DAEMON_API_SLOW_REQUEST_SECONDS",
            defaults.daemon_api_slow_request_seconds,
        ),
    )


def resolve_http_server_config(
    *,
    host: str | None = None,
    port: int | None = None,
    environ: Mapping[str, str] | None = None,
    base: HttpServerConfig | None = None,
) -> HttpServerConfig:
    """Resolve HTTP settings from CLI values, environment, and operator defaults."""
    env = os.environ if environ is None else environ
    defaults = HttpServerConfig() if base is None else base
    resolved_host = host if host is not None else env.get("MCP_TELEGRAM_HTTP_HOST") or defaults.host
    if port is not None:
        resolved_port = _http_port(port)
    else:
        raw_port = env.get("MCP_TELEGRAM_HTTP_PORT")
        if raw_port is None or not raw_port.strip():
            resolved_port = defaults.port
        elif raw_port.isdecimal():
            resolved_port = _http_port(int(raw_port))
        else:
            raise ConfigError("MCP_TELEGRAM_HTTP_PORT must be an integer")
    return HttpServerConfig(
        host=resolved_host,
        port=resolved_port,
        allow_unsafe=env.get("MCP_TELEGRAM_HTTP_ALLOW_UNSAFE", "").strip().lower() in {"1", "true", "yes", "on"},
        allowed_hosts=_csv(env.get("MCP_TELEGRAM_HTTP_ALLOWED_HOSTS")),
        allowed_origins=_csv(env.get("MCP_TELEGRAM_HTTP_ALLOWED_ORIGINS")),
    )


def _nested_table(
    parent: dict[str, object] | None,
    key: str,
    section: str,
    path: Path,
) -> dict[str, object] | None:
    if parent is None:
        return None
    value = parent.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError(f"Invalid [{section}] section in {path}")
    return cast(dict[str, object], value)


def _parse_state(data: dict[str, object], path: Path) -> StateConfig:
    state_data = _table(data, "state", path, required=True)
    assert state_data is not None
    _reject_unknown_keys(state_data, {"dir"}, "state", path)
    state_dir = state_data.get("dir")
    if not isinstance(state_dir, str) or not state_dir.strip():
        raise ConfigError(f"Missing non-empty state.dir in {path}")
    return StateConfig(dir=Path(state_dir).expanduser())


def _parse_freshness(data: dict[str, object], path: Path) -> FreshnessConfig:
    freshness_data = _table(data, "freshness", path, required=False)
    if freshness_data is not None:
        _reject_unknown_keys(freshness_data, {"read_receipts", "inbox", "entities"}, "freshness", path)
    receipts_data = _nested_table(freshness_data, "read_receipts", "freshness.read_receipts", path) or {}
    inbox_data = _nested_table(freshness_data, "inbox", "freshness.inbox", path) or {}
    entities_data = _nested_table(freshness_data, "entities", "freshness.entities", path) or {}
    _reject_unknown_keys(receipts_data, {"read_at_ttl_seconds"}, "freshness.read_receipts", path)
    _reject_unknown_keys(inbox_data, {"deleted_message_visibility_seconds"}, "freshness.inbox", path)
    _reject_unknown_keys(
        entities_data,
        {
            "detail_ttl_seconds",
            "user_directory_ttl_seconds",
            "group_directory_ttl_seconds",
            "resolver_enrichment_ttl_seconds",
        },
        "freshness.entities",
        path,
    )
    defaults = FreshnessConfig()
    return FreshnessConfig(
        read_receipts=ReadReceiptsConfig(
            read_at_ttl_seconds=_positive_int(
                receipts_data,
                "read_at_ttl_seconds",
                "freshness.read_receipts",
                path,
                defaults.read_receipts.read_at_ttl_seconds,
            )
        ),
        inbox=InboxConfig(
            deleted_message_visibility_seconds=_positive_int(
                inbox_data,
                "deleted_message_visibility_seconds",
                "freshness.inbox",
                path,
                defaults.inbox.deleted_message_visibility_seconds,
            )
        ),
        entities=EntitiesConfig(
            detail_ttl_seconds=_positive_int(
                entities_data, "detail_ttl_seconds", "freshness.entities", path, defaults.entities.detail_ttl_seconds
            ),
            user_directory_ttl_seconds=_positive_int(
                entities_data,
                "user_directory_ttl_seconds",
                "freshness.entities",
                path,
                defaults.entities.user_directory_ttl_seconds,
            ),
            group_directory_ttl_seconds=_positive_int(
                entities_data,
                "group_directory_ttl_seconds",
                "freshness.entities",
                path,
                defaults.entities.group_directory_ttl_seconds,
            ),
            resolver_enrichment_ttl_seconds=_positive_int(
                entities_data,
                "resolver_enrichment_ttl_seconds",
                "freshness.entities",
                path,
                defaults.entities.resolver_enrichment_ttl_seconds,
            ),
        ),
    )


def _parse_entity_profile(data: dict[str, object], path: Path) -> EntityProfileConfig:
    """Parse progressive entity-profile budgets and validate IPC headroom."""
    section = _table(data, "entity_profile", path, required=False) or {}
    _reject_unknown_keys(
        section,
        {
            "full_user_pair_enabled",
            "foreground_resolve_seconds",
            "foreground_refresh_wait_seconds",
            "rpc_timeout_seconds",
            "refresh_timeout_seconds",
        },
        "entity_profile",
        path,
    )
    defaults = EntityProfileConfig()
    try:
        result = EntityProfileConfig(
            full_user_pair_enabled=_bool(
                section, "full_user_pair_enabled", "entity_profile", path, defaults.full_user_pair_enabled
            ),
            foreground_resolve_seconds=_positive_float(
                section, "foreground_resolve_seconds", "entity_profile", path, defaults.foreground_resolve_seconds
            ),
            foreground_refresh_wait_seconds=_positive_float(
                section,
                "foreground_refresh_wait_seconds",
                "entity_profile",
                path,
                defaults.foreground_refresh_wait_seconds,
            ),
            rpc_timeout_seconds=_positive_float(
                section, "rpc_timeout_seconds", "entity_profile", path, defaults.rpc_timeout_seconds
            ),
            refresh_timeout_seconds=_positive_float(
                section, "refresh_timeout_seconds", "entity_profile", path, defaults.refresh_timeout_seconds
            ),
        )
    except ValueError as exc:
        raise ConfigError(f"Invalid entity_profile policy in {path}: {exc}") from exc
    if "refresh_timeout_seconds" in section:
        logger.info(
            "entity_profile.refresh_timeout_seconds is deprecated and does not limit durable acquisition; "
            "shared admission and the post-dispatch rpc_timeout_seconds apply"
        )
    return result


def _optional_section(data: dict[str, object], name: str, allowed: set[str], path: Path) -> dict[str, object]:
    section = _table(data, name, path, required=False) or {}
    _reject_unknown_keys(section, allowed, name, path)
    return section


def _parse_telemetry(data: dict[str, object], path: Path) -> TelemetryConfig:
    telemetry_data = _optional_section(
        data,
        "telemetry",
        {"retention_ttl_seconds", "runtime_observations"},
        path,
    )
    defaults = TelemetryConfig()
    runtime_data = (
        _nested_table(
            telemetry_data,
            "runtime_observations",
            "telemetry.runtime_observations",
            path,
        )
        or {}
    )
    runtime_keys = {
        "prune_every_writes",
        "writer_busy_timeout_ms",
        "queue_capacity",
        "writer_startup_wait_seconds",
        "shutdown_drain_grace_seconds",
        "row_cap",
        "rpc_summary_interval_seconds",
    }
    _reject_unknown_keys(runtime_data, runtime_keys, "telemetry.runtime_observations", path)
    runtime_defaults = defaults.runtime_observations
    try:
        runtime_policy = RuntimeObservationConfig(
            prune_every_writes=_positive_int(
                runtime_data,
                "prune_every_writes",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.prune_every_writes,
            ),
            writer_busy_timeout_ms=_positive_int(
                runtime_data,
                "writer_busy_timeout_ms",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.writer_busy_timeout_ms,
            ),
            queue_capacity=_positive_int(
                runtime_data,
                "queue_capacity",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.queue_capacity,
            ),
            writer_startup_wait_seconds=_positive_float(
                runtime_data,
                "writer_startup_wait_seconds",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.writer_startup_wait_seconds,
            ),
            shutdown_drain_grace_seconds=_positive_float(
                runtime_data,
                "shutdown_drain_grace_seconds",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.shutdown_drain_grace_seconds,
            ),
            row_cap=_positive_int(
                runtime_data,
                "row_cap",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.row_cap,
            ),
            rpc_summary_interval_seconds=_positive_float(
                runtime_data,
                "rpc_summary_interval_seconds",
                "telemetry.runtime_observations",
                path,
                runtime_defaults.rpc_summary_interval_seconds,
            ),
        )
    except ValueError as exc:
        raise ConfigError(f"Invalid telemetry.runtime_observations policy in {path}: {exc}") from exc
    return TelemetryConfig(
        retention_ttl_seconds=_positive_int(
            telemetry_data,
            "retention_ttl_seconds",
            "telemetry",
            path,
            defaults.retention_ttl_seconds,
        ),
        runtime_observations=runtime_policy,
    )


def _parse_response(data: dict[str, object], path: Path) -> ResponseConfig:
    response_data = _optional_section(data, "response", {"draft_response_budget_bytes"}, path)
    defaults = ResponseConfig()
    return ResponseConfig(
        draft_response_budget_bytes=_positive_int(
            response_data,
            "draft_response_budget_bytes",
            "response",
            path,
            defaults.draft_response_budget_bytes,
        )
    )


def _parse_flood_wait(data: dict[str, object], path: Path) -> FloodWaitConfig:
    flood_data = _optional_section(
        data,
        "flood_wait",
        {
            "kill_switch_enabled",
            "kill_switch_window_seconds",
            "kill_switch_max_events",
            "kill_switch_max_wait_seconds",
            "fallback_wait_seconds",
            "cooldown_buffer_seconds",
            "auto_resume_enabled",
        },
        path,
    )
    defaults = FloodWaitConfig()
    return FloodWaitConfig(
        auto_resume_enabled=_bool(flood_data, "auto_resume_enabled", "flood_wait", path, defaults.auto_resume_enabled),
        kill_switch_enabled=_bool(flood_data, "kill_switch_enabled", "flood_wait", path, defaults.kill_switch_enabled),
        kill_switch_window_seconds=_positive_int(
            flood_data, "kill_switch_window_seconds", "flood_wait", path, defaults.kill_switch_window_seconds
        ),
        kill_switch_max_events=_positive_int(
            flood_data, "kill_switch_max_events", "flood_wait", path, defaults.kill_switch_max_events
        ),
        kill_switch_max_wait_seconds=_positive_int(
            flood_data, "kill_switch_max_wait_seconds", "flood_wait", path, defaults.kill_switch_max_wait_seconds
        ),
        fallback_wait_seconds=_positive_int(
            flood_data, "fallback_wait_seconds", "flood_wait", path, defaults.fallback_wait_seconds
        ),
        cooldown_buffer_seconds=_non_negative_float(
            flood_data, "cooldown_buffer_seconds", "flood_wait", path, defaults.cooldown_buffer_seconds
        ),
    )


def _parse_telegram_rpc(data: dict[str, object], path: Path) -> TelegramRpcConfig:
    rpc_data = _optional_section(
        data,
        "telegram_rpc",
        {
            "transport_contract_version",
            "max_calls_per_period",
            "period_seconds",
            "transient_retry_delays_seconds",
            "scheduler",
        },
        path,
    )
    contract_version = rpc_data.get("transport_contract_version")
    if type(contract_version) is not int or contract_version != 1:
        raise ConfigError(f"Invalid telegram_rpc.transport_contract_version in {path}: expected integer 1")
    defaults = TelegramRpcConfig()
    scheduler_data = _nested_table(rpc_data, "scheduler", "telegram_rpc.scheduler", path) or {}
    scheduler_keys = {
        "interactive_weight",
        "live_sync_weight",
        "background_weight",
        "interactive_queue_capacity",
        "live_sync_queue_capacity",
        "background_queue_capacity",
        "interactive_deadline_seconds",
        "live_sync_deadline_seconds",
        "background_deadline_seconds",
        "admission_retry_seconds",
        "update_loop_retry_seconds",
    }
    _reject_unknown_keys(scheduler_data, scheduler_keys, "telegram_rpc.scheduler", path)
    scheduler_defaults = defaults.scheduler
    scheduler = TelegramRpcSchedulerConfig(
        interactive_weight=_positive_int(
            scheduler_data, "interactive_weight", "telegram_rpc.scheduler", path, scheduler_defaults.interactive_weight
        ),
        live_sync_weight=_positive_int(
            scheduler_data, "live_sync_weight", "telegram_rpc.scheduler", path, scheduler_defaults.live_sync_weight
        ),
        background_weight=_positive_int(
            scheduler_data, "background_weight", "telegram_rpc.scheduler", path, scheduler_defaults.background_weight
        ),
        interactive_queue_capacity=_positive_int(
            scheduler_data,
            "interactive_queue_capacity",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.interactive_queue_capacity,
        ),
        live_sync_queue_capacity=_positive_int(
            scheduler_data,
            "live_sync_queue_capacity",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.live_sync_queue_capacity,
        ),
        background_queue_capacity=_positive_int(
            scheduler_data,
            "background_queue_capacity",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.background_queue_capacity,
        ),
        interactive_deadline_seconds=_positive_float(
            scheduler_data,
            "interactive_deadline_seconds",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.interactive_deadline_seconds,
        ),
        live_sync_deadline_seconds=_positive_float(
            scheduler_data,
            "live_sync_deadline_seconds",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.live_sync_deadline_seconds,
        ),
        background_deadline_seconds=_positive_float(
            scheduler_data,
            "background_deadline_seconds",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.background_deadline_seconds,
        ),
        admission_retry_seconds=_positive_int(
            scheduler_data,
            "admission_retry_seconds",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.admission_retry_seconds,
        ),
        update_loop_retry_seconds=_positive_float(
            scheduler_data,
            "update_loop_retry_seconds",
            "telegram_rpc.scheduler",
            path,
            scheduler_defaults.update_loop_retry_seconds,
        ),
    )
    return TelegramRpcConfig(
        transport_contract_version=1,
        max_calls_per_period=_positive_int(
            rpc_data,
            "max_calls_per_period",
            "telegram_rpc",
            path,
            defaults.max_calls_per_period,
        ),
        period_seconds=_positive_float(rpc_data, "period_seconds", "telegram_rpc", path, defaults.period_seconds),
        transient_retry_delays_seconds=_retry_delays_float(
            rpc_data,
            "transient_retry_delays_seconds",
            "telegram_rpc",
            path,
            defaults.transient_retry_delays_seconds,
        ),
        scheduler=scheduler,
    )


def _parse_fact_hydration(data: dict[str, object], path: Path, defaults: SchedulingConfig) -> FactHydrationConfig:
    hydration_data = _nested_table(data, "fact_hydration", "scheduling.fact_hydration", path) or {}
    _reject_unknown_keys(
        hydration_data,
        {
            "interval_seconds",
            "max_requests_per_cycle",
            "max_jobs_per_cycle",
            "batch_size",
            "pause_between_requests_seconds",
            "retry_delay_seconds",
            "circuit_retry_seconds",
            "max_attempts",
            "transcription_recheck_delay_seconds",
            "backfill_debt_limit",
        },
        "scheduling.fact_hydration",
        path,
    )
    hydration_defaults = defaults.fact_hydration
    hydration_batch_size = _positive_int(
        hydration_data, "batch_size", "scheduling.fact_hydration", path, hydration_defaults.batch_size
    )
    if hydration_batch_size > _MAX_FACT_HYDRATION_BATCH_SIZE:
        raise ConfigError(f"Invalid scheduling.fact_hydration.batch_size in {path}: expected integer <= 100")
    hydration_max_requests = _positive_int(
        hydration_data,
        "max_requests_per_cycle",
        "scheduling.fact_hydration",
        path,
        hydration_defaults.max_requests_per_cycle,
    )
    hydration_max_jobs = _positive_int(
        hydration_data,
        "max_jobs_per_cycle",
        "scheduling.fact_hydration",
        path,
        hydration_defaults.max_jobs_per_cycle,
    )
    return FactHydrationConfig(
        interval_seconds=_positive_float(
            hydration_data, "interval_seconds", "scheduling.fact_hydration", path, hydration_defaults.interval_seconds
        ),
        max_requests_per_cycle=hydration_max_requests,
        max_jobs_per_cycle=hydration_max_jobs,
        batch_size=hydration_batch_size,
        pause_between_requests_seconds=_positive_float(
            hydration_data,
            "pause_between_requests_seconds",
            "scheduling.fact_hydration",
            path,
            hydration_defaults.pause_between_requests_seconds,
        ),
        retry_delay_seconds=_positive_int(
            hydration_data,
            "retry_delay_seconds",
            "scheduling.fact_hydration",
            path,
            hydration_defaults.retry_delay_seconds,
        ),
        circuit_retry_seconds=_positive_int(
            hydration_data,
            "circuit_retry_seconds",
            "scheduling.fact_hydration",
            path,
            hydration_defaults.circuit_retry_seconds,
        ),
        max_attempts=_positive_int(
            hydration_data, "max_attempts", "scheduling.fact_hydration", path, hydration_defaults.max_attempts
        ),
        transcription_recheck_delay_seconds=_positive_int(
            hydration_data,
            "transcription_recheck_delay_seconds",
            "scheduling.fact_hydration",
            path,
            hydration_defaults.transcription_recheck_delay_seconds,
        ),
        backfill_debt_limit=_positive_int(
            hydration_data,
            "backfill_debt_limit",
            "scheduling.fact_hydration",
            path,
            hydration_defaults.backfill_debt_limit,
        ),
    )


def _parse_folder_projection(data: dict[str, object], path: Path, defaults: SchedulingConfig) -> FolderProjectionConfig:
    folder_data = _nested_table(data, "folder_projection", "scheduling.folder_projection", path) or {}
    _reject_unknown_keys(
        folder_data,
        {
            "refresh_interval_seconds",
            "jitter_ratio",
            "retry_delays_seconds",
            "retry_cap_seconds",
            "warning_failure_threshold",
            "stale_after_seconds",
        },
        "scheduling.folder_projection",
        path,
    )
    folder_defaults = defaults.folder_projection
    stale_value = folder_data.get("stale_after_seconds", folder_defaults.stale_after_seconds)
    if stale_value is not None and (
        isinstance(stale_value, bool) or not isinstance(stale_value, int) or stale_value < 1
    ):
        raise ConfigError(f"Invalid scheduling.folder_projection.stale_after_seconds in {path}: expected integer >= 1")
    jitter = folder_data.get("jitter_ratio", folder_defaults.jitter_ratio)
    if isinstance(jitter, bool) or not isinstance(jitter, (int, float)) or not 0 <= float(jitter) <= 1:
        raise ConfigError(
            f"Invalid scheduling.folder_projection.jitter_ratio in {path}: expected number between 0 and 1"
        )
    refresh_interval_seconds = _at_least_one_float(
        folder_data,
        "refresh_interval_seconds",
        "scheduling.folder_projection",
        path,
        folder_defaults.refresh_interval_seconds,
    )
    return FolderProjectionConfig(
        refresh_interval_seconds=refresh_interval_seconds,
        jitter_ratio=float(jitter),
        retry_delays_seconds=_retry_schedule(
            folder_data,
            "retry_delays_seconds",
            "scheduling.folder_projection",
            path,
            folder_defaults.retry_delays_seconds,
        ),
        retry_cap_seconds=_positive_int(
            folder_data, "retry_cap_seconds", "scheduling.folder_projection", path, folder_defaults.retry_cap_seconds
        ),
        warning_failure_threshold=_positive_int(
            folder_data,
            "warning_failure_threshold",
            "scheduling.folder_projection",
            path,
            folder_defaults.warning_failure_threshold,
        ),
        stale_after_seconds=stale_value,
    )


def _parse_draft_recovery(data: dict[str, object], path: Path, defaults: DraftRecoveryConfig) -> DraftRecoveryConfig:
    section = _nested_table(data, "draft_recovery", "scheduling.draft_recovery", path) or {}
    _reject_unknown_keys(section, {"retry_delays_seconds"}, "scheduling.draft_recovery", path)
    return DraftRecoveryConfig(
        retry_delays_seconds=_retry_schedule(
            section,
            "retry_delays_seconds",
            "scheduling.draft_recovery",
            path,
            defaults.retry_delays_seconds,
        )
    )


def _parse_activity_hot_sweep(
    data: dict[str, object], path: Path, defaults: ActivityHotSweepConfig
) -> ActivityHotSweepConfig:
    section = _nested_table(data, "activity_hot_sweep", "scheduling.activity_hot_sweep", path) or {}
    _reject_unknown_keys(
        section,
        {
            "loop_interval_seconds",
            "max_peers_per_pass",
            "base_due_seconds",
            "max_due_seconds",
            "jitter_max_seconds",
            "initial_spread_seconds",
        },
        "scheduling.activity_hot_sweep",
        path,
    )
    base_due_seconds = _positive_float(
        section, "base_due_seconds", "scheduling.activity_hot_sweep", path, defaults.base_due_seconds
    )
    max_due_seconds = _positive_float(
        section, "max_due_seconds", "scheduling.activity_hot_sweep", path, defaults.max_due_seconds
    )
    if max_due_seconds < base_due_seconds:
        raise ConfigError(
            f"Invalid scheduling.activity_hot_sweep.max_due_seconds in {path}: expected >= base_due_seconds"
        )
    return ActivityHotSweepConfig(
        loop_interval_seconds=_positive_float(
            section, "loop_interval_seconds", "scheduling.activity_hot_sweep", path, defaults.loop_interval_seconds
        ),
        max_peers_per_pass=_positive_int(
            section, "max_peers_per_pass", "scheduling.activity_hot_sweep", path, defaults.max_peers_per_pass
        ),
        base_due_seconds=base_due_seconds,
        max_due_seconds=max_due_seconds,
        jitter_max_seconds=_non_negative_float(
            section, "jitter_max_seconds", "scheduling.activity_hot_sweep", path, defaults.jitter_max_seconds
        ),
        initial_spread_seconds=_positive_float(
            section, "initial_spread_seconds", "scheduling.activity_hot_sweep", path, defaults.initial_spread_seconds
        ),
    )


def _parse_automatic_group_history(
    data: dict[str, object], path: Path, defaults: AutomaticGroupHistoryConfig
) -> AutomaticGroupHistoryConfig:
    section = _nested_table(data, "automatic_group_history", "scheduling.automatic_group_history", path) or {}
    _reject_unknown_keys(
        section,
        {"max_members", "recent_days", "max_messages", "probe_retry_seconds"},
        "scheduling.automatic_group_history",
        path,
    )
    return AutomaticGroupHistoryConfig(
        max_members=_positive_int(
            section, "max_members", "scheduling.automatic_group_history", path, defaults.max_members
        ),
        recent_days=_positive_int(
            section, "recent_days", "scheduling.automatic_group_history", path, defaults.recent_days
        ),
        max_messages=_positive_int(
            section, "max_messages", "scheduling.automatic_group_history", path, defaults.max_messages
        ),
        probe_retry_seconds=_positive_int(
            section,
            "probe_retry_seconds",
            "scheduling.automatic_group_history",
            path,
            defaults.probe_retry_seconds,
        ),
    )


def _parse_recent_history(data: dict[str, object], path: Path, defaults: RecentHistoryConfig) -> RecentHistoryConfig:
    section = _nested_table(data, "recent_history", "scheduling.recent_history", path) or {}
    _reject_unknown_keys(section, {"min_messages", "days"}, "scheduling.recent_history", path)
    return RecentHistoryConfig(
        min_messages=_positive_int(section, "min_messages", "scheduling.recent_history", path, defaults.min_messages),
        days=_positive_int(section, "days", "scheduling.recent_history", path, defaults.days),
    )


def _parse_message_retention(
    data: dict[str, object], path: Path, defaults: MessageRetentionConfig
) -> MessageRetentionConfig:
    section = _nested_table(data, "message_retention", "scheduling.message_retention", path) or {}
    _reject_unknown_keys(
        section,
        {"non_member_days", "context_messages", "context_inaccessible_retry_days"},
        "scheduling.message_retention",
        path,
    )
    return MessageRetentionConfig(
        non_member_days=_positive_int(
            section, "non_member_days", "scheduling.message_retention", path, defaults.non_member_days
        ),
        context_messages=_positive_int(
            section, "context_messages", "scheduling.message_retention", path, defaults.context_messages
        ),
        context_inaccessible_retry_days=_positive_int(
            section,
            "context_inaccessible_retry_days",
            "scheduling.message_retention",
            path,
            defaults.context_inaccessible_retry_days,
        ),
    )


def _non_negative_float(data: dict[str, object], key: str, section: str, path: Path, default: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value < 0:
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected finite number >= 0")
    return float(value)


def _parse_scheduling(data: dict[str, object], path: Path) -> SchedulingConfig:
    defaults = SchedulingConfig()
    allowed = {
        "self_profile_refresh_seconds",
        "read_position_reconciliation_seconds",
        "read_position_reconciliation_max_dialogs_per_pass",
        "read_position_reconciliation_failure_cooldown_seconds",
        "read_position_reconciliation_batch_size",
        "read_position_reconciliation_batch_pause_seconds",
        "reconciliation_hourly_seconds",
        "reconnect_catch_up_interval_seconds",
        "access_probe_enabled",
        "access_probe_cooldown_seconds",
        "message_fact_refresh_reaction_max_messages_per_cycle",
        "reaction_detail_max_pages_per_cycle",
        "reaction_detail_cycle_seconds",
        "reaction_detail_unavailable_retry_seconds",
        "message_fact_refresh_read_at_max_messages_per_cycle",
        "message_fact_refresh_pause_seconds",
        "activity_hot_sweep",
        "activity_rpc_timeout_seconds",
        "activity_cold_backfill_seconds",
        "activity_cold_backfill_batch_pause_seconds",
        "activity_cold_enroll_seconds",
        "activity_cold_access_retry_seconds",
        "draft_recovery",
        "fact_hydration",
        "folder_projection",
        "automatic_group_history",
        "recent_history",
        "message_retention",
    }
    scheduling_data = _optional_section(data, "scheduling", allowed, path)
    fact_hydration = _parse_fact_hydration(scheduling_data, path, defaults)
    draft_recovery = _parse_draft_recovery(scheduling_data, path, defaults.draft_recovery)
    folder_projection = _parse_folder_projection(scheduling_data, path, defaults)
    activity_hot_sweep = _parse_activity_hot_sweep(scheduling_data, path, defaults.activity_hot_sweep)
    automatic_group_history = _parse_automatic_group_history(scheduling_data, path, defaults.automatic_group_history)
    return SchedulingConfig(
        self_profile_refresh_seconds=_positive_float(
            scheduling_data,
            "self_profile_refresh_seconds",
            "scheduling",
            path,
            defaults.self_profile_refresh_seconds,
        ),
        read_position_reconciliation_seconds=_positive_float(
            scheduling_data,
            "read_position_reconciliation_seconds",
            "scheduling",
            path,
            defaults.read_position_reconciliation_seconds,
        ),
        read_position_reconciliation_max_dialogs_per_pass=_positive_int(
            scheduling_data,
            "read_position_reconciliation_max_dialogs_per_pass",
            "scheduling",
            path,
            defaults.read_position_reconciliation_max_dialogs_per_pass,
        ),
        read_position_reconciliation_failure_cooldown_seconds=_at_least_one_float(
            scheduling_data,
            "read_position_reconciliation_failure_cooldown_seconds",
            "scheduling",
            path,
            defaults.read_position_reconciliation_failure_cooldown_seconds,
        ),
        read_position_reconciliation_batch_size=_positive_int(
            scheduling_data,
            "read_position_reconciliation_batch_size",
            "scheduling",
            path,
            defaults.read_position_reconciliation_batch_size,
        ),
        read_position_reconciliation_batch_pause_seconds=_positive_float(
            scheduling_data,
            "read_position_reconciliation_batch_pause_seconds",
            "scheduling",
            path,
            defaults.read_position_reconciliation_batch_pause_seconds,
        ),
        reconciliation_hourly_seconds=_positive_float(
            scheduling_data,
            "reconciliation_hourly_seconds",
            "scheduling",
            path,
            defaults.reconciliation_hourly_seconds,
        ),
        reconnect_catch_up_interval_seconds=_positive_float(
            scheduling_data,
            "reconnect_catch_up_interval_seconds",
            "scheduling",
            path,
            defaults.reconnect_catch_up_interval_seconds,
        ),
        access_probe_enabled=_bool(
            scheduling_data, "access_probe_enabled", "scheduling", path, defaults.access_probe_enabled
        ),
        access_probe_cooldown_seconds=_non_negative_int(
            scheduling_data,
            "access_probe_cooldown_seconds",
            "scheduling",
            path,
            defaults.access_probe_cooldown_seconds,
        ),
        message_fact_refresh_reaction_max_messages_per_cycle=_non_negative_int(
            scheduling_data,
            "message_fact_refresh_reaction_max_messages_per_cycle",
            "scheduling",
            path,
            defaults.message_fact_refresh_reaction_max_messages_per_cycle,
        ),
        reaction_detail_max_pages_per_cycle=_positive_int(
            scheduling_data,
            "reaction_detail_max_pages_per_cycle",
            "scheduling",
            path,
            defaults.reaction_detail_max_pages_per_cycle,
        ),
        reaction_detail_cycle_seconds=_positive_int(
            scheduling_data,
            "reaction_detail_cycle_seconds",
            "scheduling",
            path,
            defaults.reaction_detail_cycle_seconds,
        ),
        reaction_detail_unavailable_retry_seconds=_positive_int(
            scheduling_data,
            "reaction_detail_unavailable_retry_seconds",
            "scheduling",
            path,
            defaults.reaction_detail_unavailable_retry_seconds,
        ),
        message_fact_refresh_read_at_max_messages_per_cycle=_non_negative_int(
            scheduling_data,
            "message_fact_refresh_read_at_max_messages_per_cycle",
            "scheduling",
            path,
            defaults.message_fact_refresh_read_at_max_messages_per_cycle,
        ),
        message_fact_refresh_pause_seconds=_positive_float(
            scheduling_data,
            "message_fact_refresh_pause_seconds",
            "scheduling",
            path,
            defaults.message_fact_refresh_pause_seconds,
        ),
        activity_rpc_timeout_seconds=_positive_float(
            scheduling_data,
            "activity_rpc_timeout_seconds",
            "scheduling",
            path,
            defaults.activity_rpc_timeout_seconds,
        ),
        activity_cold_backfill_seconds=_positive_float(
            scheduling_data,
            "activity_cold_backfill_seconds",
            "scheduling",
            path,
            defaults.activity_cold_backfill_seconds,
        ),
        activity_cold_backfill_batch_pause_seconds=_positive_float(
            scheduling_data,
            "activity_cold_backfill_batch_pause_seconds",
            "scheduling",
            path,
            defaults.activity_cold_backfill_batch_pause_seconds,
        ),
        activity_cold_enroll_seconds=_positive_float(
            scheduling_data,
            "activity_cold_enroll_seconds",
            "scheduling",
            path,
            defaults.activity_cold_enroll_seconds,
        ),
        activity_cold_access_retry_seconds=_positive_float(
            scheduling_data,
            "activity_cold_access_retry_seconds",
            "scheduling",
            path,
            defaults.activity_cold_access_retry_seconds,
        ),
        fact_hydration=fact_hydration,
        draft_recovery=draft_recovery,
        folder_projection=folder_projection,
        activity_hot_sweep=activity_hot_sweep,
        automatic_group_history=automatic_group_history,
        recent_history=_parse_recent_history(scheduling_data, path, defaults.recent_history),
        message_retention=_parse_message_retention(scheduling_data, path, defaults.message_retention),
    )


def _parse_media(data: dict[str, object], path: Path) -> MediaConfig:
    media_data = _optional_section(
        data,
        "media",
        {"max_bytes", "ttl_seconds", "max_total_bytes", "wait_seconds", "public_base_url"},
        path,
    )
    defaults = MediaConfig()
    raw_url = media_data.get("public_base_url")
    public_base_url: str | None = None
    if raw_url is not None:
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ConfigError(f"{path}: [media].public_base_url must be a non-empty https origin string")
        public_base_url = raw_url.strip()
    try:
        return MediaConfig(
            max_bytes=_positive_int(media_data, "max_bytes", "media", path, defaults.max_bytes),
            ttl_seconds=_positive_int(media_data, "ttl_seconds", "media", path, defaults.ttl_seconds),
            max_total_bytes=_positive_int(media_data, "max_total_bytes", "media", path, defaults.max_total_bytes),
            wait_seconds=_positive_float(media_data, "wait_seconds", "media", path, defaults.wait_seconds),
            public_base_url=public_base_url,
        )
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _parse_http(data: dict[str, object], path: Path) -> HttpServerConfig:
    http_data = _optional_section(data, "http", {"host", "port"}, path)
    defaults = HttpServerConfig()
    return HttpServerConfig(
        host=_non_empty_str(http_data, "host", "http", path, defaults.host),
        port=_http_port(http_data.get("port", defaults.port)),
    )


def _parse_logging(data: dict[str, object], path: Path) -> LoggingConfig:
    logging_data = _optional_section(data, "logging", {"level", "daemon_api_slow_request_seconds"}, path)
    defaults = LoggingConfig()
    return LoggingConfig(
        level=_non_empty_str(logging_data, "level", "logging", path, defaults.level).upper(),
        daemon_api_slow_request_seconds=_positive_float(
            logging_data,
            "daemon_api_slow_request_seconds",
            "logging",
            path,
            defaults.daemon_api_slow_request_seconds,
        ),
    )


def _terms(data: dict[str, object], key: str, section: str, path: Path) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected an array of non-empty strings")
    return tuple(item.strip() for item in cast(list[str], value))


def _read_mention_profiles(file: Path) -> list[dict[str, object]]:
    """Errors name the file and the field, never a value: the terms are private."""
    try:
        with file.open("rb") as profiles_file:
            document = cast(dict[str, object], tomllib.load(profiles_file))
    except OSError as exc:
        raise ConfigError(f"Could not read mentions.profiles_file {file}: {exc.strerror}") from exc
    except tomllib.TOMLDecodeError, UnicodeDecodeError:
        raise ConfigError(f"Invalid TOML in mentions profiles file {file}") from None
    _reject_unknown_keys(document, {"profile"}, "root", file)
    tables = document.get("profile", [])
    if not isinstance(tables, list) or any(not isinstance(table, dict) for table in tables):
        raise ConfigError(f"Invalid profile in {file}: expected [[profile]] tables")
    return cast(list[dict[str, object]], tables)


def _mention_signal(table: dict[str, object], section: str, file: Path) -> MentionSignal:
    _reject_unknown_keys(table, {"name", "account", "exact", "ambiguous", "forwards"}, section, file)
    name = table.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"Invalid {section}.name in {file}: expected a non-empty string")
    signal = MentionSignal(
        name.strip(),
        _bool(table, "account", section, file, False),
        _terms(table, "exact", section, file),
        _terms(table, "ambiguous", section, file),
        _peer_ids(table, "forwards", section, file),
    )
    if not (signal.account or signal.exact or signal.ambiguous or signal.forwards):
        raise ConfigError(f"Nothing to match in {section} of {file}: set exact, ambiguous, account or forwards")
    return signal


def _peer_ids(data: dict[str, object], key: str, section: str, path: Path) -> tuple[int, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or any(type(item) is not int for item in value):
        raise ConfigError(f"Invalid {section}.{key} in {path}: expected an array of ids")
    return tuple(cast(list[int], value))


def _claim_sources(signal: MentionSignal, claimed: set[int], section: str, file: Path) -> None:
    for source in signal.forwards:
        if source in claimed:
            raise ConfigError(f"Invalid {section}.forwards in {file}: the profile lists one of its ids twice")
        claimed.add(source)


def _claim_terms(signal: MentionSignal, claimed: set[str], section: str, file: Path) -> None:
    for key, terms in (("exact", signal.exact), ("ambiguous", signal.ambiguous)):
        for term in terms:
            folded = fold_term(term)
            if folded in claimed:
                raise ConfigError(f"Invalid {section}.{key} in {file}: the profile lists one of its terms twice")
            claimed.add(folded)


def _mention_signals(table: dict[str, object], section: str, file: Path) -> tuple[MentionSignal, ...]:
    tables = table.get("signal")
    if not isinstance(tables, list) or not tables or any(not isinstance(item, dict) for item in tables):
        raise ConfigError(f"Invalid {section}.signal in {file}: expected [[profile.signal]] tables")
    signals: list[MentionSignal] = []
    claimed: set[str] = set()
    sources: set[int] = set()
    for number, item in enumerate(cast(list[dict[str, object]], tables), 1):
        name = f"{section}.signal #{number}"
        signal = _mention_signal(item, name, file)
        if any(previous.name == signal.name for previous in signals):
            raise ConfigError(f"Invalid {name}.name in {file}: another signal of the profile has the same name")
        _claim_terms(signal, claimed, name, file)
        _claim_sources(signal, sources, name, file)
        signals.append(signal)
    return tuple(signals)


def _mention_profile(table: dict[str, object], section: str, file: Path) -> MentionProfile:
    _reject_unknown_keys(table, {"id", "title", "exclude", "signal"}, section, file)
    profile_id = table.get("id")
    if not isinstance(profile_id, str) or not _MENTION_PROFILE_ID.fullmatch(profile_id):
        raise ConfigError(f"Invalid {section}.id in {file}: expected lowercase letters, digits and '-'")
    title = table.get("title")
    if title is not None and not isinstance(title, str):
        raise ConfigError(f"Invalid {section}.title in {file}: expected a string")
    exclude = _peer_ids(table, "exclude", section, file)
    return MentionProfile(profile_id, title, _mention_signals(table, section, file), exclude)


def _reject_second_account(profiles: list[MentionProfile], file: Path) -> None:
    accounts = [
        f"profile #{number}.signal #{position}"
        for number, profile in enumerate(profiles, 1)
        for position, signal in enumerate(profile.signals, 1)
        if signal.account
    ]
    if len(accounts) > 1:
        raise ConfigError(f"Invalid {accounts[1]}.account in {file}: only one signal in the file can set it")


def _parse_mentions(data: dict[str, object], path: Path) -> MentionsConfig:
    section = _table(data, "mentions", path, required=False) or {}
    _reject_unknown_keys(section, {"profiles_file"}, "mentions", path)
    if "profiles_file" not in section:
        return MentionsConfig()
    file = path.parent / _non_empty_str(section, "profiles_file", "mentions", path, "")
    profiles: list[MentionProfile] = []
    for number, table in enumerate(_read_mention_profiles(file), 1):
        name = f"profile #{number}"
        profile = _mention_profile(table, name, file)
        if any(previous.id == profile.id for previous in profiles):
            raise ConfigError(f"Invalid {name}.id in {file}: another profile has the same id")
        profiles.append(profile)
    _reject_second_account(profiles, file)
    return MentionsConfig(tuple(profiles))


def load_config(path: Path | None = None) -> McpTelegramConfig:
    """Load and validate typed mcp-telegram operator configuration."""
    config_path = path or get_config_path()
    data = _read_config(config_path)
    _reject_unknown_keys(
        data,
        {
            "state",
            "freshness",
            "telemetry",
            "flood_wait",
            "telegram_rpc",
            "entity_profile",
            "scheduling",
            "response",
            "media",
            "mentions",
            "http",
            "logging",
        },
        "root",
        config_path,
    )
    return McpTelegramConfig(
        state=_parse_state(data, config_path),
        freshness=_parse_freshness(data, config_path),
        telemetry=_parse_telemetry(data, config_path),
        flood_wait=_parse_flood_wait(data, config_path),
        telegram_rpc=_parse_telegram_rpc(data, config_path),
        entity_profile=_parse_entity_profile(data, config_path),
        scheduling=_parse_scheduling(data, config_path),
        response=_parse_response(data, config_path),
        media=_parse_media(data, config_path),
        mentions=_parse_mentions(data, config_path),
        http=_parse_http(data, config_path),
        logging=_parse_logging(data, config_path),
    )
