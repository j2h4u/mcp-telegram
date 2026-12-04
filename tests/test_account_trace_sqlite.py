from __future__ import annotations

import ast
import re
import sqlite3
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram.account_trace_sqlite import (
    TraceMessageQueryRequest,
    account_by_username,
    build_evidence_query,
    coverage_fragments,
    dialog_metadata,
    evidence_page,
    trace_row_dict,
)

_SQL_WRITE_RE = re.compile(r"(?<![\w.])(?:INSERT|UPDATE|DELETE|REPLACE)\b", flags=re.IGNORECASE)


def test_trace_row_dict_retains_last_duplicate_column() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        row = cast(sqlite3.Row | None, conn.execute("SELECT 1 AS item, 2 AS item").fetchone())
        assert row is not None
        assert trace_row_dict(row) == {"item": 2}
        assert trace_row_dict({"item": 3}) == {"item": 3}
    finally:
        conn.close()


def _assert_read_only_source(source: str) -> None:
    assert _SQL_WRITE_RE.search(source) is None


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE messages (
            dialog_id INTEGER, message_id INTEGER, sent_at INTEGER, text TEXT,
            sender_id INTEGER, media_kind TEXT, media_payload TEXT, forum_topic_id INTEGER,
            post_author TEXT, is_deleted INTEGER, is_service INTEGER, out INTEGER,
            rich_message TEXT, formatting_text TEXT, formatting_entities TEXT
        );
        CREATE TABLE dialogs (
            dialog_id INTEGER, name TEXT, type TEXT, username TEXT,
            identity_observed_at INTEGER, identity_complete INTEGER DEFAULT 0,
            identity_source TEXT, hidden INTEGER
        );
        CREATE TABLE entities (id INTEGER, name TEXT, username TEXT, name_normalized TEXT, type TEXT, updated_at INTEGER);
        CREATE TABLE topic_metadata (dialog_id INTEGER, topic_id INTEGER, title TEXT);
        CREATE TABLE synced_dialogs (dialog_id INTEGER, status TEXT);
        CREATE TABLE trace_coverage_fragments (
            target_user_id INTEGER, dialog_id INTEGER, topic_id INTEGER, coverage_kind TEXT,
            status TEXT, fetched_at INTEGER, checkpoint TEXT, last_error TEXT,
            next_retry_at INTEGER, created_at INTEGER, updated_at INTEGER
        );
        """
    )
    return conn


def test_evidence_page_keeps_limit_plus_one_order_and_row_mapping() -> None:
    conn = _conn()
    try:
        conn.executemany(
            "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,media_kind,media_payload,forum_topic_id,post_author,is_deleted,is_service,out) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, 0)",
            [(42, 1, 10, "older", 7), (42, 2, 20, "newer", 7)],
        )

        rows = evidence_page(conn, TraceMessageQueryRequest(target_user_id=7, self_id=None, limit=2))

        assert [row["message_id"] for row in rows] == [2, 1]
        assert rows[0]["authorship_basis"] == "effective_sender_id"
    finally:
        conn.close()


def test_evidence_page_preserves_effective_sender_fallbacks_and_signature_deduplication() -> None:
    conn = _conn()
    try:
        conn.executemany(
            "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,media_kind,media_payload,forum_topic_id,post_author,is_deleted,is_service,out) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 0, 0, ?)",
            [
                (7, 1, 10, "incoming DM", None, None, 0),
                (7, 2, 20, "outgoing DM", None, None, 1),
                (-100, 3, 30, "signed", 99, "Alice", 0),
                (-100, 4, 40, "sender and signature", 7, "Alice", 0),
            ],
        )

        target_rows = evidence_page(
            conn,
            TraceMessageQueryRequest(target_user_id=7, self_id=42, limit=10, post_author_aliases=["Alice"]),
        )
        self_rows = evidence_page(conn, TraceMessageQueryRequest(target_user_id=42, self_id=42, limit=10))

        assert [row["message_id"] for row in target_rows] == [4, 3, 1]
        assert [row["authorship_basis"] for row in target_rows] == [
            "effective_sender_id",
            "post_author_signature",
            "effective_sender_id",
        ]
        assert [row["message_id"] for row in self_rows] == [2]
    finally:
        conn.close()


def test_evidence_page_can_exclude_target_direct_chat_without_hiding_other_authorship() -> None:
    conn = _conn()
    try:
        conn.executemany(
            "INSERT INTO messages (dialog_id,message_id,sent_at,text,sender_id,media_kind,media_payload,forum_topic_id,post_author,is_deleted,is_service,out) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, 0)",
            [(7, 1, 20, "direct", 7), (-100, 2, 10, "group", 7)],
        )

        rows = evidence_page(
            conn,
            TraceMessageQueryRequest(
                target_user_id=7,
                self_id=42,
                limit=10,
                direct_chat_excluded=True,
            ),
        )

        assert [(row["dialog_id"], row["message_id"]) for row in rows] == [(-100, 2)]
    finally:
        conn.close()


def test_sqlite_reads_preserve_scopes_and_metadata_defaults() -> None:
    conn = _conn()
    try:
        conn.execute("INSERT INTO entities VALUES (7, 'Alice', 'alice', 'alice', 'User', 1)")
        conn.execute(
            "INSERT INTO trace_coverage_fragments VALUES (7, 42, 0, 'authored_message', 'partial', NULL, NULL, NULL, NULL, 1, 2)"
        )

        sql, params = build_evidence_query(
            TraceMessageQueryRequest(target_user_id=7, self_id=7, limit=2, scope_dialog_ids=[42, 43])
        )

        assert "m.dialog_id IN (:scope_0, :scope_1)" in sql
        assert params["scope_0"] == 42
        assert (
            account_by_username(conn, "ALICE")
            == conn.execute("SELECT id, name, username, name_normalized FROM entities WHERE id = 7").fetchone()
        )
        assert coverage_fragments(conn, target_user_id=7)[0]["status"] == "partial"
        assert dialog_metadata(conn, 999) == {"dialog_type": "unknown", "status": "not_synced"}
    finally:
        conn.close()


def test_account_trace_sqlite_remains_read_only_and_telegram_free() -> None:
    path = Path(__file__).parents[1] / "src/mcp_telegram/account_trace_sqlite.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    _assert_read_only_source(source)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            assert "telethon" not in ast.unparse(node).casefold()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"commit", "rollback"}


@pytest.mark.parametrize("keyword", ("INSERT", "UPDATE", "DELETE", "REPLACE"))
def test_account_trace_read_only_guard_rejects_sql_writes(keyword: str) -> None:
    with pytest.raises(AssertionError):
        _assert_read_only_source(f"{keyword} INTO messages VALUES (1)")
