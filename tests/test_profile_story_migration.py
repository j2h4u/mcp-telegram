"""Forward cleanup keeps non-story facts and account boundaries intact."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

from mcp_telegram.sync_db import ensure_sync_schema


def test_story_cleanup_preserves_other_facts_and_resumes_jobs(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER history_receipts_message_delete")
        conn.execute("DROP TRIGGER history_receipts_message_deleted")
        conn.execute("DROP TRIGGER history_receipts_dialog_delete")
        conn.execute("DROP TRIGGER history_receipts_dialog_update")
        conn.execute("DROP TABLE history_receipts")
        conn.execute("DROP TABLE recent_history_windows")
        conn.execute("ALTER TABLE dialogs DROP COLUMN top_message_id")
        conn.execute("DELETE FROM schema_version WHERE version>=112")
        conn.execute("UPDATE dialog_directory_state SET account_id=7 WHERE singleton=1")
        conn.executemany(
            "INSERT INTO entities(id,type,updated_at) VALUES(?,?,1)",
            [(7, "user"), (42, "User"), (43, "unknown"), (-1001, "channel")],
        )
        for entity in (7, 42, 43, -1001):
            for section in ("current_stories", "avatar_history"):
                conn.execute(
                    "INSERT INTO entity_profile_collection_facts VALUES(7,?,?, '1', '{\"story\":1}', '{}', '{}', 1, 1)",
                    (entity, section),
                )
                conn.execute(
                    "INSERT INTO entity_profile_collection_membership VALUES(7,?,?,1,0,'1','remote','x',0,1)",
                    (entity, section),
                )
            conn.execute(
                "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES(?,'current_stories','fresh','{}')",
                (entity,),
            )
            conn.execute(
                "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES(?, ?, 1, 7)",
                (entity, json.dumps({"full_user.stories": {"stories": [1]}, "name": "kept"})),
            )
        for entity in (7, 42, 43):
            conn.execute(
                "INSERT INTO entity_profile_semantic_snapshots(owner_account_id,entity_id,normalization_version,fields_json,coverage_json,provenance_json,source) VALUES(7,?,'v',?,?,?,'rpc')",
                (
                    entity,
                    json.dumps({"full_user.stories": {"stories": [1]}, "user.name": "kept"}),
                    json.dumps({"full_user.stories[0]": {}, "user.name": {}, "other": True}),
                    json.dumps(
                        {"fields": {"full_user.stories.x": {"order": 1}, "user.name": {"order": 2}, "other": False}}
                    ),
                ),
            )
        conn.execute(
            "INSERT INTO entity_profile_refresh_state(entity_id,status,updated_at,next_section,page_cursor_json) VALUES(42,'failed',1,'pinned_stories','{}')"
        )
        conn.execute(
            "INSERT INTO entity_profile_refresh_state(entity_id,status,updated_at,next_section,page_cursor_json,follow_up_required) VALUES(43,'pending',1,'current_stories','{}',1)"
        )
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(42,1,1,'story link')")
        for key in ("collection.pinned_stories.1", "user.name"):
            conn.execute(
                "INSERT INTO entity_profile_change_events(owner_account_id,entity_id,observation_order,change_key,category,before_json,after_json,previous_provenance_json,observed_at,source) VALUES(7,42,1,?,'collection','null','null','{}',1,'rpc')",
                (key,),
            )
    ensure_sync_schema(path)
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute(
            "SELECT entity_id,section FROM entity_profile_collection_facts ORDER BY entity_id,section"
        ).fetchall() == [
            (-1001, "avatar_history"),
            (-1001, "current_stories"),
            (7, "avatar_history"),
            (7, "current_stories"),
            (42, "avatar_history"),
            (43, "avatar_history"),
        ]
        assert conn.execute("SELECT count(*) FROM entity_profile_collection_membership").fetchone() == (6,)
        assert conn.execute("SELECT entity_id FROM entity_detail_sections ORDER BY entity_id").fetchall() == [
            (-1001,),
            (7,),
        ]
        assert conn.execute(
            "SELECT entity_id,status,next_section,page_cursor_json FROM entity_profile_refresh_state ORDER BY entity_id"
        ).fetchall() == [(42, "complete", "full_profile", None), (43, "pending", "full_profile", None)]
        rows = cast(
            list[tuple[int, str, str, str]],
            conn.execute(
                "SELECT entity_id,fields_json,coverage_json,provenance_json FROM entity_profile_semantic_snapshots ORDER BY entity_id"
            ).fetchall(),
        )
        for entity, fields, coverage, provenance in rows:
            if entity == 7:
                assert "full_user.stories" in cast(dict[str, object], json.loads(fields))
            else:
                assert json.loads(fields) == {"user.name": "kept"}
                assert json.loads(coverage) == {"user.name": {}, "other": True}
                assert json.loads(provenance) == {"fields": {"user.name": {"order": 2}, "other": False}}
        assert conn.execute("SELECT change_key FROM entity_profile_change_events").fetchall() == [("user.name",)]
        assert conn.execute("SELECT text FROM messages").fetchone() == ("story link",)
        third_party_detail = cast(
            tuple[str], conn.execute("SELECT detail_json FROM entity_details WHERE entity_id=42").fetchone()
        )
        self_detail = cast(
            tuple[str], conn.execute("SELECT detail_json FROM entity_details WHERE entity_id=7").fetchone()
        )
        assert json.loads(third_party_detail[0]) == {"name": "kept"}
        assert "full_user.stories" in cast(dict[str, object], json.loads(self_detail[0]))
