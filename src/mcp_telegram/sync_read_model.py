"""Canonical sync lifecycle, coverage, and freshness read model."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, cast

from .realtime_history_policy import RealtimeHistoryCoverage, realtime_history_coverage


class SyncReadModelContractError(ValueError):
    """Raised when canonical sync facts cannot be built or decoded safely."""


@dataclass(frozen=True, slots=True)
class AutomaticGroupFacts:
    enrollment_enabled: bool | None
    is_group: bool | None
    members: int | None
    created: int | None
    coverage_status: str | None
    retry_at: int | None


def automatic_group_status(
    facts: AutomaticGroupFacts, *, now: int, max_members: int | None, recent_days: int | None
) -> dict[str, object]:
    """Describe current local eligibility; a fresh Telegram total is not known here."""
    reason = _automatic_group_blocker(facts, now=now, max_members=max_members, recent_days=recent_days)
    result: dict[str, object] = {
        "eligibility": (
            "eligible_for_probe"
            if reason == "eligible"
            else "unknown"
            if reason in {"policy_unavailable", "dialog_metadata_unknown", "group_metadata_unknown"}
            else "blocked"
        ),
        "reason": reason,
        "fresh_telegram_total": "unknown",
    }
    if reason == "retry_wait" and facts.retry_at is not None:
        result["retry_at"] = facts.retry_at
    return result


def _automatic_group_blocker(
    facts: AutomaticGroupFacts, *, now: int, max_members: int | None, recent_days: int | None
) -> str:
    if facts.enrollment_enabled is True:
        return "already_enabled"
    if facts.enrollment_enabled is False:
        return "disabled"
    if max_members is None or recent_days is None:
        return "policy_unavailable"
    return _automatic_group_metadata_blocker(facts, now=now, max_members=max_members, recent_days=recent_days)


def _automatic_group_metadata_blocker(
    facts: AutomaticGroupFacts, *, now: int, max_members: int, recent_days: int
) -> str:
    if facts.is_group is None:
        return "dialog_metadata_unknown"
    if not facts.is_group:
        return "not_a_group"
    if facts.coverage_status in {"access_lost", "synced"}:
        return "access_lost" if facts.coverage_status == "access_lost" else "already_synced"
    return _automatic_group_limits_blocker(facts, now=now, max_members=max_members, recent_days=recent_days)


def _automatic_group_limits_blocker(facts: AutomaticGroupFacts, *, now: int, max_members: int, recent_days: int) -> str:
    if facts.members is None or facts.created is None:
        return "group_metadata_unknown"
    if not 1 <= facts.members <= max_members:
        return "member_limit"
    if facts.created < now - recent_days * 86400:
        return "outside_recent_window"
    if facts.retry_at is not None and facts.retry_at > now:
        return "retry_wait"
    return "eligible"


def decode_latest_retained_message(value: object) -> dict[str, int] | None:
    """Validate the daemon's optional retained message identity and source time."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"message_id", "sent_at"}:
        raise SyncReadModelContractError("latest_retained_message must be null or a message identity")
    message_id, sent_at = value["message_id"], value["sent_at"]
    if type(message_id) is not int or message_id <= 0 or type(sent_at) is not int or sent_at < 0:
        raise SyncReadModelContractError("latest_retained_message has invalid message_id or sent_at")
    return {"message_id": message_id, "sent_at": sent_at}


@dataclass(frozen=True, slots=True)
class LocalHistoryCoverage:
    """History evidence is independent of retained rows and current access."""

    state: Literal["complete_as_of", "partial", "unknown"]
    observation_horizon_at: int | None
    # Start of a gap-free recent window; None with a horizon means the whole history.
    verified_from_at: int | None = None

    def _start_covered(self, since_utc: int | None) -> bool:
        return self.verified_from_at is None or (since_utc is not None and since_utc >= self.verified_from_at)

    def interval_coverage(
        self, since_utc: int | None, until_utc: int | None
    ) -> Literal["covered_as_of_horizon", "beyond_horizon", "unknown"]:
        if self.observation_horizon_at is None or not self._start_covered(since_utc):
            return "unknown"
        if until_utc is None or until_utc > self.observation_horizon_at:
            return "beyond_horizon"
        return "covered_as_of_horizon"

    def selection_state(
        self,
        *,
        present: bool,
        attribution_complete: bool = True,
        since_utc: int | None = None,
        until_utc: int | None = None,
        paginated: bool = False,
    ) -> Literal["present", "known_empty", "unknown"]:
        if present:
            return "present"
        covered = self.interval_coverage(since_utc, until_utc) == "covered_as_of_horizon"
        return "known_empty" if covered and attribution_complete and not paginated else "unknown"


def local_history_coverage(
    status: str | None, last_synced_at: int | None, history_depth_complete: bool
) -> LocalHistoryCoverage:
    """Only a completed full-history sync establishes an observation horizon."""
    if history_depth_complete and last_synced_at is not None:
        return LocalHistoryCoverage("complete_as_of", last_synced_at)
    return LocalHistoryCoverage("unknown" if status in {None, "not_synced"} else "partial", None)


class InvalidDmDeletionCheckpointError(SyncReadModelContractError):
    """Persisted DM deletion checkpoint metadata is invalid."""


DM_DELETION_POLICY_VERSION = 1
DM_DELETION_SUSPENSION_REASONS = frozenset({"legacy_generation_review", "interrupted", "account_throttle"})
DM_DELETION_RECONCILIATION_STATE_KEY = "delta_dm_gap_scan_state"
_DM_DELETION_LEGACY_FIELDS = frozenset({"status", "generation", "scan_started_at", "dialog_id_cursor", "next_run_at"})
_DM_DELETION_CURRENT_FIELDS = _DM_DELETION_LEGACY_FIELDS | frozenset(
    {"message_cursor", "policy_version", "reason", "state_changed_at"}
)


@dataclass(frozen=True, slots=True)
class DmDeletionCheckpoint:
    """Canonical persisted cursor and lifecycle state for DM deletion checks."""

    status: str
    generation: int
    scan_started_at: int
    dialog_id_cursor: int | None
    message_cursor: int
    next_run_at: int
    policy_version: int | None = None
    reason: str | None = None
    state_changed_at: int | None = None


def _checkpoint_int(value: object, name: str, *, positive: bool = False) -> int:
    minimum = 1 if positive else 0
    if type(value) is not int or value < minimum:
        raise InvalidDmDeletionCheckpointError(f"DM deletion checkpoint {name} is invalid")
    return value


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidDmDeletionCheckpointError("DM deletion checkpoint contains duplicate fields")
        result[key] = value
    return result


def _validate_dm_deletion_checkpoint(state: DmDeletionCheckpoint, *, legacy: bool) -> None:
    if state.status not in {"running", "idle", "verifying", "suspended"}:
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint status is invalid")
    _validate_dm_checkpoint_cursors(state)
    _validate_dm_checkpoint_lifecycle(state, legacy=legacy)


def _validate_dm_checkpoint_cursors(state: DmDeletionCheckpoint) -> None:
    _checkpoint_int(state.generation, "generation", positive=True)
    _checkpoint_int(state.scan_started_at, "scan start time")
    _checkpoint_int(state.message_cursor, "message cursor")
    _checkpoint_int(state.next_run_at, "next run time")
    if state.dialog_id_cursor is not None:
        _checkpoint_int(state.dialog_id_cursor, "dialog cursor", positive=True)
    if state.message_cursor > 0 and state.dialog_id_cursor is None:
        raise InvalidDmDeletionCheckpointError("DM deletion message cursor has no dialog cursor")
    if state.status == "idle" and (state.dialog_id_cursor is not None or state.message_cursor != 0):
        raise InvalidDmDeletionCheckpointError("idle DM deletion checkpoint contains pending progress")


def _validate_dm_checkpoint_lifecycle(state: DmDeletionCheckpoint, *, legacy: bool) -> None:
    if state.status in {"running", "verifying"} and state.next_run_at != 0:
        raise InvalidDmDeletionCheckpointError("active DM deletion checkpoint has an invalid run time")
    if state.status in {"running", "verifying", "idle"} and state.reason is not None:
        raise InvalidDmDeletionCheckpointError("runnable DM deletion checkpoint has a suspension reason")
    _validate_dm_checkpoint_reason(state)
    if state.status == "verifying" and legacy:
        raise InvalidDmDeletionCheckpointError("legacy DM deletion checkpoint cannot be verifying")
    if not legacy and state.state_changed_at is None:
        raise InvalidDmDeletionCheckpointError("current DM deletion checkpoint has no change time")
    if state.state_changed_at is not None:
        _checkpoint_int(state.state_changed_at, "change time")


def _validate_dm_checkpoint_reason(state: DmDeletionCheckpoint) -> None:
    if state.reason is not None and (
        not isinstance(state.reason, str) or state.reason not in DM_DELETION_SUSPENSION_REASONS
    ):
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint reason is invalid")
    if state.status == "suspended" and state.reason not in DM_DELETION_SUSPENSION_REASONS:
        raise InvalidDmDeletionCheckpointError("suspended DM deletion checkpoint has an invalid reason")


def _validate_dm_checkpoint_fields(value: dict[str, object]) -> bool:
    legacy = "policy_version" not in value
    if legacy:
        _validate_legacy_dm_checkpoint_fields(value)
    else:
        _validate_current_dm_checkpoint_fields(value)
    return legacy


def _validate_legacy_dm_checkpoint_fields(value: dict[str, object]) -> None:
    if not isinstance(value.get("status"), str) or value["status"] not in {"running", "idle"}:
        raise InvalidDmDeletionCheckpointError("unsupported legacy DM deletion checkpoint status")
    if "message_cursor" in value and "message_offset" in value:
        raise InvalidDmDeletionCheckpointError("legacy DM deletion checkpoint has conflicting cursors")
    allowed_fields = _DM_DELETION_LEGACY_FIELDS | {"message_cursor", "message_offset"}
    _validate_dm_checkpoint_keys(value, allowed_fields, _DM_DELETION_LEGACY_FIELDS)


def _validate_current_dm_checkpoint_fields(value: dict[str, object]) -> None:
    if type(value["policy_version"]) is not int or value["policy_version"] != DM_DELETION_POLICY_VERSION:
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint policy version is unsupported")
    _validate_dm_checkpoint_keys(value, _DM_DELETION_CURRENT_FIELDS, _DM_DELETION_CURRENT_FIELDS)


def _validate_dm_checkpoint_keys(
    value: dict[str, object], allowed_fields: frozenset[str], required_fields: frozenset[str]
) -> None:
    if set(value) - allowed_fields:
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint contains unsupported fields")
    if not value.keys() >= required_fields:
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint is missing required fields")


def _build_dm_checkpoint(value: dict[str, object], *, legacy: bool) -> DmDeletionCheckpoint:
    raw_dialog_cursor = value["dialog_id_cursor"]
    dialog_cursor = (
        None if raw_dialog_cursor is None else _checkpoint_int(raw_dialog_cursor, "dialog cursor", positive=True)
    )
    raw_reason = value.get("reason")
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint reason is invalid")
    raw_changed_at = value.get("state_changed_at")
    state = DmDeletionCheckpoint(
        status=value["status"] if isinstance(value["status"], str) else "",
        generation=_checkpoint_int(value["generation"], "generation", positive=True),
        scan_started_at=_checkpoint_int(value["scan_started_at"], "scan start time"),
        dialog_id_cursor=dialog_cursor,
        message_cursor=_checkpoint_int(value.get("message_cursor", value.get("message_offset", 0)), "message cursor"),
        next_run_at=_checkpoint_int(value["next_run_at"], "next run time"),
        policy_version=None if legacy else DM_DELETION_POLICY_VERSION,
        reason=raw_reason,
        state_changed_at=(None if raw_changed_at is None else _checkpoint_int(raw_changed_at, "change time")),
    )
    _validate_dm_deletion_checkpoint(state, legacy=legacy)
    return state


def decode_dm_deletion_checkpoint(row: tuple[object, ...] | None) -> DmDeletionCheckpoint | None:
    """Decode a present database row strictly; only a missing row is absent."""
    if row is None:
        return None
    if len(row) != 1 or type(row[0]) is not str or not row[0].strip():
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint payload is empty or invalid")
    try:
        value = cast(object, json.loads(row[0], object_pairs_hook=_unique_json_object))
    except ValueError, RecursionError:
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint JSON is invalid") from None
    if not isinstance(value, dict):
        raise InvalidDmDeletionCheckpointError("DM deletion checkpoint must be a JSON object")
    legacy = _validate_dm_checkpoint_fields(value)
    return _build_dm_checkpoint(value, legacy=legacy)


def encode_dm_deletion_checkpoint(state: DmDeletionCheckpoint) -> str:
    """Serialize only a valid current-format checkpoint."""
    if type(state.policy_version) is not int or state.policy_version != DM_DELETION_POLICY_VERSION:
        raise InvalidDmDeletionCheckpointError("cannot write a legacy DM deletion checkpoint")
    _validate_dm_deletion_checkpoint(state, legacy=False)
    return json.dumps(
        {
            "status": state.status,
            "generation": state.generation,
            "scan_started_at": state.scan_started_at,
            "dialog_id_cursor": state.dialog_id_cursor,
            "message_cursor": state.message_cursor,
            "next_run_at": state.next_run_at,
            "policy_version": state.policy_version,
            "reason": state.reason,
            "state_changed_at": state.state_changed_at,
        },
        sort_keys=True,
    )


def dm_deletion_reconciliation_is_blocked(state: DmDeletionCheckpoint | None) -> bool:
    """Return whether canonical persisted state must appear paused/unsafe."""
    return state is not None and (
        state.status in {"verifying", "suspended"} or (state.status == "running" and state.policy_version is None)
    )


class SyncStatus(StrEnum):
    NOT_SYNCED = "not_synced"
    SYNCING = "syncing"
    SYNCED = "synced"
    OWN_ONLY = "own_only"
    FRAGMENT = "fragment"
    ACCESS_LOST = "access_lost"


class RealtimeHistory(StrEnum):
    FULL = "full"
    OWN_ONLY = "own_only"
    NONE = "none"


class HistoryScope(StrEnum):
    FULL = "full"
    OWN_ONLY = "own_only"
    FRAGMENT = "fragment"
    ACCESS_LOST = "access_lost"
    NONE = "none"


class HistoryDepthState(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NONE = "none"


class HistorySyncState(StrEnum):
    COMPLETE_AS_OF_LAST_SYNC = "complete_as_of_last_sync"
    SYNCING = "syncing"
    OWN_MESSAGES_ONLY = "own_messages_only"
    FRAGMENT_ONLY = "fragment_only"
    ACCESS_LOST_ARCHIVE = "access_lost_archive"
    NOT_SYNCED = "not_synced"


class CoverageState(StrEnum):
    TELEGRAM_TOTAL_UNKNOWN = "telegram_total_unknown"
    TELEGRAM_TOTAL_INVALID = "telegram_total_invalid"
    TELEGRAM_TOTAL_NOT_COMPARABLE = "telegram_total_not_comparable"
    TELEGRAM_TOTAL_COMPARABLE = "telegram_total_comparable"


@dataclass(frozen=True, slots=True)
class _StatusProfile:
    history_scope: HistoryScope
    history_depth_state: HistoryDepthState
    history_sync_state: HistorySyncState
    advisory: str


_STATUS_PROFILES: Mapping[SyncStatus, _StatusProfile] = MappingProxyType(
    {
        SyncStatus.SYNCED: _StatusProfile(
            HistoryScope.FULL,
            HistoryDepthState.COMPLETE,
            HistorySyncState.COMPLETE_AS_OF_LAST_SYNC,
            "Completed history is recorded as of last_synced_at; local_knowledge_at is the latest local observation.",
        ),
        SyncStatus.SYNCING: _StatusProfile(
            HistoryScope.FULL,
            HistoryDepthState.PARTIAL,
            HistorySyncState.SYNCING,
            "History sync state is represented by history_sync_state.",
        ),
        SyncStatus.OWN_ONLY: _StatusProfile(
            HistoryScope.OWN_ONLY,
            HistoryDepthState.PARTIAL,
            HistorySyncState.OWN_MESSAGES_ONLY,
            "Own-message acquisition does not establish full-history coverage; all retained rows remain readable.",
        ),
        SyncStatus.FRAGMENT: _StatusProfile(
            HistoryScope.FRAGMENT,
            HistoryDepthState.PARTIAL,
            HistorySyncState.FRAGMENT_ONLY,
            "History sync state is represented by history_sync_state.",
        ),
        SyncStatus.ACCESS_LOST: _StatusProfile(
            HistoryScope.ACCESS_LOST,
            HistoryDepthState.PARTIAL,
            HistorySyncState.ACCESS_LOST_ARCHIVE,
            "This dialog is an access-lost local archive, not a current live mirror.",
        ),
        SyncStatus.NOT_SYNCED: _StatusProfile(
            HistoryScope.NONE,
            HistoryDepthState.NONE,
            HistorySyncState.NOT_SYNCED,
            "No full-history completion is recorded; retained local rows remain readable regardless of enrollment.",
        ),
    }
)
_REALTIME_HISTORY_WIRE = {
    RealtimeHistoryCoverage.FULL_HISTORY: RealtimeHistory.FULL,
    RealtimeHistoryCoverage.OWN_OUTGOING: RealtimeHistory.OWN_ONLY,
    RealtimeHistoryCoverage.RETAINED: RealtimeHistory.NONE,
    RealtimeHistoryCoverage.NO_REALTIME_HISTORY: RealtimeHistory.NONE,
}


@dataclass(frozen=True, slots=True)
class SyncReadModel:
    """Complete canonical facts shared by sync-status and dialog-list reads."""

    sync_status: SyncStatus
    enrollment_enabled: bool | None
    last_synced_at: int | None
    last_event_at: int | None
    last_delta_checked_at: int | None
    saved_message_count: int
    total_messages: int | None
    synced: bool
    is_syncing: bool
    realtime_history: RealtimeHistory
    history_scope: HistoryScope
    history_depth_state: HistoryDepthState
    history_sync_state: HistorySyncState
    history_complete_at: int | None
    sync_coverage_pct: int | None
    coverage_state: CoverageState
    local_knowledge_at: int | None
    local_knowledge_age_seconds: int | None
    observed_at: int
    action: str

    def to_wire(self) -> dict[str, object]:
        """Serialize the complete canonical daemon-to-delivery contract."""
        return {
            "enrollment_enabled": self.enrollment_enabled,
            "last_synced_at": self.last_synced_at,
            "last_event_at": self.last_event_at,
            "last_delta_checked_at": self.last_delta_checked_at,
            "saved_message_count": self.saved_message_count,
            "total_messages": self.total_messages,
            "is_syncing": self.is_syncing,
            "realtime_history": self.realtime_history.value,
            "history_scope": self.history_scope.value,
            "history_depth_state": self.history_depth_state.value,
            "history_sync_state": self.history_sync_state.value,
            "history_complete_at": self.history_complete_at,
            "sync_coverage_pct": self.sync_coverage_pct,
            "coverage_state": self.coverage_state.value,
            "local_knowledge_at": self.local_knowledge_at,
            "local_knowledge_age_seconds": self.local_knowledge_age_seconds,
            "observed_at": self.observed_at,
            "action": self.action,
        }


def compute_sync_coverage(total_messages: int | None, local_count: int) -> int | None:
    """Return the diagnostic local-to-Telegram percentage when comparable."""
    if total_messages is None or total_messages < 0 or local_count > total_messages:
        return None
    if total_messages == 0:
        return 100
    return round(local_count / total_messages * 100)


def _status(value: str | None) -> SyncStatus:
    if value is None:
        return SyncStatus.NOT_SYNCED
    if not isinstance(value, str):
        raise SyncReadModelContractError(f"persisted_status must be a string or null, got {type(value).__name__}")
    try:
        return SyncStatus(value)
    except ValueError as exc:
        raise SyncReadModelContractError(f"unsupported persisted sync status: {value!r}") from exc


def history_sync_state(value: str | None) -> str:
    """Project the persisted history job state into the public history vocabulary."""
    if value in {"pending", "failed"}:
        return value
    try:
        return _STATUS_PROFILES[_status(value)].history_sync_state.value
    except SyncReadModelContractError:
        return "unknown"


def _strict_optional_int(name: str, value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SyncReadModelContractError(f"{name} must be an integer or null, got {type(value).__name__}")
    return value


def _strict_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SyncReadModelContractError(f"{name} must be an integer, got {type(value).__name__}")
    return value


def _strict_optional_bool(name: str, value: object) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise SyncReadModelContractError(f"{name} must be a boolean or null, got {type(value).__name__}")


def _coverage_state(total_messages: int | None, saved_message_count: int) -> CoverageState:
    if total_messages is None:
        return CoverageState.TELEGRAM_TOTAL_UNKNOWN
    if total_messages < 0:
        return CoverageState.TELEGRAM_TOTAL_INVALID
    if saved_message_count > total_messages:
        return CoverageState.TELEGRAM_TOTAL_NOT_COMPARABLE
    return CoverageState.TELEGRAM_TOTAL_COMPARABLE


def _realtime_history(status: SyncStatus, enrollment_enabled: bool | None) -> RealtimeHistory:
    coverage = realtime_history_coverage(status.value, enrollment_enabled is True)
    return _REALTIME_HISTORY_WIRE[coverage]


def _coverage_advisory(total_messages: int | None, saved_message_count: int) -> str:
    if total_messages is None:
        return "Coverage is unknown without Telegram total_messages."
    if saved_message_count > total_messages:
        return "Local message_count exceeds Telegram total_messages, so coverage is not comparable."
    if total_messages == 0:
        return "A stored zero Telegram total does not establish an observed-empty history selection."
    return "Treat sync_coverage_pct as an approximate local-vs-Telegram ratio."


def _action(
    profile: _StatusProfile,
    total_messages: int | None,
    saved_message_count: int,
    coverage_state: CoverageState,
) -> str:
    parts = [
        profile.advisory,
        "sync_progress is a message_id offset, not a count.",
        _coverage_advisory(total_messages, saved_message_count),
    ]
    if coverage_state is CoverageState.TELEGRAM_TOTAL_NOT_COMPARABLE:
        parts.append("Stored Telegram total_messages is suspect; percentage coverage is diagnostic-only.")
    return " ".join(parts)


def _validate_freshness_timestamps(
    observed_at: int,
    last_synced_at: int | None,
    last_event_at: int | None,
    last_delta_checked_at: int | None,
) -> None:
    if observed_at < 0:
        raise SyncReadModelContractError("now must be non-negative")
    for name, value in (
        ("last_synced_at", last_synced_at),
        ("last_event_at", last_event_at),
        ("last_delta_checked_at", last_delta_checked_at),
    ):
        if value is None:
            continue
        if value < 0:
            raise SyncReadModelContractError(f"{name} must be non-negative or null")
        if value > observed_at:
            raise SyncReadModelContractError(f"{name} cannot be later than observed_at")


def build_sync_read_model(  # noqa: PLR0913
    *,
    persisted_status: str | None,
    history_depth_complete: bool,
    enrollment_enabled: bool | None,
    last_synced_at: int | None,
    last_event_at: int | None,
    last_delta_checked_at: int | None,
    saved_message_count: int,
    total_messages: int | None,
    now: int,
) -> SyncReadModel:
    """Build canonical facts from persisted coverage, enrollment, and counts."""
    status = _status(persisted_status)
    enrollment = _strict_optional_bool("enrollment_enabled", enrollment_enabled)
    last_synced = _strict_optional_int("last_synced_at", last_synced_at)
    last_event = _strict_optional_int("last_event_at", last_event_at)
    last_delta = _strict_optional_int("last_delta_checked_at", last_delta_checked_at)
    saved_count = _strict_int("saved_message_count", saved_message_count)
    telegram_total = _strict_optional_int("total_messages", total_messages)
    timestamp = _strict_int("now", now)
    if saved_count < 0:
        raise SyncReadModelContractError("saved_message_count must be non-negative")
    _validate_freshness_timestamps(timestamp, last_synced, last_event, last_delta)

    local_knowledge_at = max(
        (value for value in (last_synced, last_event, last_delta) if value is not None),
        default=None,
    )
    profile = _STATUS_PROFILES[status]
    if status is SyncStatus.NOT_SYNCED and history_depth_complete:
        profile = _StatusProfile(
            HistoryScope.FULL,
            HistoryDepthState.COMPLETE,
            profile.history_sync_state,
            "Previously completed history remains available as of history_complete_at; acquisition is not active.",
        )
    coverage_state = _coverage_state(telegram_total, saved_count)
    return SyncReadModel(
        sync_status=status,
        enrollment_enabled=enrollment,
        last_synced_at=last_synced,
        last_event_at=last_event,
        last_delta_checked_at=last_delta,
        saved_message_count=saved_count,
        total_messages=telegram_total,
        synced=status is SyncStatus.SYNCED,
        is_syncing=status is SyncStatus.SYNCING,
        realtime_history=_realtime_history(status, enrollment),
        history_scope=profile.history_scope,
        history_depth_state=(
            HistoryDepthState.COMPLETE
            if history_depth_complete
            else (HistoryDepthState.PARTIAL if status is SyncStatus.SYNCED else profile.history_depth_state)
        ),
        history_sync_state=profile.history_sync_state,
        history_complete_at=last_synced if history_depth_complete else None,
        sync_coverage_pct=compute_sync_coverage(telegram_total, saved_count),
        coverage_state=coverage_state,
        local_knowledge_at=local_knowledge_at,
        local_knowledge_age_seconds=(None if local_knowledge_at is None else timestamp - local_knowledge_at),
        observed_at=timestamp,
        action=_action(profile, telegram_total, saved_count, coverage_state),
    )


def _required(data: Mapping[str, object], name: str) -> object:
    if name not in data:
        raise SyncReadModelContractError(f"missing canonical sync field: {name}")
    return data[name]


def _enum_field[T: StrEnum](data: Mapping[str, object], name: str, enum_type: type[T]) -> T:
    value = _required(data, name)
    if not isinstance(value, str):
        raise SyncReadModelContractError(f"{name} must be a string, got {type(value).__name__}")
    try:
        return enum_type(value)
    except ValueError as exc:
        raise SyncReadModelContractError(f"unsupported {name}: {value!r}") from exc


def _bool_field(data: Mapping[str, object], name: str) -> bool:
    value = _required(data, name)
    if not isinstance(value, bool):
        raise SyncReadModelContractError(f"{name} must be a boolean, got {type(value).__name__}")
    return value


def _string_field(data: Mapping[str, object], name: str) -> str:
    value = _required(data, name)
    if not isinstance(value, str):
        raise SyncReadModelContractError(f"{name} must be a string, got {type(value).__name__}")
    return value


def _optional_bool_field(data: Mapping[str, object], name: str) -> bool | None:
    return _strict_optional_bool(name, _required(data, name))


def _int_field(data: Mapping[str, object], name: str) -> int:
    return _strict_int(name, _required(data, name))


def _optional_int_field(data: Mapping[str, object], name: str) -> int | None:
    return _strict_optional_int(name, _required(data, name))


def _validate_decoded(model: SyncReadModel) -> None:
    expected = build_sync_read_model(
        persisted_status=model.sync_status.value,
        history_depth_complete=model.history_depth_state is HistoryDepthState.COMPLETE,
        enrollment_enabled=model.enrollment_enabled,
        last_synced_at=model.last_synced_at,
        last_event_at=model.last_event_at,
        last_delta_checked_at=model.last_delta_checked_at,
        saved_message_count=model.saved_message_count,
        total_messages=model.total_messages,
        now=model.observed_at,
    )
    expected_wire = expected.to_wire()
    model_wire = model.to_wire()
    for name, expected_value in expected_wire.items():
        if model_wire[name] != expected_value:
            raise SyncReadModelContractError(f"inconsistent canonical sync field: {name}")


def decode_sync_read_model(data: Mapping[str, object]) -> SyncReadModel:
    """Strictly decode canonical daemon facts without fabricating defaults."""
    if "sync_status" in data or "synced" in data:
        raise SyncReadModelContractError("obsolete sync status fields are not supported")
    history_state = _enum_field(data, "history_sync_state", HistorySyncState)
    status = next(status for status, profile in _STATUS_PROFILES.items() if profile.history_sync_state is history_state)
    model = SyncReadModel(
        sync_status=status,
        enrollment_enabled=_optional_bool_field(data, "enrollment_enabled"),
        last_synced_at=_optional_int_field(data, "last_synced_at"),
        last_event_at=_optional_int_field(data, "last_event_at"),
        last_delta_checked_at=_optional_int_field(data, "last_delta_checked_at"),
        saved_message_count=_int_field(data, "saved_message_count"),
        total_messages=_optional_int_field(data, "total_messages"),
        synced=status is SyncStatus.SYNCED,
        is_syncing=_bool_field(data, "is_syncing"),
        realtime_history=_enum_field(data, "realtime_history", RealtimeHistory),
        history_scope=_enum_field(data, "history_scope", HistoryScope),
        history_depth_state=_enum_field(data, "history_depth_state", HistoryDepthState),
        history_sync_state=history_state,
        history_complete_at=_optional_int_field(data, "history_complete_at"),
        sync_coverage_pct=_optional_int_field(data, "sync_coverage_pct"),
        coverage_state=_enum_field(data, "coverage_state", CoverageState),
        local_knowledge_at=_optional_int_field(data, "local_knowledge_at"),
        local_knowledge_age_seconds=_optional_int_field(data, "local_knowledge_age_seconds"),
        observed_at=_int_field(data, "observed_at"),
        action=_string_field(data, "action"),
    )
    _validate_decoded(model)
    return model
