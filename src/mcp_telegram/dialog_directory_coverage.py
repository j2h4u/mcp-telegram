"""Read-only coverage projection for the canonical dialog directory."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Literal, cast

DirectoryCoverageStatus = Literal["never", "in_progress", "stale", "complete"]
DirectoryDiagnostic = Literal["incomplete", "stale", "complete"]
_STALE_AFTER_SECONDS = 900


@dataclass(frozen=True, slots=True)
class DialogDirectoryCoverage:
    """The local directory receipt and identity-bundle coverage boundary."""

    status: DirectoryCoverageStatus
    publication_generation: int | None
    observation_started_at: int | None
    age_seconds: int | None
    refresh_status: str | None
    lookup_complete: bool
    lookup_fresh: bool
    reason: str | None = None

    def to_wire(self) -> dict[str, object]:
        return {
            "status": self.status,
            "publication_generation": self.publication_generation,
            "observation_started_at": self.observation_started_at,
            "age_seconds": self.age_seconds,
            "refresh_status": self.refresh_status,
            "reason": self.reason,
            "lookup_complete": self.lookup_complete,
            "lookup_fresh": self.lookup_fresh,
        }


def classify_directory_coverage(coverage: DialogDirectoryCoverage) -> DirectoryDiagnostic:
    """Classify retained directory evidence with the existing selector precedence."""
    if coverage.status in {"never", "in_progress"} or not coverage.lookup_complete:
        return "incomplete"
    if coverage.status == "stale" or not coverage.lookup_fresh:
        return "stale"
    return "complete"


def _int_or_none(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(cast(int | str, value))
    except TypeError, ValueError:
        return None


def _read_coverage_sources(
    conn: sqlite3.Connection,
) -> tuple[tuple[object, object] | None, tuple[object, object, object] | None]:
    publication = cast(
        tuple[object, object] | None,
        conn.execute(
            "SELECT generation, observation_started_at FROM dialog_directory_publication WHERE singleton=1"
        ).fetchone(),
    )
    state = cast(
        tuple[object, object, object] | None,
        conn.execute(
            "SELECT status, reason, observation_started_at FROM dialog_directory_state WHERE singleton=1"
        ).fetchone(),
    )
    return publication, state


def _read_identity_aggregate(
    conn: sqlite3.Connection,
) -> tuple[object, object, object, object] | None:
    return cast(
        tuple[object, object, object, object] | None,
        conn.execute(
            "WITH candidates AS (SELECT d.identity_complete, d.identity_observed_at, "
            "CASE WHEN d.name IS NULL AND d.username IS NULL "
            "AND json_extract(p.fields_json, '$.\"user.deleted\"') = 1 "
            "AND json_extract(p.coverage_json, '$.\"user.deleted\".state') = 'present' "
            "AND json_extract(p.coverage_json, '$.\"user.deleted\".authoritative') = 1 "
            "AND json_extract(p.provenance_json, '$.fields.\"user.deleted\".source') IN ('rpc','update') "
            "AND json_type(p.provenance_json, '$.fields.\"user.deleted\".order') = 'integer' "
            "AND NOT EXISTS (SELECT 1 FROM dialog_fact_observations f WHERE f.dialog_id=d.dialog_id "
            "AND f.field IN ('name','username') AND f.observation_order > "
            "json_extract(p.provenance_json, '$.fields.\"user.deleted\".order')) "
            "THEN json_extract(p.provenance_json, '$.fields.\"user.deleted\".observed_at') END AS deleted_at "
            "FROM dialogs d "
            "LEFT JOIN dialog_directory_publication pub ON pub.singleton=1 "
            "LEFT JOIN dialog_directory_state scope ON scope.singleton=1 AND scope.account_id=pub.account_id "
            "LEFT JOIN entity_profile_semantic_snapshots p ON p.owner_account_id=scope.account_id AND p.entity_id=d.dialog_id "
            "WHERE NOT EXISTS (SELECT 1 FROM dialog_listing_observations l "
            "JOIN dialog_directory_state s ON s.singleton=1 AND s.account_id=l.account_id "
            "WHERE l.dialog_id=d.dialog_id AND l.state='not_returned')) "
            "SELECT SUM(CASE WHEN identity_complete=1 OR deleted_at IS NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN COALESCE(identity_complete, 0) <> 1 "
            "AND deleted_at IS NULL THEN 1 ELSE 0 END), "
            "MIN(CASE WHEN identity_complete=1 THEN identity_observed_at END), "
            "MIN(CASE WHEN identity_complete=1 OR deleted_at IS NULL THEN identity_observed_at END) FROM candidates"
        ).fetchone(),
    )


def _lookup_coverage(
    identity_row: tuple[object, object, object, object] | None, published_started: int | None
) -> tuple[bool, bool]:
    candidate_count = _int_or_none(identity_row[0]) if identity_row is not None else 0
    unknown_count = (_int_or_none(identity_row[1]) or 0) if identity_row is not None else 0
    lookup_complete = unknown_count == 0
    min_identity_observed = _int_or_none(identity_row[3]) if identity_row is not None else None
    lookup_fresh = lookup_complete and (
        candidate_count == 0
        or (
            published_started is not None
            and min_identity_observed is not None
            and min_identity_observed >= published_started
        )
    )
    return lookup_complete, lookup_fresh


def _coverage_status(
    published_started: int | None,
    acquisition_started: int | None,
    refresh_status: str | None,
    current: int,
) -> tuple[DirectoryCoverageStatus, int | None]:
    if published_started is None:
        status: DirectoryCoverageStatus = (
            "in_progress"
            if acquisition_started is not None and refresh_status in {"pending", "in_progress", "incomplete"}
            else "never"
        )
        return status, None
    age_seconds = max(0, current - published_started)
    status = "stale" if age_seconds >= _STALE_AFTER_SECONDS else "complete"
    return status, age_seconds


def read_dialog_directory_coverage(
    conn: sqlite3.Connection,
    *,
    now: int | None = None,
) -> DialogDirectoryCoverage:
    """Read directory state without writing counters or refreshing Telegram facts.

    The identity query intentionally uses the canonical ``dialogs`` table only.
    Entity cache rows are not part of the directory boundary.
    """
    current = int(time.time()) if now is None else now
    sources = _read_coverage_sources(conn)
    publication, state = sources

    generation = _int_or_none(publication[0]) if publication is not None else None
    published_started = _int_or_none(publication[1]) if publication is not None else None
    refresh_status = str(state[0]) if state is not None and state[0] is not None else None
    reason = str(state[1]) if state is not None and state[1] is not None else None
    acquisition_started = _int_or_none(state[2]) if state is not None else None
    observation_started_at = published_started

    lookup_complete, lookup_fresh = _lookup_coverage(_read_identity_aggregate(conn), published_started)
    status, age_seconds = _coverage_status(published_started, acquisition_started, refresh_status, current)

    return DialogDirectoryCoverage(
        status=status,
        publication_generation=generation,
        observation_started_at=observation_started_at,
        age_seconds=age_seconds,
        refresh_status=refresh_status,
        lookup_complete=lookup_complete,
        lookup_fresh=lookup_fresh,
        reason=reason,
    )
