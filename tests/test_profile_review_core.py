"""Real TL regressions for canonical story ordering and equivalent clears."""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from typing import cast
from unittest.mock import MagicMock

import pytest
from telethon.tl import types  # type: ignore[import-untyped]

from mcp_telegram.auth_scope import TelegramAuthScope
from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
from mcp_telegram.entity_profile.collection_repository import store_semantic_snapshot
from mcp_telegram.entity_profile.contracts import (
    ObservationBoundary,
    ProfileAcquisitionEvidence,
    ProfileFieldObservation,
    ProfileSemanticSnapshot,
    SuppliedProfileUser,
)
from mcp_telegram.entity_profile.profile_history_store import append_effective_history
from mcp_telegram.entity_profile.repository import EntityProfileRepository, EntitySectionCommit
from mcp_telegram.entity_profile.semantic_normalization import normalize_semantic_profile
from mcp_telegram.entity_profile.updates import project_profile_update, project_user_profile
from mcp_telegram.image_authorization import ScopeCell
from mcp_telegram.sync_transactions import write_transaction
from sqlite_writer_helpers import event_manager
from test_profile_history_integration import db as db
from test_profile_history_integration import events, one

DATE = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2027, 1, 1, tzinfo=UTC)


def full(
    order: int,
    *,
    stories: list[types.TypeStoryItem] | None = None,
    max_read_id: int = 1,
    emoji: types.TypeEmojiStatus | None = None,
    user: types.User | None = None,
) -> ProfileSemanticSnapshot:
    return normalize_semantic_profile(
        user if user is not None else types.User(42, first_name="Before", emoji_status=emoji),
        types.UserFull(
            42,
            types.PeerSettings(),
            types.PeerNotifySettings(),
            0,
            stories=types.PeerStories(types.PeerUser(42), stories, max_read_id) if stories is not None else None,
        ),
        target_id=42,
        owner_account_id=7,
        observation=ObservationBoundary(order, order + 1),
    )


def persist_full(db: sqlite3.Connection, value: ProfileSemanticSnapshot, order: int) -> None:
    with write_transaction(db):
        merge = store_semantic_snapshot(db, value, order)
        assert merge is not None
        append_effective_history(db, merge, ProfileFieldObservation(7, order, order, "rpc"), {})


def supplied(db: sqlite3.Connection, update: object, order: int) -> None:
    push = project_profile_update(update)
    assert push is not None
    repository = EntityProfileRepository(db, section_ttl_seconds=300)
    observation = ProfileFieldObservation(7, order, order, "update")
    with write_transaction(db):
        repository.apply_supplied_user(
            SuppliedProfileUser(
                42, push.semantic_fields, push.semantic_coverage, push.fields, push.minimal, push.authoritative_photo
            ),
            observation=observation,
        )


def story(identifier: int, caption: str, reaction: str) -> types.StoryItem:
    return types.StoryItem(
        identifier, DATE, END, types.MessageMediaEmpty(), caption=caption, sent_reaction=types.ReactionEmoji(reaction)
    )


def semantic(db: sqlite3.Connection) -> tuple[dict[str, object], dict[str, object]]:
    fields, evidence = one(db, "SELECT fields_json,provenance_json FROM entity_profile_semantic_snapshots")
    return cast(dict[str, object], json.loads(cast(str, fields))), cast(
        dict[str, object], json.loads(cast(str, evidence))
    )


def _assert_tombstone_metadata(db: sqlite3.Connection, prefix: str) -> None:
    coverage, provenance = one(db, "SELECT coverage_json,provenance_json FROM entity_profile_semantic_snapshots")
    maps = (
        cast(dict[str, object], json.loads(cast(str, coverage))),
        cast(dict[str, dict[str, object]], json.loads(cast(str, provenance)))["fields"],
    )
    for evidence in maps:
        assert {path for path in evidence if path == prefix or path.startswith(prefix + ".")} == {
            prefix,
            prefix + ".id",
        }


def test_known_empty_emoji_forms_are_equivalent_but_real_clear_is_recorded_once(db: sqlite3.Connection) -> None:
    persist_full(db, full(10), 10)
    supplied(db, types.UpdateUserEmojiStatus(42, types.EmojiStatusEmpty()), 20)
    persist_full(db, full(30), 30)
    assert not [row for row in events(db) if row[0] == "user.emoji_status"]
    persist_full(db, full(40, emoji=types.EmojiStatus(99, END)), 40)
    supplied(db, types.UpdateUserEmojiStatus(42, types.EmojiStatusEmpty()), 50)
    persist_full(db, full(60), 60)
    selected = [row for row in events(db) if row[0] == "user.emoji_status"]
    assert len(selected) == 2
    assert json.loads(cast(str, selected[-1][2])) == {"constructor": "EmojiStatusEmpty"}


@pytest.mark.asyncio
async def test_known_name_and_alias_empty_forms_do_not_fake_edits_and_preserve_whitespace(
    db: sqlite3.Connection,
) -> None:
    persist_full(db, full(100), 100)
    client = MagicMock()
    scope = TelegramAuthScope(1, 7, 2, 99)
    cell = ScopeCell()
    assert cell.publish(scope)
    client.retained_auth_scope.return_value = scope  # pyright: ignore[reportAny]
    client.claim_image_scope.side_effect = cell.claim  # pyright: ignore[reportAny]
    manager = event_manager(client, db, asyncio.Event())
    manager.set_self_id(7)
    manager.bind_demand_sink(MagicMock())
    with delivered_update_context(DeliveredUpdate(200, 200.0, 200, auth_scope=scope, scope_token=cell.capture())):
        await manager.on_raw_identity_or_notify(types.UpdateUserName(42, "Before", "", []))
    persist_full(db, full(300), 300)
    selected = {"user.last_name", "user.usernames"}
    assert not [row for row in events(db) if row[0] in selected]
    user = types.User(
        42, first_name="Before", last_name="Lovelace", usernames=[types.Username("alias", active=True, editable=False)]
    )
    persist_full(db, full(400, user=user), 400)
    initial = len([row for row in events(db) if row[0] in selected])
    with delivered_update_context(DeliveredUpdate(500, 500.0, 500, auth_scope=scope, scope_token=cell.capture())):
        await manager.on_raw_identity_or_notify(types.UpdateUserName(42, "Before", "", []))
    persist_full(db, full(600), 600)
    assert len([row for row in events(db) if row[0] in selected]) == initial + 2
    with delivered_update_context(DeliveredUpdate(700, 700.0, 700, auth_scope=scope, scope_token=cell.capture())):
        await manager.on_raw_identity_or_notify(types.UpdateUserName(42, "Before", " ", []))
    last = [row for row in events(db) if row[0] == "user.last_name"][-1]
    assert json.loads(cast(str, last[2])) == " "


@pytest.mark.parametrize("mode", ["supplied", "scalar", "pair"])
def test_legacy_baseline_captures_matching_prior_evidence_before_any_write(db: sqlite3.Connection, mode: str) -> None:
    with write_transaction(db):
        db.executemany(
            "INSERT INTO entity_profile_field_observations VALUES (42,?,7,5,123,'update')",
            [("name",), ("current_photo",)],
        )
    user = types.User(42, first_name="After", photo=types.UserProfilePhoto(9, 2))
    repository = EntityProfileRepository(db, section_ttl_seconds=300)
    observation = ProfileFieldObservation(7, 10, 200, "update" if mode == "supplied" else "rpc")
    with write_transaction(db):
        if mode == "supplied":
            push = project_user_profile(user)
            assert push is not None
            repository.apply_supplied_user(
                SuppliedProfileUser(42, push.semantic_fields, push.semantic_coverage, push.fields, False, False),
                observation=observation,
            )
        else:
            repository.request_section_refresh(
                42, ("full_profile",), now=200, pair_mode="enabled" if mode == "pair" else "disabled"
            )
            cursor = repository.next_due_refresh(now=200)
            assert cursor is not None
            commit = EntitySectionCommit(
                {
                    "name": "After",
                    "first_name": "After",
                    "last_name": None,
                    "current_photo": {"photo_id": 9, "date": None},
                },
                semantic_snapshot=full(200, user=user),
                field_observation=observation,
                observation_owner_account_id=7,
                ownership_observed=True,
                evidence=ProfileAcquisitionEvidence(cursor.generation, "usable"),
            )
            if mode == "pair":
                assert repository.commit_full_user_pair(
                    cursor,
                    commit,
                    EntitySectionCommit(
                        {}, status="not_applicable", evidence=ProfileAcquisitionEvidence(cursor.generation, "absent")
                    ),
                    now=201,
                )
            else:
                assert repository.commit_section(cursor, commit, now=201)
    rows = cast(
        list[tuple[str, str]],
        db.execute(
            "SELECT change_key,previous_provenance_json FROM entity_profile_change_events WHERE change_key IN ('legacy.name','photo.current')"
        ).fetchall(),
    )
    proof = {key: cast(dict[str, object], json.loads(value)) for key, value in rows}
    expected = {"order": 5, "observed_at": 123, "source": "update"}
    assert proof["legacy.name"]["legacy.name"] == expected
    assert proof["legacy.name"]["before_precision"] == "legacy_normalized"
    assert proof["photo.current"]["legacy.current_photo"] == expected


def test_min_legacy_evidence_does_not_fabricate_a_known_previous_observation(db: sqlite3.Connection) -> None:
    with write_transaction(db):
        db.executemany(
            "INSERT INTO entity_profile_field_observations VALUES (42,?,7,5,123,'min')", [("name",), ("current_photo",)]
        )
    push = project_user_profile(types.User(42, first_name="After", photo=types.UserProfilePhoto(9, 2)))
    assert push is not None
    with write_transaction(db):
        EntityProfileRepository(db, section_ttl_seconds=300).apply_supplied_user(
            SuppliedProfileUser(42, push.semantic_fields, push.semantic_coverage, push.fields, False, False),
            observation=ProfileFieldObservation(7, 10, 200, "update"),
        )
    assert not [row for row in events(db) if row[0] in {"legacy.name", "photo.current"}]
