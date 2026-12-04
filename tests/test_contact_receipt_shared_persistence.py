from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Literal

import pytest

from mcp_telegram.auth_scope import TelegramAuthScope
from mcp_telegram.contact_notes import receipts as note_receipts
from mcp_telegram.contact_notes.schema import CONTACT_NOTE_RECEIPT_DDL
from mcp_telegram.contacts import receipts as contact_receipts
from mcp_telegram.contacts.schema import CONTACT_RECEIPT_DDL
from mcp_telegram.native_write_fence import NativeWriteReceiptBinding


@pytest.mark.parametrize(
    ("domain", "table", "ddl", "recover", "record"),
    [
        (
            "contact",
            "contact_operation_receipts",
            CONTACT_RECEIPT_DDL,
            contact_receipts.recover_interrupted_operations,
            contact_receipts.record_wire_outcome,
        ),
        (
            "contact_note",
            "contact_note_operation_receipts",
            CONTACT_NOTE_RECEIPT_DDL,
            note_receipts.recover_interrupted_operations,
            note_receipts.record_wire_outcome,
        ),
    ],
)
def test_recovery_and_late_ack_preserve_scope_and_order(
    domain: Literal["contact", "contact_note"],
    table: str,
    ddl: str,
    recover: Callable[[sqlite3.Connection, TelegramAuthScope], int],
    record: Callable[[sqlite3.Connection, NativeWriteReceiptBinding, str, str], None],
) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        conn.execute(ddl)
        conn.execute("CREATE TABLE daemon_state (key TEXT PRIMARY KEY, value TEXT)")
        for key, account in (("one", 42), ("two", 42), ("foreign", 43)):
            conn.execute(
                f"INSERT INTO {table}(account_id,dc_id,key_id,operation_key,request_fingerprint,"
                "semantic_fingerprint,expected_version,action,entity_id,attempt_id,outcome,created_at,updated_at) "
                "VALUES (?,2,'3',?,?,?,?,'update',7,'attempt','pending',1,1)",
                (account, key, "a" * 64, "b" * 64, "c" * 64),
            )
        scope = TelegramAuthScope(1, 42, 2, 3)
        assert recover(conn, scope) == 2
        rows = conn.execute(
            f"SELECT operation_key,outcome,terminal_revision,terminal_observation_order FROM {table} ORDER BY operation_key"
        ).fetchall()
        assert rows[0] == ("foreign", "pending", 0, None)
        assert rows[1][1:3] == rows[2][1:3] == ("unknown", 1)
        assert rows[1][3] == rows[2][3] and rows[1][3] is not None
        binding = NativeWriteReceiptBinding(domain, 42, 2, 3, "one", "update", 7, "b" * 64, 1)
        record(conn, binding, "attempt", "acknowledged")
        assert (
            conn.execute(
                f"SELECT outcome,terminal_revision,terminal_observation_order FROM {table} WHERE operation_key='one'"
            ).fetchone()
            == rows[1][1:]
        )
        assert recover(conn, scope) == 0
    finally:
        conn.close()
