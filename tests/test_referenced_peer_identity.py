"""Referenced response peers publish only authorized canonical identity facts."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from telethon.tl import types

from mcp_telegram.dialog_fact_observations import claim_dialog_fact
from mcp_telegram.dialog_identity import publish_supplied_identities, read_dialog_identities
from mcp_telegram.entity_profile.collection_repository import store_semantic_patch
from mcp_telegram.entity_profile.contracts import ObservationBoundary, ProfileFieldObservation
from mcp_telegram.entity_profile.repository import observe_identity_deletions
from mcp_telegram.entity_profile.semantic_normalization import normalize_semantic_profile
from mcp_telegram.observation_order import allocate_observation_order
from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telethon_dialog import observe_referenced_dialog_identities


def test_repeated_deletion_clears_later_identity_without_replacing_deletion_evidence(tmp_path: Path) -> None:
    path = tmp_path / "ordered-delete.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        initial = observe_referenced_dialog_identities(
            [types.User(55, first_name="Earlier")], {55}, source="profile", observed_at=100
        )
        publish_supplied_identities(conn, initial, observation_order=10, owner_account_id=42)
        observe_identity_deletions(conn, 42, initial, 10)
        user = types.User(55, first_name="Newer", username="newer_user")
        full = types.UserFull(
            id=55, settings=types.PeerSettings(), notify_settings=types.PeerNotifySettings(), common_chats_count=0
        )
        snapshot = normalize_semantic_profile(
            user, full, target_id=55, owner_account_id=42, observation=ObservationBoundary(300, 300)
        )
        identities = observe_referenced_dialog_identities([user], {55}, source="profile", observed_at=300)
        publish_supplied_identities(conn, identities, observation_order=30, owner_account_id=42)
        paths = {"user.first_name", "user.last_name", "user.username", "user.usernames"}
        incoming = replace(
            snapshot,
            fields={k: v for k, v in snapshot.fields.items() if k in paths},
            coverage={k: v for k, v in snapshot.coverage.items() if k in paths},
        )
        store_semantic_patch(conn, incoming, ProfileFieldObservation(42, 30, 300, "rpc"))
        deleted = observe_referenced_dialog_identities(
            [types.User(55, deleted=True)], {55}, source="directory", observed_at=200
        )
        observe_identity_deletions(conn, 42, deleted, 20)
        row = cast(
            tuple[str | None, str] | None,
            conn.execute(
                "SELECT json_extract(fields_json, '$.\"user.first_name\"'), "
                "json_extract(provenance_json, '$.fields.\"user.deleted\"') "
                "FROM entity_profile_semantic_snapshots WHERE entity_id=55"
            ).fetchone(),
        )
        assert row is not None and row[0] == "Newer"
        original = row[1]
        repeated = observe_referenced_dialog_identities(
            [types.User(55, deleted=True)], {55}, source="directory", observed_at=400
        )
        observe_identity_deletions(conn, 42, repeated, 40)
        current = cast(
            tuple[str | None, str | None, str] | None,
            conn.execute(
                "SELECT json_extract(fields_json, '$.\"user.first_name\"'), "
                "json_extract(fields_json, '$.\"user.username\"'), "
                "json_extract(provenance_json, '$.fields.\"user.deleted\"') "
                "FROM entity_profile_semantic_snapshots WHERE entity_id=55"
            ).fetchone(),
        )
        assert current == (None, None, original)
        assert conn.execute(
            "SELECT before_json,after_json,observed_at FROM entity_profile_change_events "
            "WHERE entity_id=55 AND change_key='user.deleted'"
        ).fetchall() == [("false", "true", 200)]


def test_retained_observations_are_scoped_and_never_restore_current_alias(tmp_path: Path) -> None:
    path = tmp_path / "retained.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        full = observe_referenced_dialog_identities(
            [types.User(55, first_name="Sample", username="sample_user")], {55}, source="profile", observed_at=100
        )
        publish_supplied_identities(conn, full, observation_order=10, owner_account_id=42)
        observe_identity_deletions(conn, 42, full, 10)
        deleted = observe_referenced_dialog_identities(
            [types.User(55, deleted=True)], {55}, source="profile", observed_at=200
        )
        publish_supplied_identities(conn, deleted, observation_order=20, owner_account_id=42)
        observe_identity_deletions(conn, 42, deleted, 20)
        assert conn.execute("SELECT name,username FROM entities WHERE id=55").fetchone() == (None, None)
        assert conn.execute(
            "SELECT field,value,observed_at,source FROM retained_peer_identity "
            "WHERE owner_account_id=42 AND entity_id=55 ORDER BY field"
        ).fetchall() == [("name", "Sample", 100, "profile"), ("username", "sample_user", 100, "profile")]
        stale = observe_referenced_dialog_identities(
            [types.User(55, first_name="Stale", username="stale_user")], {55}, source="profile", observed_at=300
        )
        publish_supplied_identities(conn, stale, observation_order=15, owner_account_id=42)
        observe_identity_deletions(conn, 42, stale, 15)
        publish_supplied_identities(conn, full, observation_order=30, owner_account_id=43)
        assert conn.execute("SELECT COUNT(*) FROM retained_peer_identity WHERE owner_account_id=43").fetchone() == (0,)
        assert conn.execute("SELECT value FROM retained_peer_identity WHERE field='name'").fetchone() == ("Sample",)
        assert conn.execute(
            "SELECT before_json,after_json FROM entity_profile_change_events "
            "WHERE entity_id=55 AND change_key='user.deleted'"
        ).fetchall() == [("false", "true")]


def test_contact_labels_and_first_deleted_observations_are_not_retained(tmp_path: Path) -> None:
    path = tmp_path / "contact.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        peers = observe_referenced_dialog_identities(
            [
                types.User(55, first_name="Local Label", username="public_user", contact=True),
                types.User(56, deleted=True),
                types.User(57, first_name="Partial", min=True),
            ],
            {55, 56, 57},
            source="profile",
            observed_at=100,
        )
        publish_supplied_identities(conn, peers, observation_order=1, owner_account_id=42)
        observe_identity_deletions(conn, 42, peers, 1)
        assert conn.execute(
            "SELECT entity_id,field,value FROM retained_peer_identity ORDER BY entity_id,field"
        ).fetchall() == [(55, "username", "public_user")]
        assert conn.execute("SELECT COUNT(*) FROM entity_profile_change_events WHERE entity_id=56").fetchone() == (0,)


def test_rejected_unknown_sidecar_does_not_create_entity(tmp_path: Path) -> None:
    path = tmp_path / "rejected-sidecar.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        assert claim_dialog_fact(conn, 55, "name", 20)
        assert claim_dialog_fact(conn, 55, "username", 20)
        identities = observe_referenced_dialog_identities(
            [types.User(55, first_name="Older")], {55}, source="profile", observed_at=100
        )
        publish_supplied_identities(conn, identities, observation_order=10, owner_account_id=42)
        observe_identity_deletions(conn, 42, identities, 10)
        assert conn.execute("SELECT 1 FROM entities WHERE id=55").fetchone() is None
        assert conn.execute("SELECT 1 FROM entity_profile_semantic_snapshots WHERE entity_id=55").fetchone() is None


def test_referenced_identity_fields_order_and_reopened_local_reader(tmp_path: Path) -> None:
    path = tmp_path / "identity.db"
    ensure_sync_schema(path)
    conn = sqlite3.connect(path)
    with write_transaction(conn):
        conn.execute("INSERT INTO entities(id,type,name,username,updated_at) VALUES(88,'user','Old','old',1)")
        conn.execute("INSERT INTO dialogs(dialog_id,name,username,type) VALUES(88,'Old','old','user')")
        old_order = allocate_observation_order(conn)
        later_order = allocate_observation_order(conn)
        assert claim_dialog_fact(conn, 88, "name", later_order)
        conn.execute("UPDATE entities SET name='Live' WHERE id=88")
        conn.execute("UPDATE dialogs SET name='Live' WHERE dialog_id=88")
        response = [
            types.User(88, first_name="Late", username="new"),
            types.User(99, first_name="New", username="new99"),
            types.User(100, first_name="Unreferenced"),
        ]
        facts = observe_referenced_dialog_identities(response, {88, 99}, source="profile", observed_at=10)
        publish_supplied_identities(conn, facts, observation_order=old_order, owner_account_id=1)
        assert conn.execute("SELECT name,username FROM entities WHERE id=88").fetchone() == ("Live", "new")
        assert conn.execute("SELECT name,username FROM dialogs WHERE dialog_id=88").fetchone() == ("Live", "new")
        assert conn.execute("SELECT name FROM entities WHERE id=100").fetchone() is None
        assert conn.execute("SELECT count(*) FROM dialogs WHERE dialog_id=99").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM full_history_enrollment").fetchone() == (0,)
        min_order = allocate_observation_order(conn)
        partial = observe_referenced_dialog_identities(
            [types.User(99, min=True, first_name="Partial")], {99}, source="profile", observed_at=11
        )
        publish_supplied_identities(conn, partial, observation_order=min_order, owner_account_id=1)
        assert conn.execute("SELECT name,username FROM entities WHERE id=99").fetchone() == ("Partial", "new99")
        clear_order = allocate_observation_order(conn)
        clear = observe_referenced_dialog_identities(
            [types.User(99, first_name="Full")], {99}, source="profile", observed_at=12
        )
        publish_supplied_identities(conn, clear, observation_order=clear_order, owner_account_id=1)
    conn.close()
    with closing(sqlite3.connect(path)) as reopened:
        identities = read_dialog_identities(reopened, [88, 99])
        assert (identities[88].name, identities[88].username) == ("Live", "new")
        assert (identities[99].name, identities[99].username) == ("Full", None)
        assert reopened.execute("SELECT count(*) FROM dialogs WHERE dialog_id=99").fetchone() == (0,)


def test_referenced_complete_and_stale_identity_do_not_change_other_fields(tmp_path: Path) -> None:
    path = tmp_path / "complete.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("INSERT INTO entities(id,type,name,username,updated_at) VALUES(88,'user','Old','old',1)")
        conn.execute("INSERT INTO dialogs(dialog_id,name,username,type) VALUES(88,'Old','old','user')")
        old_order = allocate_observation_order(conn)
        newer_order = allocate_observation_order(conn)
        facts = observe_referenced_dialog_identities(
            [types.User(88, first_name="Accepted", username="new")], {88}, source="profile", observed_at=12
        )
        publish_supplied_identities(conn, facts, observation_order=newer_order, owner_account_id=1)
        assert conn.execute("SELECT name,username,identity_complete FROM dialogs WHERE dialog_id=88").fetchone() == (
            "Accepted",
            "new",
            1,
        )
        stale = observe_referenced_dialog_identities(
            [types.User(88, first_name="Stale", username="stale")], {88}, source="profile", observed_at=13
        )
        publish_supplied_identities(conn, stale, observation_order=old_order, owner_account_id=1)
        assert conn.execute("SELECT name,username,updated_at FROM entities WHERE id=88").fetchone() == (
            "Accepted",
            "new",
            12,
        )
        assert conn.execute("SELECT name,username,identity_complete FROM dialogs WHERE dialog_id=88").fetchone() == (
            "Accepted",
            "new",
            1,
        )


def test_unknown_partial_and_empty_peer_do_not_invent_entity(tmp_path: Path) -> None:
    path = tmp_path / "partial.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        order = allocate_observation_order(conn)
        facts = observe_referenced_dialog_identities(
            [types.User(99, min=True, first_name="Partial"), types.UserEmpty(100)],
            {99, 100},
            source="profile",
            observed_at=10,
        )
        publish_supplied_identities(conn, facts, observation_order=order, owner_account_id=1)
        assert conn.execute("SELECT count(*) FROM entities").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM dialogs").fetchone() == (0,)


def test_supported_groups_channels_and_bots_keep_classification(tmp_path: Path) -> None:
    path = tmp_path / "kinds.db"
    ensure_sync_schema(path)
    channel_id = -1000000000200
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        order = allocate_observation_order(conn)
        facts = observe_referenced_dialog_identities(
            [
                types.Chat(123, "Group", types.ChatPhotoEmpty(), 1, None, 1),
                types.Channel(200, "Channel", types.ChatPhotoEmpty(), None, username="channel"),
                types.User(88, bot=True, first_name="Bot", username="bot"),
            ],
            {-123, channel_id, 88},
            source="profile",
            observed_at=10,
        )
        publish_supplied_identities(conn, facts, observation_order=order, owner_account_id=1)
        rows = conn.execute("SELECT id,type,name,username FROM entities ORDER BY id").fetchall()
        assert rows == [
            (channel_id, "channel", "Channel", "channel"),
            (-123, "group", "Group", None),
            (88, "bot", "Bot", "bot"),
        ]
        order = allocate_observation_order(conn)
        forbidden = observe_referenced_dialog_identities(
            [types.ChannelForbidden(200, 1, "Restricted")], {channel_id}, source="profile", observed_at=11
        )
        publish_supplied_identities(conn, forbidden, observation_order=order, owner_account_id=1)
        assert conn.execute("SELECT type,name,username FROM entities WHERE id=?", (channel_id,)).fetchone() == (
            "channel",
            "Restricted",
            "channel",
        )


def test_deleted_user_directory_coverage_uses_real_observation(tmp_path: Path) -> None:
    from mcp_telegram.dialog_directory_coverage import read_dialog_directory_coverage
    from mcp_telegram.dialog_identity import ensure_dialog_identity_baseline

    path = tmp_path / "deleted-coverage.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute("UPDATE dialog_directory_publication SET account_id=42,generation=1,observation_started_at=100")
        ensure_dialog_identity_baseline(conn, 55)
        identities = observe_referenced_dialog_identities(
            [types.User(55, deleted=True)], {55}, source="directory", observed_at=100
        )
        publish_supplied_identities(conn, identities, observation_order=10, owner_account_id=42)
        observe_identity_deletions(conn, 42, identities, 10)
        coverage = read_dialog_directory_coverage(conn, now=101)
        assert coverage.lookup_complete and coverage.lookup_fresh
        conn.execute("UPDATE dialog_directory_publication SET observation_started_at=200")
        coverage = read_dialog_directory_coverage(conn, now=201)
        assert coverage.lookup_complete and coverage.lookup_fresh
