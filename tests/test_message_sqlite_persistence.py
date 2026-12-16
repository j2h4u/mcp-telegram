"""Focused tests for transaction-neutral event message persistence."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram.auth_scope import TelegramAuthScope
from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
from mcp_telegram.fts import stem_text
from mcp_telegram.hydration_queue import HydrationOutcome, HydrationPriority, HydrationQueueRepository
from mcp_telegram.image_authorization import ScopeCell
from mcp_telegram.message_contracts import ExtractedMessage, ForwardRecord, ReceivedMessage, StoredMessage
from mcp_telegram.messages.sqlite_bundle import (
    find_unique_nonchannel_message_dialogs,
    insert_messages_with_fts,
    list_undeleted_message_ids,
    mark_message_deleted,
    persist_edited_message,
    persist_received_messages,
    persist_transcribed_text,
    read_message_text,
    record_nonchannel_deletions,
)
from mcp_telegram.messages.sqlite_hydration import (
    apply_message_transcription,
    apply_message_transcription_if_absent,
    stage_message_transcription,
    upsert_message_transcription,
)
from mcp_telegram.messages.sqlite_hydration_jobs import (
    _REPAIR_MEDIA_METADATA_CONTACT_OTHER_SQL,
    _REPAIR_MEDIA_METADATA_VIDEO_SQL,
    _REPAIR_TRANSCRIPTION_CANDIDATES_FROM_SQL,
    _TRANSCRIBABLE_MEDIA_SQL,
    HydrationRepairCursor,
    TranscriptionHydrationRepair,
    _is_transcribable_media_pair,
    _repair_raw_page,
    reconcile_fact_hydration_jobs_for_dialog,
    repair_media_metadata_hydration_jobs,
    repair_transcription_hydration_jobs,
    transcription_hydration_eligible,
)
from mcp_telegram.observation_order import allocate_observation_order
from mcp_telegram.reactions.contracts import ReactionAggregateSource
from mcp_telegram.reactions.persistence import allocate_observation_boundary
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_transactions import enable_runtime_writes, write_transaction
from sqlite_writer_helpers import event_manager


def _message(  # noqa: PLR0913
    message_id: int,
    *,
    text: str | None,
    sent_at: int = 100,
    media_kind: str | None = None,
    media_payload: str | None = None,
    out: int = 0,
) -> ExtractedMessage:
    return ExtractedMessage(
        message=StoredMessage(
            dialog_id=42,
            message_id=message_id,
            sent_at=sent_at,
            text=text,
            sender_id=42,
            sender_first_name="Test",
            reply_to_msg_id=None,
            forum_topic_id=None,
            edit_date=None,
            grouped_id=None,
            reply_to_peer_id=None,
            out=out,
            is_service=0,
            post_author=None,
            media_kind=media_kind,
            media_payload=media_payload,
        ),
        reply_count=0,
    )


@pytest.fixture()
def conn(tmp_path: Path):
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    connection = _open_sync_db(path)
    enable_runtime_writes(connection)
    try:
        yield connection
    finally:
        connection.close()


def _seed_human_dm(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR IGNORE INTO dialogs(dialog_id, type) VALUES (42, 'user')")
    conn.execute("INSERT OR IGNORE INTO entities(id, type, updated_at) VALUES (42, 'user', 1)")


def test_read_message_text_distinguishes_missing_from_null(conn: sqlite3.Connection) -> None:
    missing = read_message_text(conn, 42, 1)
    assert missing.found is False
    assert missing.text is None

    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(1, text=None)])
    null_text = read_message_text(conn, 42, 1)
    assert null_text.found is True
    assert null_text.text is None


def test_persist_edited_message_versions_sequentially_and_refreshes_fts(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        _seed_human_dm(conn)
        insert_messages_with_fts(conn, [_message(10, text="first")])
    with write_transaction(conn):
        assert persist_edited_message(conn, _message(10, text="second"), old_text="first", edit_date=200).version == 1
    with write_transaction(conn):
        assert persist_edited_message(conn, _message(10, text="third"), old_text="second", edit_date=300).version == 2

    assert conn.execute(
        "SELECT version, old_text FROM message_versions WHERE dialog_id=42 AND message_id=10 ORDER BY version"
    ).fetchall() == [(1, "first"), (2, "second")]
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=10").fetchone() == ("third",)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=10").fetchone() == (
        stem_text("third"),
    )


def test_persist_edited_message_unchanged_is_noop(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(11, text="same")])
    with write_transaction(conn):
        assert persist_edited_message(conn, _message(11, text="same"), old_text="same", edit_date=200).version is None
    assert conn.execute("SELECT COUNT(*) FROM message_versions").fetchone() == (0,)


def test_edit_alert_policy_accepts_only_incoming_confirmed_human_dm(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO dialogs(dialog_id, type) VALUES (42, 'user')")
        conn.execute("INSERT INTO entities(id, type, updated_at) VALUES (42, 'user', 1)")
        insert_messages_with_fts(conn, [_message(20, text="first"), _message(21, text="own", out=1)])
    with write_transaction(conn):
        assert persist_edited_message(conn, _message(20, text="second"), old_text="first", edit_date=200).version == 1
        assert (
            persist_edited_message(conn, _message(21, text="changed", out=1), old_text="own", edit_date=201).version
            is None
        )
    assert conn.execute("SELECT message_id FROM message_versions ORDER BY message_id").fetchall() == [(20,)]
    assert conn.execute(
        "SELECT kind,dialog_id,message_id FROM conversation_history_events ORDER BY seq"
    ).fetchall() == [("edit", 42, 20)]


@pytest.mark.parametrize(
    ("dialog_type", "entity_type"),
    [
        ("bot", "bot"),
        ("group", None),
        ("supergroup", None),
        ("forum", None),
        ("channel", None),
        ("service", "service"),
        (None, None),
        ("user", "bot"),
    ],
)
def test_irrelevant_edit_updates_message_without_storing_history(
    conn: sqlite3.Connection, dialog_type: str | None, entity_type: str | None
) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO dialogs(dialog_id, type) VALUES (42, ?)", (dialog_type,))
        if entity_type is not None:
            conn.execute("INSERT INTO entities(id, type, updated_at) VALUES (42, ?, 1)", (entity_type,))
        insert_messages_with_fts(conn, [_message(23, text="before")])
        assert (
            persist_edited_message(conn, _message(23, text="after"), old_text="before", edit_date=301).version is None
        )
    assert conn.execute("SELECT text FROM messages WHERE message_id=23").fetchone() == ("after",)
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE message_id=23").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM conversation_history_events WHERE message_id=23").fetchone() == (0,)


def test_transcription_creates_neither_version_nor_change_alert(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO dialogs(dialog_id, type) VALUES (42, 'user')")
        insert_messages_with_fts(conn, [_message(22, text=None)])
        assert persist_transcribed_text(conn, 42, 22, old_text=None, transcribed_text="local transcript")
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE message_id=22").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM conversation_history_events").fetchone() == (0,)


def _make_hydration_eligible(conn: sqlite3.Connection, status: str = "synced") -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (42, ?)", (status,))
        conn.execute("INSERT INTO full_history_enrollment(dialog_id, enabled, updated_at) VALUES (42, 1, 1)")


@pytest.mark.parametrize("media_kind", ["contact", "other"])
def test_message_persistence_enqueues_one_unresolved_job_and_preserves_attempts(
    conn: sqlite3.Connection, media_kind: str
) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts) "
            "VALUES ('media_metadata', 42, 90, 100, 2)"
        )
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(90, text=None, media_kind=media_kind, media_payload="{}")],
            priority=HydrationPriority.FOREGROUND,
        )
        insert_messages_with_fts(
            conn,
            [_message(90, text=None, media_kind=media_kind, media_payload="{}")],
            priority=HydrationPriority.FOREGROUND,
        )
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE dialog_id=42 AND message_id=90").fetchone() == (1,)
    assert conn.execute("SELECT kind, dialog_id, message_id, attempts, priority FROM hydration_jobs").fetchall() == [
        ("media_metadata", 42, 90, 2, 0)
    ]


def test_foreground_voice_persistence_keeps_transcription_foreground(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(93, text=None, media_kind="voice", media_payload="{}")],
            priority=HydrationPriority.FOREGROUND,
        )

    assert conn.execute("SELECT kind, priority FROM hydration_jobs").fetchall() == [("transcription", 1)]


@pytest.mark.parametrize(
    ("media_kind", "outcome", "due_at"),
    [
        ("voice", HydrationOutcome.TELEGRAM_PENDING, 86_410),
        ("voice", HydrationOutcome.TEMPORARY_FAILURE, 21_610),
        ("other", HydrationOutcome.TEMPORARY_FAILURE, 21_610),
    ],
)
def test_repeated_message_persistence_preserves_hydration_schedule(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, media_kind: str, outcome: HydrationOutcome, due_at: int
) -> None:
    _make_hydration_eligible(conn)
    monkeypatch.setattr("mcp_telegram.messages.sqlite_bundle.time.time", lambda: 10.0)
    message = _message(91, text=None, media_kind=media_kind, media_payload="{}")
    queue = HydrationQueueRepository(conn)
    with write_transaction(conn):
        insert_messages_with_fts(conn, [message])
        job = queue.due_jobs(10, 1)[0]
        started = queue.start(job)
        assert started is not None
        assert queue.reschedule(started, due_at, outcome=outcome)
    for _ in range(3):
        with write_transaction(conn):
            insert_messages_with_fts(conn, [message])
            reconcile_fact_hydration_jobs_for_dialog(conn, 42, due_at=10)
    assert conn.execute("SELECT due_at,attempts,last_outcome FROM hydration_jobs").fetchone() == (due_at, 1, outcome)
    assert queue.due_jobs(due_at - 1, 10) == []
    assert len(queue.due_jobs(due_at, 10)) == 1


def test_changed_eligibility_recreates_a_terminal_hydration_generation(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    queue = HydrationQueueRepository(conn)
    voice = _message(92, text=None, media_kind="voice", media_payload="{}")
    with write_transaction(conn):
        insert_messages_with_fts(conn, [voice])
        job = queue.due_jobs(2**62, 1)[0]
        started = queue.start(job)
        assert started is not None
        queue.mark_terminal(started)
        insert_messages_with_fts(conn, [_message(92, text="plain message")])
        assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)
        insert_messages_with_fts(conn, [voice])
    assert conn.execute("SELECT attempts,terminal,last_outcome FROM hydration_jobs").fetchone() == (0, 0, "queued")


def test_foreground_round_video_persistence_enqueues_transcription(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(94, text=None, media_kind="video", media_payload='{"round_message":true}')],
            priority=HydrationPriority.FOREGROUND,
        )

    assert conn.execute("SELECT kind, priority FROM hydration_jobs").fetchall() == [("transcription", 1)]
    assert transcription_hydration_eligible(conn, 42, 94)


def test_plain_video_is_not_admitted_to_transcription(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(95, text=None, media_kind="video", media_payload='{"duration":12}')],
            priority=HydrationPriority.FOREGROUND,
        )

    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)
    assert not transcription_hydration_eligible(conn, 42, 95)


def test_media_metadata_repair_is_bounded_newest_first_and_terminal_safe(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload, is_deleted) "
            "VALUES (42, ?, ?, NULL, ?, ?, ?)",
            [
                (101, 100, "other", "{}", 0),
                (102, 200, "video", '{"duration": 2}', 0),
                (103, 300, "other", "{}", 1),
                (104, 400, "video", '{"round_message":false}', 0),
                (105, 500, "video", '{"duration": 2}', 0),
                (106, 150, "other", "{}", 0),
                (107, 550, "other", "{}", 0),
            ],
        )
        conn.execute(
            "INSERT INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts, terminal) "
            "VALUES ('media_metadata', 42, 107, 1, 3, 1)"
        )

    with write_transaction(conn):
        first = repair_media_metadata_hydration_jobs(conn, due_at=900, max_jobs=2)
    assert first.has_more is True
    assert first.next_contact_other_cursor == HydrationRepairCursor(550, 42, 107)
    assert first.next_video_cursor == HydrationRepairCursor(500, 42, 105)
    assert conn.execute(
        "SELECT message_id FROM hydration_jobs WHERE kind = 'media_metadata' AND terminal = 0 "
        "ORDER BY message_sent_at DESC"
    ).fetchall() == [(105,)]

    with write_transaction(conn):
        second = repair_media_metadata_hydration_jobs(
            conn,
            due_at=901,
            max_jobs=2,
            contact_other_cursor=first.next_contact_other_cursor,
            video_cursor=first.next_video_cursor,
        )
    assert second.has_more is True
    with write_transaction(conn):
        third = repair_media_metadata_hydration_jobs(
            conn,
            due_at=902,
            max_jobs=2,
            contact_other_cursor=second.next_contact_other_cursor,
            video_cursor=second.next_video_cursor,
        )
    assert third.has_more is False
    assert conn.execute(
        "SELECT message_id FROM hydration_jobs WHERE kind = 'media_metadata' AND terminal = 0 "
        "ORDER BY message_sent_at DESC"
    ).fetchall() == [(105,), (102,), (106,), (101,)]
    assert conn.execute("SELECT due_at, attempts, terminal FROM hydration_jobs WHERE message_id = 107").fetchone() == (
        1,
        3,
        1,
    )
    with write_transaction(conn):
        fourth = repair_media_metadata_hydration_jobs(
            conn,
            due_at=903,
            max_jobs=2,
            contact_other_cursor=third.next_contact_other_cursor,
            video_cursor=third.next_video_cursor,
        )
    assert fourth.has_more is False

    for index_name in (
        "idx_messages_media_unresolved_contact_other",
        "idx_messages_media_unresolved_video",
    ):
        row = cast(tuple[str], conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (index_name,)).fetchone())
        sql = row[0]
        assert "WHERE" in sql


def test_media_metadata_repair_plan_uses_both_partial_indexes_without_sort(conn: sqlite3.Connection) -> None:
    selection = (
        "SELECT 'media_metadata', m.dialog_id, m.message_id, 900, 0, 0, m.sent_at, 0 "
        f"{_REPAIR_MEDIA_METADATA_CONTACT_OTHER_SQL} "
        "UNION ALL "
        "SELECT 'media_metadata', m.dialog_id, m.message_id, 900, 0, 0, m.sent_at, 0 "
        f"{_REPAIR_MEDIA_METADATA_VIDEO_SQL} "
        "ORDER BY 7 DESC, 2, 3 LIMIT 2"
    )
    plan = cast(list[tuple[object, ...]], conn.execute("EXPLAIN QUERY PLAN " + selection).fetchall())
    details = " ".join(str(row[3]) for row in plan)
    assert "idx_messages_media_unresolved_contact_other" in details
    assert "idx_messages_media_unresolved_video" in details
    assert "SCAN messages" not in details
    assert "USE TEMP B-TREE" not in details


def test_historical_transcription_repair_and_dialog_reconciliation_admit_voice_and_round_video(
    conn: sqlite3.Connection,
) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload) "
            "VALUES (42, ?, ?, NULL, ?, ?)",
            [
                (96, 96, "video", '{"round_message":true}'),
                (97, 97, "voice", "{}"),
                (98, 98, "video", '{"round_message":false}'),
            ],
        )

    with write_transaction(conn):
        repair = repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=300)
    assert conn.execute("SELECT message_id FROM hydration_jobs ORDER BY message_id").fetchall() == [(96,), (97,)]
    assert conn.execute("SELECT DISTINCT priority FROM hydration_jobs").fetchall() == [
        (int(HydrationPriority.BACKFILL),)
    ]
    with write_transaction(conn):
        conn.execute("DELETE FROM hydration_jobs")

    with write_transaction(conn):
        reconcile_fact_hydration_jobs_for_dialog(conn, 42, due_at=901)
    assert conn.execute("SELECT message_id FROM hydration_jobs ORDER BY message_id").fetchall() == [(96,), (97,)]


@pytest.mark.parametrize(
    ("media_kind", "media_payload"),
    [
        ("voice", "{}"),
        ("voice", "{ }"),
        ("video", '{"round_message":true}'),
        ("video", '{"round_message": true}'),
        ("video", '{"duration":12, "round_message": true}'),
        ("video", '{"round_message": true, "duration":12}'),
        ("video", '{"round_message":false,"round_message":true}'),
        ("video", '{"round_message":true,"round_message":false}'),
        ("video", '{"round_message":true,"round_message":NaN}'),
        ("video", '{"meta":{"ok":true,"ok":NaN},"round_message":true}'),
        ("video", '{"round_message":false}'),
        ("video", "{}"),
        ("video", '{"round_message":"true"}'),
        ("video", '{"round_message":1}'),
        ("audio", "{}"),
        ("other", "{}"),
        ("video", "not-json"),
        ("voice", '{"duration":NaN}'),
        ("voice", '{"voice":true,"voice":NaN}'),
        ("video", "[]"),
        ("video", "true"),
        ("voice", None),
        (None, None),
    ],
)
def test_sql_transcribable_media_predicate_matches_pair_adapter(
    conn: sqlite3.Connection, media_kind: str | None, media_payload: str | None
) -> None:
    with write_transaction(conn):
        conn.execute("CREATE TEMP TABLE media_candidates(media_kind TEXT, media_payload TEXT)")
        conn.execute("INSERT INTO media_candidates VALUES (?, ?)", (media_kind, media_payload))
    sql_row = cast(
        tuple[object] | None,
        conn.execute(f"SELECT {_TRANSCRIBABLE_MEDIA_SQL} FROM media_candidates m").fetchone(),
    )
    assert sql_row is not None
    sql_result = sql_row[0]

    assert bool(sql_result) is _is_transcribable_media_pair(media_kind, media_payload)


def test_transcription_repair_accepts_noncanonical_json_and_preflight_stays_eligible(
    conn: sqlite3.Connection,
) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload) "
            "VALUES (42, 101, 101, NULL, 'video', '{\"duration\":12, \"round_message\": true}')"
        )

    with write_transaction(conn):
        first = repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=1)
    assert first.has_more is False
    assert transcription_hydration_eligible(conn, 42, 101)
    with write_transaction(conn):
        second = repair_transcription_hydration_jobs(conn, due_at=901, max_jobs=1)
    assert second.has_more is False
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (1,)


@pytest.mark.parametrize(
    "media_kind, media_payload, expected",
    [("voice", "{}", True), ("video", '{"round_message":true}', True), ("video", "{}", False)],
)
def test_authoritative_transcription_applies_only_to_transcribable_media(
    conn: sqlite3.Connection, media_kind: str, media_payload: str, expected: bool
) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(98, text=None, media_kind=media_kind, media_payload=media_payload)],
        )

    with write_transaction(conn):
        applied = apply_message_transcription(
            conn, 42, 98, transcribed_text="round words", transcription_id=7, received_at=100
        )
    assert applied is expected
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions").fetchone() == ((1,) if expected else (0,))


def test_staged_transcription_is_removed_when_plain_video_materializes(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        assert stage_message_transcription(
            conn, 42, 99, transcribed_text="staged speech", transcription_id=8, received_at=100
        )
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(99, text="caption", media_kind="video", media_payload='{"duration":12}')],
        )

    assert conn.execute("SELECT text FROM messages WHERE message_id=99").fetchone() == ("caption",)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE message_id=99").fetchone() == (
        stem_text("caption"),
    )
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)


def test_staged_transcription_overlays_round_video_materialization(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        assert stage_message_transcription(
            conn, 42, 100, transcribed_text="round speech", transcription_id=9, received_at=100
        )
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [_message(100, text="caption", media_kind="video", media_payload='{"round_message":true}')],
        )

    assert conn.execute("SELECT text FROM messages WHERE message_id=100").fetchone() == ("round speech",)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE message_id=100").fetchone() == (
        stem_text("round speech"),
    )
    assert conn.execute("SELECT text, transcription_id FROM message_transcriptions").fetchone() == (
        "round speech",
        9,
    )
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)


def test_transcription_repair_is_bounded_idempotent_and_newest_first(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload) "
            "VALUES (42, ?, ?, NULL, 'voice', '{}')",
            ((message_id, message_id) for message_id in range(1, 506)),
        )

    with write_transaction(conn):
        first = repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=300)
    assert first.has_more is True
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs WHERE kind = 'transcription'").fetchone() == (300,)
    assert conn.execute("SELECT MIN(message_id), MAX(message_id) FROM hydration_jobs").fetchone() == (206, 505)
    assert conn.execute(
        "SELECT due_at, attempts, priority, message_sent_at, terminal FROM hydration_jobs WHERE message_id = 505"
    ).fetchone() == (900, 0, 0, 505, 0)

    with write_transaction(conn):
        second = repair_transcription_hydration_jobs(conn, due_at=901, max_jobs=300, cursor=first.next_cursor)
    assert second.has_more is False
    with write_transaction(conn):
        third = repair_transcription_hydration_jobs(conn, due_at=902, max_jobs=300, cursor=second.next_cursor)
    assert third.has_more is False
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs WHERE kind = 'transcription'").fetchone() == (505,)


def test_transcription_repair_has_more_uses_raw_page_lookahead(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload) "
            "VALUES (42, ?, ?, NULL, 'voice', '{}')",
            ((message_id, message_id) for message_id in range(1, 3)),
        )

    def traced_repair(
        max_jobs: int, cursor: HydrationRepairCursor | None = None
    ) -> tuple[TranscriptionHydrationRepair, list[str]]:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            with write_transaction(conn):
                result = repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=max_jobs, cursor=cursor)
        finally:
            conn.set_trace_callback(None)
        executable = [
            statement
            for statement in statements
            if statement.lstrip().split(maxsplit=1)[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK", "PRAGMA"}
        ]
        return result, executable

    first, first_statements = traced_repair(max_jobs=1)
    assert first.has_more is True
    assert len(first_statements) == 2

    second, second_statements = traced_repair(max_jobs=1, cursor=first.next_cursor)
    assert second.has_more is False
    assert len(second_statements) == 4

    third, third_statements = traced_repair(max_jobs=10, cursor=second.next_cursor)
    assert third.has_more is False
    assert len(third_statements) == 3
    assert all("LIMIT" in sql for sql in third_statements)
    assert all("SELECT 1" not in sql for sql in third_statements)


def test_transcription_repair_excludes_ineligible_and_queued_messages(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.execute("INSERT INTO synced_dialogs(dialog_id, status) VALUES (43, 'access_lost')")
        conn.execute("INSERT INTO full_history_enrollment(dialog_id, enabled, updated_at) VALUES (43, 1, 1)")
        conn.executemany(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload, is_deleted, out) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
            [
                (42, 1, 10, "voice", "{}", 0, 0),  # eligible inbound, transcript below
                (42, 2, 20, "voice", "{}", 0, 1),  # eligible outbound, terminal job below
                (42, 3, 30, "voice", "{}", 1, 0),  # deleted
                (42, 4, 40, "other", "{}", 0, 0),  # not transcribable
                (43, 5, 50, "voice", "{}", 0, 0),  # inactive dialog
                (42, 6, 60, "voice", "{}", 0, 0),  # eligible inbound
                (42, 7, 70, "voice", "{}", 0, 1),  # eligible outbound
                (42, 8, 80, "video", '{"round_message":true}', 0, 0),  # round, transcript below
                (42, 9, 90, "video", '{"round_message":true}', 0, 0),  # round, terminal job below
                (42, 10, 100, "video", '{"round_message":true}', 1, 0),  # deleted round
                (43, 11, 110, "video", '{"round_message":true}', 0, 0),  # inactive round
                (42, 12, 120, "video", '{"round_message":true}', 0, 0),  # eligible round
            ],
        )
        conn.execute(
            "INSERT INTO message_transcriptions(dialog_id, message_id, text, transcription_id, received_at) "
            "VALUES (42, 1, 'already', 1, 1)"
        )
        conn.execute(
            "INSERT INTO message_transcriptions(dialog_id, message_id, text, transcription_id, received_at) "
            "VALUES (42, 8, 'already round', 8, 1)"
        )
        conn.execute(
            "INSERT INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts, terminal) "
            "VALUES ('transcription', 42, 2, 1, 4, 1)"
        )
        conn.execute(
            "INSERT INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts, terminal) "
            "VALUES ('transcription', 42, 9, 1, 4, 1)"
        )

    with write_transaction(conn):
        repair = repair_transcription_hydration_jobs(conn, due_at=100, max_jobs=300)

    assert repair.has_more is False
    assert conn.execute(
        "SELECT dialog_id, message_id, terminal FROM hydration_jobs ORDER BY message_id"
    ).fetchall() == [
        (42, 2, 1),
        (42, 6, 0),
        (42, 7, 0),
        (42, 9, 1),
        (42, 12, 0),
    ]


def test_transcription_repair_plan_uses_partial_voice_index(conn: sqlite3.Connection) -> None:
    plan = cast(
        list[tuple[object, ...]],
        conn.execute(
            "EXPLAIN QUERY PLAN SELECT m.message_id "
            f"{_REPAIR_TRANSCRIPTION_CANDIDATES_FROM_SQL} "
            "ORDER BY m.sent_at DESC, m.dialog_id, m.message_id LIMIT 300"
        ).fetchall(),
    )
    details = " ".join(str(row[3]).replace("USING COVERING INDEX", "USING INDEX") for row in plan)
    assert "USING INDEX idx_messages_transcribable_undeleted_sent" in details
    assert "USE TEMP B-TREE" not in details
    assert "SCAN messages" not in details


def test_transcription_repair_rolls_back_without_leaving_queue_rows(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO messages(dialog_id, message_id, sent_at, text, media_kind, media_payload) "
            "VALUES (42, 8, 8, NULL, 'voice', '{}')"
        )

    with pytest.raises(RuntimeError, match="abort"):
        with write_transaction(conn):
            repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=1)
            raise RuntimeError("abort")
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)

    with write_transaction(conn):
        repair = repair_transcription_hydration_jobs(conn, due_at=901, max_jobs=1)
    assert repair.has_more is False


@pytest.mark.parametrize(
    ("media_kind", "media_payload"),
    [(None, None), ("photo", "{}"), ("contact", '{"phone_number":"1"}')],
)
def test_message_persistence_removes_job_for_resolved_or_missing_media(
    conn: sqlite3.Connection, media_kind: str | None, media_payload: str | None
) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts) "
            "VALUES ('media_metadata', 42, 91, 100, 2)"
        )
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(91, text=None, media_kind=media_kind, media_payload=media_payload)])
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)


@pytest.mark.parametrize("status", ["not_synced", "own_only", "fragment", "access_lost"])
def test_message_persistence_does_not_enqueue_inactive_dialogs(conn: sqlite3.Connection, status: str) -> None:
    _make_hydration_eligible(conn, status=status)
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(92, text=None, media_kind="other", media_payload="{}")])
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (0,)


def test_persist_transcribed_text_refreshes_fts_without_version_history(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(12, text=None)])
    with write_transaction(conn):
        assert (
            persist_transcribed_text(
                conn,
                42,
                12,
                old_text=None,
                transcribed_text="voice words",
            )
            is True
        )
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=12").fetchone() == ("voice words",)
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE dialog_id=42 AND message_id=12").fetchone() == (0,)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=12").fetchone() == (
        stem_text("voice words"),
    )
    with write_transaction(conn):
        assert (
            persist_transcribed_text(
                conn,
                42,
                12,
                old_text="voice words",
                transcribed_text="voice words",
            )
            is False
        )
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE dialog_id=42 AND message_id=12").fetchone() == (0,)


def test_message_transcription_is_applied_by_canonical_bundle_writer(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        upsert_message_transcription(conn, 42, 14, transcribed_text="voice words", transcription_id=14, received_at=400)
        insert_messages_with_fts(conn, [_message(14, text="caption", media_kind="voice", media_payload="{}")])
        insert_messages_with_fts(conn, [_message(14, text=None, media_kind="voice", media_payload="{}")])

    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=14").fetchone() == ("voice words",)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=14").fetchone() == (
        stem_text("voice words"),
    )
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions").fetchone() == (1,)


def test_existing_transcription_survives_voice_reimport(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        upsert_message_transcription(conn, 42, 15, transcribed_text="voice words", transcription_id=15, received_at=400)
        insert_messages_with_fts(conn, [_message(15, text="caption", media_kind="voice", media_payload="{}")])
        insert_messages_with_fts(conn, [_message(15, text=None, media_kind="voice", media_payload="{}")])
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=15").fetchone() == ("voice words",)


def test_unrelated_media_caption_can_be_removed_on_reimport(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(16, text="caption", media_kind="photo", media_payload="{}")])
        insert_messages_with_fts(conn, [_message(16, text=None, media_kind="photo", media_payload="{}")])
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=16").fetchone() == (None,)


def test_mark_message_deleted_is_idempotent_and_retains_text(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(13, text="retain me")])
    with write_transaction(conn):
        assert mark_message_deleted(conn, 42, 13, 500) is True
    with write_transaction(conn):
        assert mark_message_deleted(conn, 42, 13, 600) is False
    assert conn.execute(
        "SELECT text, is_deleted, deleted_at FROM messages WHERE dialog_id=42 AND message_id=13"
    ).fetchone() == (
        "retain me",
        1,
        500,
    )
    assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE dialog_id=42 AND message_id=13").fetchone() == (0,)


def test_find_unique_nonchannel_message_dialogs_requires_one_policy_match(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.execute("INSERT INTO dialogs(dialog_id, type) VALUES (42, 'user'), (43, 'user')")
        conn.execute("INSERT INTO entities(id, type, updated_at) VALUES (42, 'user', 1), (43, 'user', 1)")
        insert_messages_with_fts(conn, [_message(13, text="one")])
    assert find_unique_nonchannel_message_dialogs(conn, [13]) == {13: 42}
    with write_transaction(conn):
        duplicate = replace(
            _message(13, text="two"),
            message=replace(_message(13, text="two").message, dialog_id=43, sender_id=43),
        )
        insert_messages_with_fts(conn, [duplicate])
    assert find_unique_nonchannel_message_dialogs(conn, [13]) == {}


def test_list_undeleted_message_ids_uses_strict_cutoff(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(
            conn,
            [
                _message(20, text="before", sent_at=99),
                _message(21, text="at cutoff", sent_at=100),
                _message(22, text="after", sent_at=101),
                _message(23, text="deleted", sent_at=98),
            ],
        )
        assert mark_message_deleted(conn, 42, 23, 600) is True
    assert list_undeleted_message_ids(conn, 42, 100) == (20,)


def test_repository_writes_rollback_with_caller_transaction(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        _seed_human_dm(conn)
        insert_messages_with_fts(conn, [_message(30, text="before")])
    with pytest.raises(RuntimeError, match="abort"):
        with write_transaction(conn):
            assert (
                persist_edited_message(conn, _message(30, text="after"), old_text="before", edit_date=700).version == 1
            )
            raise RuntimeError("abort")
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=30").fetchone() == ("before",)
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE dialog_id=42 AND message_id=30").fetchone() == (0,)


@pytest.mark.parametrize(
    "media_kind,candidates_sql,index_name",
    [
        ("voice", _REPAIR_TRANSCRIPTION_CANDIDATES_FROM_SQL, "idx_messages_transcribable_undeleted_sent"),
        ("contact", _REPAIR_MEDIA_METADATA_CONTACT_OTHER_SQL, "idx_messages_media_unresolved_contact_other"),
        ("video", _REPAIR_MEDIA_METADATA_VIDEO_SQL, "idx_messages_media_unresolved_video"),
    ],
)
def test_hydration_repair_bounds_terminal_prefix_and_later_equal_time_seek(  # noqa: PLR0915
    conn: sqlite3.Connection, media_kind: str, candidates_sql: str, index_name: str
) -> None:
    _make_hydration_eligible(conn)
    total = 6_000
    payload = '{"duration":1}' if media_kind == "video" else "{}"
    kind = "transcription" if media_kind == "voice" else "media_metadata"
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES (42,?,10,?,?)",
            ((identifier, media_kind, payload) for identifier in range(1, total + 1)),
        )
        conn.executemany(
            "INSERT INTO hydration_jobs(kind,dialog_id,message_id,due_at,attempts,priority,terminal) "
            "VALUES (?,42,?,1,4,1,1)",
            ((kind, identifier) for identifier in range(1, total - 9)),
        )

    def repair(cursor: HydrationRepairCursor | None, budget: int) -> tuple[bool, HydrationRepairCursor | None]:
        if media_kind == "voice":
            transcription = repair_transcription_hydration_jobs(conn, due_at=900, max_jobs=budget, cursor=cursor)
            return transcription.has_more, transcription.next_cursor
        media = repair_media_metadata_hydration_jobs(
            conn,
            due_at=900,
            max_jobs=budget,
            contact_other_cursor=cursor if media_kind == "contact" else None,
            video_cursor=cursor if media_kind == "video" else None,
        )
        return media.has_more, media.next_contact_other_cursor if media_kind == "contact" else media.next_video_cursor

    for incoming in (None, HydrationRepairCursor(10, 42, total - 20)):
        steps = 0
        statements: list[str] = []

        def progress() -> int:
            nonlocal steps
            steps += 1
            return int(steps > 15_000)

        conn.set_progress_handler(progress, 1)
        conn.set_trace_callback(statements.append)
        try:
            with write_transaction(conn):
                has_more, next_cursor = repair(incoming, 64)
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)
        assert steps < 15_000
        assert next_cursor == HydrationRepairCursor(10, 42, 64 if incoming is None else total)
        assert has_more is (incoming is None)
        if incoming is not None:
            selections = [s for s in statements if s.startswith("SELECT m.sent_at") and index_name in s]
            bounded_seek = False
            for selection in selections:
                plan = cast(list[tuple[object, ...]], conn.execute("EXPLAIN QUERY PLAN " + selection).fetchall())
                details = " ".join(str(row[3]).replace("USING COVERING INDEX", "USING INDEX") for row in plan)
                assert "SEARCH m USING INDEX " + index_name in details
                assert "USE TEMP B-TREE" not in details
                bounded_seek |= any(
                    all(
                        term in str(row[3])
                        for term in (index_name, "SEARCH m", "sent_at=?", "dialog_id=?", "message_id>?")
                    )
                    for row in plan
                )
            assert bounded_seek, "expected bounded seek using the partial index"

    # Even a page containing only terminal jobs must advance until older missing work is reached.
    cursor = None
    for _ in range(total // 256 + 2):
        with write_transaction(conn):
            has_more, cursor = repair(cursor, 256)
        if not has_more:
            break
    assert has_more is False
    assert cursor == HydrationRepairCursor(10, 42, total)
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs WHERE kind=? AND terminal=0", (kind,)).fetchone() == (10,)
    assert conn.execute(
        "SELECT due_at,attempts,priority,terminal FROM hydration_jobs WHERE kind=? AND message_id=1", (kind,)
    ).fetchone() == (1, 4, 1, 1)


def test_hydration_raw_seek_crosses_equal_peer_and_older_time_without_skips(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at,media_kind,media_payload) VALUES (?,?,?,'voice','{}')",
            [(42, 1, 10), (42, 2, 10), (43, 1, 10), (43, 2, 10), (42, 3, 9), (42, 4, 9)],
        )
    page = _repair_raw_page(conn, _REPAIR_TRANSCRIPTION_CANDIDATES_FROM_SQL, HydrationRepairCursor(10, 42, 1), 4)
    assert page == [(10, 42, 2), (10, 43, 1), (10, 43, 2), (9, 42, 3)]
    assert _repair_raw_page(conn, _REPAIR_TRANSCRIPTION_CANDIDATES_FROM_SQL, HydrationRepairCursor(*page[-1]), 4) == [
        (9, 42, 4)
    ]


def test_delayed_bundles_cannot_overwrite_edits_or_resurrect_deletions(conn: sqlite3.Connection) -> None:
    original = replace(_message(90, text="original"), observation_order=1)
    edited = replace(_message(90, text="edited"), observation_order=3)
    edited = replace(edited, message=replace(edited.message, edit_date=200))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [original])
        insert_messages_with_fts(conn, [edited])
        insert_messages_with_fts(conn, [replace(original, observation_order=4)])
    assert read_message_text(conn, 42, 90).text == "edited"
    with write_transaction(conn):
        mark_message_deleted(conn, 42, 90, 300)
        mark_message_deleted(conn, 42, 91, 300)
        insert_messages_with_fts(conn, [replace(edited, observation_order=100), _message(91, text="late")])
    assert conn.execute("SELECT is_deleted,text FROM messages WHERE dialog_id=42 AND message_id=90").fetchone() == (
        1,
        "edited",
    )
    assert not read_message_text(conn, 42, 91).found
    assert conn.execute(
        "SELECT COUNT(*) FROM messages_fts WHERE dialog_id=42 AND message_id IN (90,91)"
    ).fetchone() == (0,)


def test_mutable_bundle_order_precedes_source_rank(conn: sqlite3.Connection) -> None:
    original = _message(904, text="reply")
    realtime = replace(original, observation_order=1, message=replace(original.message, reply_to_msg_id=0))
    delta = replace(realtime, observation_order=2, message=replace(realtime.message, reply_to_msg_id=5))
    equal_order_lower_rank = replace(delta, observation_order=2, message=replace(delta.message, reply_to_msg_id=6))
    stale_order_higher_rank = replace(delta, observation_order=1, message=replace(delta.message, reply_to_msg_id=7))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [realtime], reaction_source=ReactionAggregateSource.REALTIME_MESSAGE)
        insert_messages_with_fts(conn, [delta], reaction_source=ReactionAggregateSource.DELTA)
        insert_messages_with_fts(conn, [equal_order_lower_rank], reaction_source=ReactionAggregateSource.BACKGROUND)
        insert_messages_with_fts(conn, [stale_order_higher_rank], reaction_source=ReactionAggregateSource.RAW_UPDATE)

    assert conn.execute("SELECT reply_to_msg_id FROM messages WHERE dialog_id=42 AND message_id=904").fetchone() == (5,)
    assert conn.execute(
        "SELECT observation_order,source_rank FROM message_observations WHERE dialog_id=42 AND message_id=904"
    ).fetchone() == (2, ReactionAggregateSource.DELTA.rank)


def test_same_caption_edit_persists_full_bundle_without_version(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        original = _message(92, text="same", media_kind="video", media_payload='{"duration":12}')
        insert_messages_with_fts(conn, [original])
        edited = replace(
            original,
            message=replace(original.message, edit_date=200, reply_to_msg_id=10, media_payload='{"duration":24}'),
        )
        assert persist_edited_message(conn, edited, old_text="same", edit_date=200).version is None
    assert conn.execute(
        "SELECT edit_date,reply_to_msg_id,media_payload FROM messages WHERE message_id=92"
    ).fetchone() == (200, 10, '{"duration":24}')
    assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE message_id=92").fetchone() == (0,)


def test_fts_repair_handles_missing_keys_masked_by_duplicates_and_deleted(conn: sqlite3.Connection) -> None:
    from mcp_telegram.fts import DELETE_FTS_SQL, backfill_fts_index

    with write_transaction(conn):
        insert_messages_with_fts(
            conn, [_message(93, text="live"), _message(94, text="missing"), _message(95, text="deleted")]
        )
        conn.execute(DELETE_FTS_SQL, (42, 94))
        mark_message_deleted(conn, 42, 95, 300)
        conn.execute("INSERT INTO messages_fts(dialog_id,message_id,stemmed_text) VALUES(42,93,'duplicate')")
        conn.execute("INSERT INTO messages_fts(dialog_id,message_id,stemmed_text) VALUES(42,95,'deleted')")
    assert backfill_fts_index(conn) == 1
    assert conn.execute("SELECT dialog_id,message_id FROM messages_fts ORDER BY message_id").fetchall() == [
        (42, 93),
        (42, 94),
    ]
    assert backfill_fts_index(conn) == 0
    plan = cast(
        list[tuple[int, int, int, str]], conn.execute("EXPLAIN QUERY PLAN " + DELETE_FTS_SQL, (42, 93)).fetchall()
    )
    assert any("VIRTUAL TABLE INDEX" in row[3] and "=" in row[3] for row in plan)


def test_hydration_rejects_observation_started_before_newer_message(conn: sqlite3.Connection) -> None:
    cell = ScopeCell()
    assert cell.publish(TelegramAuthScope(1, 42, 2, 99))
    scope = cell.capture()
    assert scope is not None
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (42,'synced')")
        conn.execute("INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES (42,1,1)")
        old_order = allocate_observation_order(conn)
        boundary = allocate_observation_boundary(conn, ReactionAggregateSource.HISTORY)
        new_order = allocate_observation_order(conn)
        insert_messages_with_fts(conn, [replace(_message(96, text="newer"), observation_order=new_order)])
        assert (
            persist_received_messages(
                conn,
                [ReceivedMessage(_message(96, text="old"), False)],
                scope=scope,
                claim_scope=cell.claim,
                observation_order=old_order,
                reaction_boundary=boundary,
            )
            == 0
        )
        assert (
            apply_message_transcription_if_absent(
                conn,
                42,
                96,
                transcribed_text="oldvoice",
                transcription_id=1,
                received_at=1,
                observation_order=old_order,
            )
            == "not_applied"
        )
    assert read_message_text(conn, 42, 96).text == "newer"
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions WHERE message_id=96").fetchone() == (0,)


def test_migration_helper_rolls_back_ddl_on_failure(tmp_path: Path) -> None:
    from mcp_telegram.sync_db import _apply_migration

    path = tmp_path / "interrupted.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY,applied_at INTEGER)")
    db.execute("CREATE TABLE retained(value TEXT)")
    db.execute("INSERT INTO retained VALUES ('keep')")
    db.commit()
    with pytest.raises(sqlite3.OperationalError):
        _apply_migration(
            db, 79, 80, ["ALTER TABLE retained ADD COLUMN observation_order INTEGER", "INSERT INTO absent VALUES (1)"]
        )
    db.close()
    db = sqlite3.connect(path)
    rows = cast(list[tuple[int, str, str, int, str | None, int]], db.execute("PRAGMA table_info(retained)").fetchall())
    assert [r[1] for r in rows] == ["value"]
    _apply_migration(db, 79, 80, ["ALTER TABLE retained ADD COLUMN observation_order INTEGER"])
    assert db.execute("SELECT value FROM retained").fetchone() == ("keep",)
    db.close()


def test_same_second_delayed_observation_cannot_replace_newer_bundle(conn: sqlite3.Connection) -> None:
    from mcp_telegram.observation_order import allocate_observation_order

    older = allocate_observation_order(conn)
    newer = allocate_observation_order(conn)
    base = _message(97, text="newer")
    base = replace(base, message=replace(base.message, edit_date=500))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [replace(base, observation_order=newer)])
        insert_messages_with_fts(
            conn, [replace(base, observation_order=older, message=replace(base.message, text="delayed"))]
        )
    assert read_message_text(conn, 42, 97).text == "newer"


def test_missing_current_version_respects_observation_order(conn: sqlite3.Connection) -> None:
    current = replace(_message(98, text="current"), observation_order=30)
    delayed = replace(current, observation_order=10, message=replace(current.message, text="stale", edit_date=200))
    later = replace(delayed, observation_order=40, message=replace(delayed.message, text="later"))
    with write_transaction(conn):
        assert insert_messages_with_fts(conn, [current]).accepted_count == 1
        assert insert_messages_with_fts(conn, [delayed]).accepted_count == 0
        assert read_message_text(conn, 42, 98).text == "current"
        assert insert_messages_with_fts(conn, [later]).accepted_count == 1
    assert read_message_text(conn, 42, 98).text == "later"


def test_reinspection_corrects_topic_but_respects_newer_edit_and_deletion(conn: sqlite3.Connection) -> None:
    old = _message(98, text="old")
    old = replace(old, observation_order=10, message=replace(old.message, forum_topic_id=1, edit_date=100))
    corrected = replace(old, observation_order=20, message=replace(old.message, forum_topic_id=55))
    newer = replace(
        corrected, observation_order=30, message=replace(corrected.message, forum_topic_id=77, edit_date=200)
    )
    with write_transaction(conn):
        insert_messages_with_fts(conn, [old])
        insert_messages_with_fts(conn, [corrected])
        assert conn.execute("SELECT forum_topic_id FROM messages WHERE dialog_id=42 AND message_id=98").fetchone() == (
            55,
        )
        insert_messages_with_fts(conn, [newer])
        insert_messages_with_fts(conn, [replace(corrected, observation_order=40)])
        assert conn.execute("SELECT forum_topic_id FROM messages WHERE dialog_id=42 AND message_id=98").fetchone() == (
            77,
        )
        conn.execute("UPDATE messages SET is_deleted=1 WHERE dialog_id=42 AND message_id=98")
        insert_messages_with_fts(conn, [replace(corrected, observation_order=50)])
        assert conn.execute(
            "SELECT forum_topic_id,is_deleted FROM messages WHERE dialog_id=42 AND message_id=98"
        ).fetchone() == (77, 1)


def test_newer_telegram_version_preserves_later_observation_order(conn: sqlite3.Connection) -> None:
    old = _message(98, text="old")
    old_version = replace(old, observation_order=30, message=replace(old.message, edit_date=100))
    new_version = replace(
        old_version, observation_order=10, message=replace(old_version.message, text="new", edit_date=200)
    )
    stale_same_version = replace(new_version, observation_order=20, message=replace(new_version.message, text="stale"))
    later_same_version = replace(new_version, observation_order=40, message=replace(new_version.message, text="latest"))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [old_version])
        assert insert_messages_with_fts(conn, [new_version]).accepted_count == 1
        assert insert_messages_with_fts(conn, [stale_same_version]).accepted_count == 0
        assert read_message_text(conn, 42, 98).text == "new"
        assert conn.execute(
            "SELECT observation_order FROM message_observations WHERE dialog_id=42 AND message_id=98"
        ).fetchone() == (30,)
        assert insert_messages_with_fts(conn, [later_same_version]).accepted_count == 1
    assert read_message_text(conn, 42, 98).text == "latest"


@pytest.mark.parametrize("dialog_id", [42, -42])
def test_peerless_deletion_blocks_unknown_nonchannel_body_but_not_channel(
    conn: sqlite3.Connection, dialog_id: int
) -> None:
    unknown = replace(
        _message(901, text="late"), message=replace(_message(901, text="late").message, dialog_id=dialog_id)
    )
    channel = replace(unknown, message=replace(unknown.message, dialog_id=-1000000000042))
    with write_transaction(conn):
        assert record_nonchannel_deletions(conn, [901, 901, 0, -1, True], 100) == (901,)
        assert insert_messages_with_fts(conn, [unknown]).accepted_count == 0
        assert insert_messages_with_fts(conn, [channel]).accepted_count == 1
        assert not stage_message_transcription(
            conn, dialog_id, 901, transcribed_text="late voice", transcription_id=1, received_at=200
        )
    assert conn.execute("SELECT dialog_id,message_id FROM messages").fetchall() == [(-1000000000042, 901)]
    assert conn.execute("SELECT dialog_id,message_id FROM messages_fts").fetchall() == [(-1000000000042, 901)]
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions").fetchone() == (0,)


def test_peerless_deletion_is_terminal_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "peerless.db"
    ensure_sync_schema(path)
    first = _open_sync_db(path)
    try:
        enable_runtime_writes(first)
        with write_transaction(first):
            record_nonchannel_deletions(first, [902], 100)
    finally:
        first.close()
    second = _open_sync_db(path)
    try:
        enable_runtime_writes(second)
        with write_transaction(second):
            record_nonchannel_deletions(second, [902], 200)
            assert insert_messages_with_fts(second, [_message(902, text="late")]).accepted_count == 0
        assert second.execute("SELECT message_id,deleted_at FROM nonchannel_message_deletions").fetchone() == (902, 100)
    finally:
        second.close()


def test_peerless_deletion_rejects_all_hydration_fact_paths(conn: sqlite3.Connection) -> None:
    from mcp_telegram.messages.sqlite_hydration import apply_message_transcription_if_absent
    from mcp_telegram.observation_order import hydration_observation_current

    cell = ScopeCell()
    assert cell.publish(TelegramAuthScope(1, 42, 2, 99))
    scope = cell.capture()
    assert scope is not None
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=42 WHERE singleton=1")
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (42,'synced')")
        conn.execute("INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES (42,1,1)")
        insert_messages_with_fts(conn, [_message(903, text=None, media_kind="voice", media_payload="{}")])
        record_nonchannel_deletions(conn, [903], 100)
        order = allocate_observation_order(conn)
        boundary = allocate_observation_boundary(conn, ReactionAggregateSource.HISTORY)
        assert not hydration_observation_current(conn, 42, 903, 1000)
        assert (
            persist_received_messages(
                conn,
                [ReceivedMessage(_message(903, text="late"), False)],
                scope=scope,
                claim_scope=cell.claim,
                observation_order=order,
                reaction_boundary=boundary,
            )
            == 0
        )
        assert not apply_message_transcription(
            conn, 42, 903, transcribed_text="late", transcription_id=1, received_at=200
        )
        assert (
            apply_message_transcription_if_absent(
                conn, 42, 903, transcribed_text="late", transcription_id=1, received_at=200, observation_order=1000
            )
            == "not_applied"
        )
    assert conn.execute("SELECT COUNT(*) FROM message_transcriptions").fetchone() == (0,)
    assert conn.execute("SELECT text FROM messages WHERE dialog_id=42 AND message_id=903").fetchone() == (None,)
    assert conn.execute("SELECT deleted_at FROM nonchannel_message_deletions WHERE message_id=903").fetchone() == (100,)


def test_nonchannel_peer_classifier_matches_telethon_namespace() -> None:
    from telethon import utils
    from telethon.tl import types

    from mcp_telegram.own_only_contracts import is_channel_peer_id

    for peer in (types.PeerUser(42), types.PeerChat(42), types.PeerChannel(42)):
        marked_id = cast(int, utils.get_peer_id(peer))
        assert is_channel_peer_id(marked_id) == (utils.resolve_id(marked_id)[1] is types.PeerChannel)


def test_peerless_known_message_lookup_is_indexed(conn: sqlite3.Connection) -> None:
    rows = cast(
        list[tuple[int, int, int, str]],
        conn.execute(
            "EXPLAIN QUERY PLAN SELECT message_id,dialog_id FROM messages WHERE message_id IN (?) AND dialog_id >= -1000000000000 AND is_deleted=0",
            (904,),
        ).fetchall(),
    )
    assert any("idx_messages_nonchannel_message_id" in row[3] for row in rows)


def test_known_peer_deletion_survives_restart_without_body_or_enrollment(tmp_path: Path) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mcp_telegram.activity_sync import _persist_own_message_rows
    from mcp_telegram.event_handlers import _DeletedMessagesEvent

    path = tmp_path / "known_peer.db"
    ensure_sync_schema(path)
    channel_id = -1000000000044
    first = _open_sync_db(path)
    try:
        enable_runtime_writes(first)
        manager = event_manager(MagicMock(), first, asyncio.Event())
        asyncio.run(
            manager.on_message_deleted(
                cast(_DeletedMessagesEvent, SimpleNamespace(chat_id=channel_id, deleted_ids=[905]))
            )
        )
        assert first.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
        assert first.execute("SELECT COUNT(*) FROM synced_dialogs").fetchone() == (0,)
    finally:
        first.close()
    second = _open_sync_db(path)
    try:
        enable_runtime_writes(second)
        late = replace(
            _message(905, text="late", out=1),
            message=replace(_message(905, text="late", out=1).message, dialog_id=channel_id),
        )
        with write_transaction(second):
            _persist_own_message_rows(second, [late], priority=HydrationPriority.BACKFILL)
        assert second.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
        assert second.execute("SELECT COUNT(*) FROM messages_fts").fetchone() == (0,)
    finally:
        second.close()


@pytest.mark.asyncio
async def test_retained_transcription_replay_rejects_fact_and_all_dependent_effects(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(904, text=None, media_kind="voice", media_payload="{}")])
    original = DeliveredUpdate(allocate_observation_order(conn), 100.0, 1)
    with delivered_update_context(original), write_transaction(conn):
        assert apply_message_transcription(
            conn, 42, 904, transcribed_text="old speech", transcription_id=1, received_at=100
        )
    with write_transaction(conn):
        assert apply_message_transcription(
            conn, 42, 904, transcribed_text="new speech", transcription_id=2, received_at=100
        )
        conn.execute("INSERT INTO hydration_jobs(kind,dialog_id,message_id,due_at) VALUES('transcription',42,904,100)")
    before = conn.execute("SELECT * FROM message_transcriptions").fetchall()
    with delivered_update_context(original), write_transaction(conn):
        assert not apply_message_transcription(
            conn, 42, 904, transcribed_text="old speech", transcription_id=1, received_at=100
        )
    assert conn.execute("SELECT * FROM message_transcriptions").fetchall() == before
    assert conn.execute("SELECT text FROM messages WHERE message_id=904").fetchone() == ("new speech",)
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE message_id=904").fetchone() == (
        stem_text("new speech"),
    )
    assert conn.execute("SELECT COUNT(*) FROM hydration_jobs").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM message_versions").fetchone() == (0,)


@pytest.mark.asyncio
async def test_newer_background_transcription_uses_acquisition_order_against_retained_raw_update(
    conn: sqlite3.Connection,
) -> None:
    _make_hydration_eligible(conn)
    with write_transaction(conn):
        insert_messages_with_fts(conn, [_message(905, text=None, media_kind="voice", media_payload="{}")])
    original = DeliveredUpdate(allocate_observation_order(conn), 100.0, 1)
    acquired_order = allocate_observation_order(conn)
    with write_transaction(conn):
        assert (
            apply_message_transcription_if_absent(
                conn,
                42,
                905,
                transcribed_text="background speech",
                transcription_id=2,
                received_at=100,
                observation_order=acquired_order,
            )
            == "applied"
        )
    with delivered_update_context(original), write_transaction(conn):
        assert not apply_message_transcription(
            conn, 42, 905, transcribed_text="old speech", transcription_id=1, received_at=100
        )
    assert conn.execute("SELECT text,observation_order FROM message_transcriptions").fetchone() == (
        "background speech",
        acquired_order,
    )
    assert conn.execute("SELECT text FROM messages WHERE message_id=905").fetchone() == ("background speech",)


def test_plain_text_page_batches_hydration_lookups(conn: sqlite3.Connection) -> None:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        with write_transaction(conn):
            assert (
                insert_messages_with_fts(conn, [_message(i, text="plain") for i in range(1, 101)]).accepted_count == 100
            )
    finally:
        conn.set_trace_callback(None)
    queue_reads = [sql for sql in statements if "sqlite_master" in sql and "hydration_jobs" in sql]
    queue_deletes = [sql for sql in statements if sql.lstrip().upper().startswith("DELETE FROM HYDRATION_JOBS")]
    transcription_reads = [sql for sql in statements if "message_transcriptions" in sql and "SELECT" in sql.upper()]
    assert len(queue_reads) == 1
    assert len(queue_deletes) == 0
    assert len(transcription_reads) == 1
    queue_query = next(sql for sql in statements if "CROSS JOIN hydration_jobs" in sql)
    plan = cast(list[tuple[int, int, int, str]], conn.execute("EXPLAIN QUERY PLAN " + queue_query).fetchall())
    assert any("SEARCH q USING PRIMARY KEY" in str(row[3]) for row in plan)


def test_replayed_text_skips_fts_write_but_repairs_corrupt_index(conn: sqlite3.Connection) -> None:
    message = _message(940, text="same message")
    with write_transaction(conn):
        insert_messages_with_fts(conn, [message])
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    try:
        with write_transaction(conn):
            changed = replace(message, message=replace(message.message, reply_to_msg_id=17))
            insert_messages_with_fts(conn, [changed])
    finally:
        conn.set_trace_callback(None)
    assert conn.execute("SELECT reply_to_msg_id FROM messages WHERE dialog_id=42 AND message_id=940").fetchone() == (
        17,
    )
    assert not any(sql.startswith(("DELETE FROM messages_fts", "INSERT INTO messages_fts")) for sql in trace)
    with write_transaction(conn):
        conn.execute("UPDATE messages_fts SET stemmed_text='wrong' WHERE dialog_id=42 AND message_id=940")
        insert_messages_with_fts(conn, [changed])
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=940").fetchone() == (
        stem_text("same message"),
    )
    with write_transaction(conn):
        conn.execute("UPDATE messages_fts SET dialog_id=99 WHERE dialog_id=42 AND message_id=940")
        insert_messages_with_fts(conn, [changed])
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=940").fetchone() == (
        stem_text("same message"),
    )
    with write_transaction(conn):
        conn.execute("DELETE FROM messages_fts WHERE dialog_id=42 AND message_id=940")
        insert_messages_with_fts(conn, [changed])
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE dialog_id=42 AND message_id=940").fetchone() == (
        stem_text("same message"),
    )


def test_page_uses_exact_dialog_and_message_for_transcriptions_and_jobs(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    voice = _message(941, text=None, media_kind="voice", media_payload="{}")
    other = _message(941, text="other dialog")
    other = replace(other, message=replace(other.message, dialog_id=43))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [voice])
        assert upsert_message_transcription(
            conn, 42, 941, transcribed_text="voice text", transcription_id=4, received_at=1
        )
        insert_messages_with_fts(conn, [voice, other])
    assert conn.execute("SELECT dialog_id,text FROM messages WHERE message_id=941 ORDER BY dialog_id").fetchall() == [
        (42, "voice text"),
        (43, "other dialog"),
    ]


def test_voice_to_plain_removes_old_transcription_without_resurrection(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    voice = _message(942, text=None, media_kind="voice", media_payload="{}")
    plain = _message(942, text="plain text")
    with write_transaction(conn):
        insert_messages_with_fts(conn, [voice])
        assert upsert_message_transcription(
            conn, 42, 942, transcribed_text="old speech", transcription_id=5, received_at=1
        )
        insert_messages_with_fts(conn, [voice])
    with pytest.raises(RuntimeError, match="rollback"):
        with write_transaction(conn):
            insert_messages_with_fts(conn, [plain])
            raise RuntimeError("rollback")
    assert conn.execute("SELECT text FROM message_transcriptions WHERE dialog_id=42 AND message_id=942").fetchone() == (
        "old speech",
    )
    with write_transaction(conn):
        insert_messages_with_fts(conn, [plain])
    assert conn.execute("SELECT 1 FROM message_transcriptions WHERE dialog_id=42 AND message_id=942").fetchone() is None
    assert conn.execute("SELECT 1 FROM hydration_jobs WHERE dialog_id=42 AND message_id=942").fetchone() is None
    with write_transaction(conn):
        insert_messages_with_fts(conn, [voice])
    assert read_message_text(conn, 42, 942).text != "old speech"
    assert conn.execute("SELECT 1 FROM message_transcriptions WHERE dialog_id=42 AND message_id=942").fetchone() is None


def test_membership_changes_queue_only_after_snapshot_and_ignore_replays(conn: sqlite3.Connection) -> None:
    from mcp_telegram.entity_profile.repository import EntityProfileRepository, _repair_retained_memberships

    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=77 WHERE singleton=1")
        conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (12,'user',1)")
        conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (12,'user')")
        conn.execute(
            "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES (12,'{}',1,77)"
        )
        conn.execute(
            "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES (12,'common_chats','fresh',?)",
            ('{"published":{"owner_account_id":77,"observation_started_at":200}}',),
        )
    base = _message(1, text=None)

    def service(message_id: int, action: str, sent: int, edit: int | None = None) -> ExtractedMessage:
        return replace(
            base,
            message=replace(
                base.message,
                dialog_id=-5,
                message_id=message_id,
                is_service=1,
                service_action=action,
                sent_at=sent,
                edit_date=edit,
            ),
        )

    join = '{"_":"MessageActionChatAddUser","users":[12]}'
    leave = '{"_":"MessageActionChatDeleteUser","user_id":12}'
    with write_transaction(conn):
        old = insert_messages_with_fts(conn, [service(1, join, 100)], profile_owner_account_id=77)
        assert old.membership_counts.ignored_snapshot_newer == 1
        wrong = insert_messages_with_fts(conn, [service(2, join, 300)], profile_owner_account_id=88)
        assert wrong.membership_counts.ignored_account_mismatch == 1
        new = insert_messages_with_fts(conn, [service(3, join, 300)], profile_owner_account_id=77)
        assert new.membership_counts.queued == 1
        replay = insert_messages_with_fts(conn, [service(3, join, 300)], profile_owner_account_id=77)
        assert replay.membership_counts.received == 0
        corrected = insert_messages_with_fts(conn, [service(3, leave, 300, 301)], profile_owner_account_id=77)
        assert corrected.membership_counts.coalesced == 1
    assert (
        conn.execute(
            "SELECT reason FROM entity_detail_sections WHERE entity_id=12 AND section='common_chats'"
        ).fetchone()[0]
        == "membership_changed"
    )
    assert (
        conn.execute("SELECT service_action FROM messages WHERE dialog_id=-5 AND message_id=3").fetchone()[0] == leave
    )
    generation = cast(
        tuple[int], conn.execute("SELECT generation FROM entity_profile_refresh_state WHERE entity_id=12").fetchone()
    )[0]
    with pytest.raises(RuntimeError, match="rollback"), write_transaction(conn):
        assert _repair_retained_memberships(conn, 77, now=400, limit=2)[0] == 2
        raise RuntimeError("rollback")
    assert conn.execute("SELECT value FROM daemon_state WHERE key='profile_admission_v2'").fetchone() is None
    with write_transaction(conn):
        assert _repair_retained_memberships(conn, 77, now=400, limit=2)[0] == 2
        assert _repair_retained_memberships(conn, 77, now=400, limit=2)[0] == 1
        assert _repair_retained_memberships(conn, 77, now=400, limit=2)[0] == 0
    assert (
        conn.execute("SELECT generation FROM entity_profile_refresh_state WHERE entity_id=12").fetchone()[0]
        == generation
    )
    repo = EntityProfileRepository(conn, section_ttl_seconds=300)
    cursor = repo.next_due_refresh(now=9_999_999_999, account_id=77, entity_id=12)
    assert cursor is not None and cursor.pair_mode is None
    with write_transaction(conn):
        assert repo.capture_pair_mode(cursor, "disabled") == "disabled"


def test_self_join_refreshes_only_published_matching_dialog_kind(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        conn.execute("UPDATE dialog_directory_state SET account_id=77 WHERE singleton=1")
        for peer, key in ((12, "chat:5"), (13, "channel:5")):
            conn.execute("INSERT INTO entities(id,type,updated_at) VALUES (?,'user',1)", (peer,))
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'user')", (peer,))
            conn.execute(
                "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES (?,'{}',1,77)",
                (peer,),
            )
            conn.execute(
                "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES (?,'common_chats','fresh',?)",
                (peer, '{"published":{"owner_account_id":77,"generation":1,"scan":0,"observation_started_at":100}}'),
            )
            conn.execute(
                "INSERT INTO entity_profile_collection_facts(owner_account_id,entity_id,section,item_key,fields_json,coverage_json,observation_order,observed_at) VALUES (77,?,'common_chats',?,'{}','{}',1,100)",
                (peer, key),
            )
            conn.execute(
                "INSERT INTO entity_profile_collection_membership(owner_account_id,entity_id,section,generation,scan,item_key,identity_kind,page_key,ordinal,detail_complete) VALUES (77,?,'common_chats',1,0,?,'remote','first',0,1)",
                (peer, key),
            )
        base = _message(10, text=None)
        joined = replace(
            base,
            message=replace(
                base.message,
                dialog_id=-5,
                is_service=1,
                sender_id=77,
                sent_at=200,
                service_action='{"_":"MessageActionChatJoinedByLink","inviter_id":99}',
            ),
        )
        assert insert_messages_with_fts(conn, [joined], profile_owner_account_id=77).membership_counts.queued == 1
    assert conn.execute("SELECT entity_id FROM entity_profile_refresh_state WHERE status='pending'").fetchall() == [
        (12,)
    ]


def test_rich_partial_observation_preserves_same_version_and_new_edit_archives(conn: sqlite3.Connection) -> None:
    before = _message(333, text="semantic rich")
    before.message = replace(before.message, edit_date=10, formatting_text="native", rich_message='{"blocks":[]}')
    partial = _message(333, text="native")
    partial.message = replace(partial.message, edit_date=10, formatting_text="native")
    changed = _message(333, text="new semantic")
    changed.message = replace(changed.message, edit_date=20, formatting_text="native", rich_message="null")
    with write_transaction(conn):
        _seed_human_dm(conn)
        insert_messages_with_fts(conn, [before])
        insert_messages_with_fts(conn, [partial])
        assert conn.execute("SELECT text,rich_message FROM messages WHERE message_id=333").fetchone() == (
            "semantic rich",
            '{"blocks":[]}',
        )
        assert persist_edited_message(conn, changed, old_text="semantic rich", edit_date=20).version == 1
    assert conn.execute(
        "SELECT old_rich_message,old_formatting_text FROM message_versions WHERE message_id=333"
    ).fetchone() == ('{"blocks":[]}', "native")
    assert conn.execute("SELECT text,rich_message FROM messages WHERE message_id=333").fetchone() == (
        "new semantic",
        "null",
    )
    assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE message_id=333").fetchone() == (
        stem_text("new semantic"),
    )


def test_same_revision_partial_keeps_full_and_rich_only_edits_are_versioned(conn: sqlite3.Connection) -> None:
    full = _message(334, text="full text")
    full.message = replace(
        full.message, edit_date=10, formatting_text="", rich_message='{"_":"RichMessage","blocks":[]}'
    )
    partial = _message(334, text="partial")
    partial.message = replace(
        partial.message, edit_date=10, formatting_text="", rich_message='{"_":"RichMessage","part":true,"blocks":[]}'
    )
    edited = replace(
        full, message=replace(full.message, rich_message='{"_":"RichMessage","blocks":[{"_":"PageBlockDivider"}]}')
    )
    with write_transaction(conn):
        _seed_human_dm(conn)
        insert_messages_with_fts(conn, [full])
        insert_messages_with_fts(conn, [partial])
        assert conn.execute("SELECT text,rich_message FROM messages WHERE message_id=334").fetchone() == (
            "full text",
            full.message.rich_message,
        )
        assert conn.execute("SELECT stemmed_text FROM messages_fts WHERE message_id=334").fetchone() == (
            stem_text("full text"),
        )
        assert persist_edited_message(conn, edited, old_text="full text", edit_date=10).version == 1
        assert persist_edited_message(conn, edited, old_text="full text", edit_date=10).version is None
        newer = replace(partial, message=replace(partial.message, edit_date=11))
        insert_messages_with_fts(conn, [newer])
        assert conn.execute("SELECT text,rich_message FROM messages WHERE message_id=334").fetchone() == (
            "partial",
            partial.message.rich_message,
        )
        cleared = replace(full, message=replace(full.message, edit_date=11, rich_message="null", text=""))
        insert_messages_with_fts(conn, [cleared])
        assert conn.execute("SELECT rich_message FROM messages WHERE message_id=334").fetchone() == ("null",)
    assert conn.execute("SELECT old_rich_message FROM message_versions WHERE message_id=334").fetchall() == [
        (full.message.rich_message,)
    ]


def test_same_revision_rich_enrichment_does_not_create_history(conn: sqlite3.Connection) -> None:
    before = _message(335, text="")
    before.message = replace(before.message, edit_date=10, formatting_text="")
    full = replace(
        before, message=replace(before.message, text="rich text", rich_message='{"_":"RichMessage","blocks":[]}')
    )
    with write_transaction(conn):
        _seed_human_dm(conn)
        insert_messages_with_fts(conn, [before])
        assert (
            persist_edited_message(
                conn, full, old_text="", edit_date=10, reaction_source=ReactionAggregateSource.HISTORY
            ).version
            is None
        )
        assert conn.execute("SELECT text,rich_message FROM messages WHERE message_id=335").fetchone() == (
            "rich text",
            full.message.rich_message,
        )
        assert conn.execute("SELECT COUNT(*) FROM message_versions WHERE message_id=335").fetchone() == (0,)


def test_received_same_second_rich_edit_is_archived(conn: sqlite3.Connection) -> None:
    cell = ScopeCell()
    assert cell.publish(TelegramAuthScope(1, 77, 2, 99))
    scope = cell.capture()
    assert scope is not None
    old = _message(336, text="same")
    old.message = replace(old.message, edit_date=10, formatting_text="", rich_message='{"_":"RichMessage","blocks":[]}')
    new = replace(
        old, message=replace(old.message, rich_message='{"_":"RichMessage","blocks":[{"_":"PageBlockDivider"}]}')
    )
    with write_transaction(conn):
        _seed_human_dm(conn)
        conn.execute("UPDATE dialog_directory_state SET account_id=77 WHERE singleton=1")
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (42,'synced')")
        conn.execute("INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES (42,1,1)")
        insert_messages_with_fts(conn, [old])
        assert conn.execute("SELECT out FROM messages WHERE dialog_id=42 AND message_id=336").fetchone() == (0,)
        order = allocate_observation_order(conn)
        assert (
            persist_received_messages(
                conn, [ReceivedMessage(new, False)], scope=scope, claim_scope=cell.claim, observation_order=order
            )
            == 1
        )
        assert conn.execute("SELECT old_rich_message FROM message_versions WHERE message_id=336").fetchone() == (
            old.message.rich_message,
        )


def test_recent_unknown_rich_persistence_queues_once_and_retains_terminal(conn: sqlite3.Connection) -> None:
    _make_hydration_eligible(conn)
    unknown = _message(701, text="fixture", sent_at=1777593600)
    old = _message(702, text="fixture", sent_at=1777593599)
    known = _message(703, text="fixture", sent_at=1777593600)
    known.message = replace(known.message, formatting_text="fixture", rich_message="null")
    replay = replace(known, message=replace(known.message, rich_message=None))
    with write_transaction(conn):
        insert_messages_with_fts(conn, [known])
        insert_messages_with_fts(conn, [unknown, old, replay])
        assert conn.execute("SELECT rich_message FROM messages WHERE message_id=703").fetchone() == ("null",)
        assert conn.execute(
            "SELECT message_id,priority,terminal FROM hydration_jobs WHERE kind='rich_composition'"
        ).fetchall() == [(701, 0, 0)]
        conn.execute(
            "UPDATE hydration_jobs SET attempts=4,terminal=1,last_outcome='terminal_error',last_error_code='missing_response' WHERE kind='rich_composition'"
        )
        insert_messages_with_fts(conn, [unknown])
    assert conn.execute(
        "SELECT message_id,attempts,terminal,last_error_code FROM hydration_jobs WHERE kind='rich_composition'"
    ).fetchall() == [(701, 4, 1, "missing_response")]


@pytest.mark.parametrize(
    ("peer", "name", "expected"),
    [(77, None, "Ada"), (77, "New", "New"), (78, None, None), (None, None, None)],
)
def test_forward_name_preserved_only_for_same_peer(
    conn: sqlite3.Connection, peer: int | None, name: str | None, expected: str | None
) -> None:
    base = _message(1, text="forward")
    initial = replace(
        base,
        forward=ForwardRecord(
            dialog_id=42, message_id=1, fwd_from_peer_id=77, fwd_from_name="Ada", fwd_date=None, fwd_channel_post=None
        ),
    )
    update = replace(
        base,
        forward=ForwardRecord(
            dialog_id=42, message_id=1, fwd_from_peer_id=peer, fwd_from_name=name, fwd_date=None, fwd_channel_post=None
        ),
    )
    with write_transaction(conn):
        insert_messages_with_fts(conn, [initial])
        insert_messages_with_fts(conn, [update])
    assert conn.execute("SELECT fwd_from_name FROM message_forwards").fetchone()[0] == expected
    with write_transaction(conn):
        insert_messages_with_fts(conn, [base])
    assert conn.execute("SELECT count(*) FROM message_forwards").fetchone()[0] == 0
