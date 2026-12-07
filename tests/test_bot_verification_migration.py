"""Retained bot verification facts survive the TL rich-text migration."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

import mcp_telegram.sync_db as sync_db


def test_bot_verification_migration_preserves_profiles_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sync.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 108)
        sync_db.ensure_sync_schema(path)
    verification = {"constructor": "BotVerification", "description": "Описание 💬\n", "icon": 42}
    info = {
        "constructor": "BotInfo",
        "verifier_settings": {"constructor": "BotVerifierSettings", "custom_description": "другой"},
    }
    current = {"constructor": "TextWithEntities", "text": "already", "entities": []}
    fields = {"full_user.bot_verification": verification, "full_user.bot_info": info, "unrelated": "keep"}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (42,'user',1),(43,'user',1)")
        conn.execute(
            "INSERT INTO entity_profile_semantic_snapshots(owner_account_id,entity_id,normalization_version,fields_json,coverage_json,provenance_json,complete,observation_order,observation_started_at,observation_completed_at,source) "
            "VALUES(77,42,'v2',?,'{\"coverage\":1}','{\"source\":1}',1,12,100,101,'rpc')",
            (json.dumps(fields),),
        )
        conn.execute(
            "INSERT INTO entity_profile_semantic_snapshots(owner_account_id,entity_id,normalization_version,fields_json,source) VALUES(88,43,'v2',?,'rpc')",
            (json.dumps({"full_user.bot_verification": {"description": current}}),),
        )
        for order, key, before, after in (
            (1, "full_user.bot_verification", verification, {**verification, "description": "new"}),
            (2, "full_user.bot_info", info, info),
            (3, "other", verification, verification),
        ):
            conn.execute(
                "INSERT INTO entity_profile_change_events(owner_account_id,entity_id,observation_order,change_key,category,before_json,after_json,previous_provenance_json,observation_started_at,observation_completed_at,observed_at,source) VALUES(77,42,?,?, 'profile',?,?,'{}',100,101,102,'rpc')",
                (order, key, json.dumps(before), json.dumps(after)),
            )
        conn.commit()
    sync_db.ensure_sync_schema(path)
    sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn:
        row = cast(
            tuple[int, int, str, str, str, int, int, int, int, str],
            conn.execute(
                "SELECT owner_account_id,entity_id,fields_json,coverage_json,provenance_json,complete,observation_order,observation_started_at,observation_completed_at,source FROM entity_profile_semantic_snapshots WHERE owner_account_id=77"
            ).fetchone(),
        )
        assert row[:2] == (77, 42)
        result = cast(dict[str, object], json.loads(row[2]))
        assert result["full_user.bot_verification"] == {
            **verification,
            "description": {"constructor": "TextWithEntities", "text": "Описание 💬\n", "entities": []},
        }
        bot_info = cast(dict[str, dict[str, object]], result["full_user.bot_info"])
        assert bot_info["verifier_settings"]["custom_description"] == {
            "constructor": "TextWithEntities",
            "text": "другой",
            "entities": [],
        }
        assert result["unrelated"] == "keep"
        assert row[3:] == ('{"coverage":1}', '{"source":1}', 1, 12, 100, 101, "rpc")
        unchanged = cast(
            tuple[str],
            conn.execute(
                "SELECT fields_json FROM entity_profile_semantic_snapshots WHERE owner_account_id=88"
            ).fetchone(),
        )[0]
        assert json.loads(unchanged)["full_user.bot_verification"]["description"] == current
        events = cast(
            list[tuple[str, str, str, int, int, str]],
            conn.execute(
                "SELECT change_key,before_json,after_json,observation_order,observed_at,source FROM entity_profile_change_events ORDER BY event_id"
            ).fetchall(),
        )
        assert json.loads(events[0][1])["description"]["text"] == "Описание 💬\n"
        assert json.loads(events[0][2])["description"]["text"] == "new"
        assert json.loads(events[1][1])["verifier_settings"]["custom_description"]["text"] == "другой"
        assert json.loads(events[1][2])["verifier_settings"]["custom_description"]["text"] == "другой"
        assert json.loads(events[2][1]) == verification
        assert [(row[3], row[4], row[5]) for row in events] == [(1, 102, "rpc"), (2, 102, "rpc"), (3, 102, "rpc")]
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (sync_db._CURRENT_SCHEMA_VERSION,)


def test_bot_verification_migration_rolls_back_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rollback.db"
    with monkeypatch.context() as old:
        old.setattr(sync_db, "_CURRENT_SCHEMA_VERSION", 108)
        sync_db.ensure_sync_schema(path)
    fields = '{"full_user.bot_verification":{"description":"old"}}'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (42,'user',1)")
        conn.execute(
            "INSERT INTO entity_profile_semantic_snapshots(owner_account_id,entity_id,normalization_version,fields_json,source) VALUES(77,42,'v2',?,'rpc')",
            (fields,),
        )
        conn.execute(
            "CREATE TRIGGER reject_migration BEFORE UPDATE ON entity_profile_semantic_snapshots BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        sync_db.ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT fields_json FROM entity_profile_semantic_snapshots").fetchone() == (fields,)
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (108,)
