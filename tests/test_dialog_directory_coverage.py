"""Coverage must describe canonical acquisition time, never completion time."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mcp_telegram.dialog_directory_coverage import (
    DialogDirectoryCoverage,
    classify_directory_coverage,
    read_dialog_directory_coverage,
)
from mcp_telegram.sync_db import ensure_sync_schema


@pytest.mark.parametrize(
    ("status", "complete", "fresh", "expected"),
    [
        ("never", True, True, "incomplete"),
        ("in_progress", True, True, "incomplete"),
        ("stale", False, False, "incomplete"),
        ("stale", True, True, "stale"),
        ("complete", True, False, "stale"),
        ("complete", True, True, "complete"),
    ],
)
def test_directory_diagnostic_keeps_publication_and_identity_precedence(
    status: str, complete: bool, fresh: bool, expected: str
) -> None:
    from typing import cast

    from mcp_telegram.dialog_directory_coverage import DirectoryCoverageStatus

    coverage = DialogDirectoryCoverage(cast(DirectoryCoverageStatus, status), 1, 100, 10, "incomplete", complete, fresh)
    assert classify_directory_coverage(coverage) == expected


def test_coverage_schema_fault_propagates(tmp_path: Path) -> None:
    path = tmp_path / "not-migrated.db"
    conn = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            read_dialog_directory_coverage(conn)
    finally:
        conn.close()


def test_coverage_state_column_fault_propagates() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE dialog_directory_publication ("
            "singleton INTEGER PRIMARY KEY, generation INTEGER, observation_started_at INTEGER)"
        )
        conn.execute(
            "CREATE TABLE dialog_directory_state ("
            "singleton INTEGER PRIMARY KEY, status TEXT, observation_started_at INTEGER)"
        )
        with pytest.raises(sqlite3.OperationalError, match="no such column: reason"):
            read_dialog_directory_coverage(conn)
    finally:
        conn.close()


def test_coverage_identity_column_fault_propagates() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE dialog_directory_publication ("
            "singleton INTEGER PRIMARY KEY, generation INTEGER, observation_started_at INTEGER)"
        )
        conn.execute(
            "CREATE TABLE dialog_directory_state ("
            "singleton INTEGER PRIMARY KEY, status TEXT, reason TEXT, observation_started_at INTEGER)"
        )
        conn.execute("CREATE TABLE dialogs (dialog_id INTEGER, identity_complete INTEGER, name TEXT, username TEXT)")
        conn.execute("CREATE TABLE dialog_listing_observations (dialog_id INTEGER, account_id INTEGER, state TEXT)")
        conn.execute("ALTER TABLE dialog_directory_state ADD COLUMN account_id INTEGER")
        conn.execute("ALTER TABLE dialog_directory_publication ADD COLUMN account_id INTEGER")
        conn.execute("CREATE TABLE dialog_fact_observations (dialog_id INTEGER, field TEXT, observation_order INTEGER)")
        conn.execute(
            "CREATE TABLE entity_profile_semantic_snapshots (owner_account_id INTEGER, entity_id INTEGER, fields_json TEXT, coverage_json TEXT, provenance_json TEXT)"
        )
        with pytest.raises(sqlite3.OperationalError, match="no such column: d.identity_observed_at"):
            read_dialog_directory_coverage(conn)
    finally:
        conn.close()


def test_published_directory_age_uses_acquisition_start_at_exact_stale_boundary(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE dialog_directory_publication SET generation=3,observation_started_at=100,observation_completed_at=?",
            (9000,),
        )
        conn.execute(
            "INSERT INTO dialogs(dialog_id,type,identity_complete,identity_observed_at) VALUES (1,'user',1,100)"
        )
        assert read_dialog_directory_coverage(conn, now=999).to_wire()["status"] == "complete"
        assert read_dialog_directory_coverage(conn, now=999).to_wire()["age_seconds"] == 899
        assert read_dialog_directory_coverage(conn, now=1_000).to_wire()["status"] == "stale"
        assert read_dialog_directory_coverage(conn, now=1_001).to_wire()["age_seconds"] == 901
    finally:
        conn.close()


def test_unpublished_or_missing_start_never_claims_coverage(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE dialog_directory_state SET status='in_progress',observation_started_at=100")
        coverage = read_dialog_directory_coverage(conn, now=10_000)
        assert (coverage.status, coverage.age_seconds, coverage.observation_started_at) == ("in_progress", None, None)
        conn.execute("UPDATE dialog_directory_publication SET generation=1,observation_completed_at=200")
        coverage = read_dialog_directory_coverage(conn, now=10_000)
        assert (coverage.status, coverage.age_seconds, coverage.observation_started_at) == ("in_progress", None, None)
        conn.execute("UPDATE dialog_directory_state SET status='invalid'")
        assert read_dialog_directory_coverage(conn, now=10_000).status == "never"
    finally:
        conn.close()


def test_lookup_coverage_uses_only_visible_published_candidates_and_exposes_reason(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE dialog_directory_publication SET generation=3,observation_started_at=100,observation_completed_at=200"
        )
        conn.execute("UPDATE dialog_directory_state SET status='incomplete',reason='ordinary:TimeoutError'")
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,type,identity_complete,identity_observed_at) VALUES (?,?,?,?)",
            [(1, "user", 1, 100), (2, "user", 0, None), (3, "unknown", 0, None)],
        )
        conn.execute("UPDATE dialog_directory_state SET account_id=10")
        conn.executemany(
            "INSERT INTO dialog_listing_observations VALUES (10,?,'not_returned','completed_directory',100,3)",
            [(2,), (3,)],
        )
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (2,'access_lost')")
        coverage = read_dialog_directory_coverage(conn, now=200)
        assert coverage.lookup_complete is True
        assert coverage.lookup_fresh is True
        assert coverage.to_wire()["reason"] == "ordinary:TimeoutError"
    finally:
        conn.close()


def test_deleted_identity_requires_authoritative_account_scoped_evidence(tmp_path: Path) -> None:
    import json

    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE dialog_directory_publication SET account_id=10,generation=1,observation_started_at=100")
        conn.execute("UPDATE dialog_directory_state SET account_id=10")
        conn.execute("INSERT INTO dialogs(dialog_id,type,identity_complete) VALUES (1,'user',0)")
        conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (1,'user',1)")
        conn.execute(
            "INSERT INTO entity_profile_semantic_snapshots(owner_account_id,entity_id,normalization_version,fields_json,coverage_json,provenance_json,source) VALUES (?,?,?,?,?,?,?)",
            (
                10,
                1,
                "current",
                json.dumps({"user.deleted": True}),
                json.dumps({"user.deleted": {"state": "present", "authoritative": True}}),
                json.dumps({"fields": {"user.deleted": {"source": "update", "observed_at": 99, "order": 10}}}),
                "update",
            ),
        )
        old = read_dialog_directory_coverage(conn, now=101)
        assert old.lookup_complete and old.lookup_fresh
        conn.execute(
            "UPDATE entity_profile_semantic_snapshots SET provenance_json=?",
            (json.dumps({"fields": {"user.deleted": {"source": "update", "observed_at": 100, "order": 10}}}),),
        )
        coverage = read_dialog_directory_coverage(conn, now=101)
        assert coverage.lookup_complete and coverage.lookup_fresh
        conn.execute("INSERT INTO dialog_fact_observations(dialog_id,field,observation_order) VALUES (1,'name',11)")
        assert read_dialog_directory_coverage(conn, now=101).lookup_complete
        conn.execute("DELETE FROM dialog_fact_observations WHERE dialog_id=1")
        conn.execute("UPDATE dialogs SET name='Newer name' WHERE dialog_id=1")
        assert not read_dialog_directory_coverage(conn, now=101).lookup_complete
        conn.execute("UPDATE dialogs SET name=NULL WHERE dialog_id=1")
        conn.execute(
            "UPDATE entity_profile_semantic_snapshots SET fields_json=?", (json.dumps({"user.deleted": False}),)
        )
        assert not read_dialog_directory_coverage(conn, now=101).lookup_complete
        conn.execute(
            "UPDATE entity_profile_semantic_snapshots SET fields_json=?", (json.dumps({"user.deleted": True}),)
        )
        conn.execute("UPDATE dialog_directory_publication SET account_id=11")
        assert not read_dialog_directory_coverage(conn, now=101).lookup_complete
    finally:
        conn.close()


def test_lookup_freshness_handles_missing_observations_and_empty_directory(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE dialog_directory_publication SET observation_started_at=100")
        assert read_dialog_directory_coverage(conn, now=100).lookup_fresh
        conn.execute("INSERT INTO dialogs(dialog_id,identity_complete,identity_observed_at) VALUES (1,1,NULL)")
        assert not read_dialog_directory_coverage(conn, now=100).lookup_fresh
        conn.execute("INSERT INTO dialogs(dialog_id,identity_complete,identity_observed_at) VALUES (2,1,100)")
        assert read_dialog_directory_coverage(conn, now=100).lookup_fresh
        conn.execute("UPDATE dialogs SET identity_complete=0 WHERE dialog_id=1")
        coverage = read_dialog_directory_coverage(conn, now=100)
        assert not coverage.lookup_complete and not coverage.lookup_fresh
