"""Retained unchanged vectors keep evidence; real reobservations renew it."""

import json
from dataclasses import replace
from typing import cast

from telethon.tl import types

from mcp_telegram.entity_profile.collection_repository import store_semantic_snapshot
from mcp_telegram.entity_profile.contracts import (
    ObservationBoundary,
    ProfileFieldClass,
    ProfileFieldCoverage,
    ProfileFieldState,
)
from mcp_telegram.entity_profile.semantic_normalization import normalize_semantic_profile
from mcp_telegram.sync_transactions import write_transaction
from tests.test_profile_collection_pages import Database
from tests.test_profile_collection_pages import database as database


def test_semantic_snapshot_retains_omitted_unchanged_vector_evidence(database: Database) -> None:
    _path, conn, _repo = database
    snapshot = normalize_semantic_profile(
        types.User(42, first_name="Retained"),
        types.UserFull(
            42,
            types.PeerSettings(),
            types.PeerNotifySettings(),
            0,
            business_work_hours=types.BusinessWorkHours("UTC", [types.BusinessWeeklyOpen(60, 120)]),
        ),
        target_id=42,
        owner_account_id=77,
        observation=ObservationBoundary(100, 101),
    )
    root = "full_user.business_work_hours"
    vector = root + ".weekly_open"
    with write_transaction(conn):
        assert store_semantic_snapshot(conn, snapshot, 1) is not None
    before = cast(
        tuple[str, str, str],
        conn.execute(
            "SELECT fields_json,coverage_json,provenance_json FROM entity_profile_semantic_snapshots"
        ).fetchone(),
    )
    partial = replace(
        snapshot,
        fields={root: {"constructor": "BusinessWorkHours", "timezone_id": "Europe/Paris"}},
        coverage={
            root: ProfileFieldCoverage(ProfileFieldClass.PROFILE, ProfileFieldState.PRESENT, True),
            root + ".timezone_id": ProfileFieldCoverage(ProfileFieldClass.PROFILE, ProfileFieldState.PRESENT, True),
            vector: ProfileFieldCoverage(
                ProfileFieldClass.PROFILE, ProfileFieldState.UNKNOWN, False, "partial_value_unobserved"
            ),
        },
        observation=ObservationBoundary(200, 201),
        diagnostics=("partial_business_hours",),
    )
    with write_transaction(conn):
        assert store_semantic_snapshot(conn, partial, 2) is not None
    after = cast(
        tuple[str, str, str],
        conn.execute(
            "SELECT fields_json,coverage_json,provenance_json FROM entity_profile_semantic_snapshots"
        ).fetchone(),
    )
    assert json.loads(before[0])[root]["weekly_open"] == json.loads(after[0])[root]["weekly_open"]
    assert json.loads(after[0])[root]["timezone_id"] == "Europe/Paris"
    old_coverage, new_coverage = (
        cast(dict[str, object], json.loads(before[1])),
        cast(dict[str, object], json.loads(after[1])),
    )
    old_paths, new_paths = (
        cast(dict[str, object], json.loads(before[2])["fields"]),
        cast(dict[str, object], json.loads(after[2])["fields"]),
    )
    retained = {key for key in old_paths if key.startswith(vector)}
    assert retained == {vector, vector + "[0].start_minute", vector + "[0].end_minute"}
    assert all(old_paths[key] == new_paths.get(key) and old_coverage[key] == new_coverage.get(key) for key in retained)
