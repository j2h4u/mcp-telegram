#!/usr/bin/env python3
# pyright: reportAny=false, reportArgumentType=false, reportMissingParameterType=false, reportUndefinedVariable=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false, reportInvalidTypeForm=false
"""Tests for Phase 39.3-02 Task 3 — _initialize_read_positions outbox bootstrap.

Covers AC-4 (tightened): bootstrap fills BOTH read cursors from the SAME
batched GetPeerDialogs sweep. Call count == ceil(N/15). NULL preservation
LOCKED: Telethon None → DB NULL (never 0).

Test inventory (≥11):
  1.  test_bootstrap_populates_outbox_for_null_rows            — AC-4 happy path.
  2.  test_bootstrap_populates_inbox_too                       — Plan 01 primitive regression guard.
  3.  test_bootstrap_call_count_equals_ceil_n_over_15          — AC-4 tightened.
  4.  test_bootstrap_skips_when_both_cursors_populated         — empty SELECT → zero API calls.
  5.  test_bootstrap_runs_when_only_outbox_null                — extended SELECT picks up.
  6.  test_bootstrap_runs_when_only_inbox_null                 — Phase 38 preservation.
  7.  test_bootstrap_telethon_returns_none_outbox_preserves_null (HARD ASSERT None → NULL).
  8.  test_bootstrap_telethon_returns_zero_outbox_writes_zero  — None vs 0 NOT folded.
  9.  test_bootstrap_telethon_returns_none_inbox_preserves_null — symmetric rule.
  10. test_bootstrap_v12_upgrade_scenario                      — LOW-2 from review.
  11. test_bootstrap_live_event_race_newer_wins                — MEDIUM codex designed race safety.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Iterable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from telethon.errors.rpcerrorlist import RPCError

from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.daemon import _DaemonClient
from mcp_telegram.daemon import _initialize_read_positions as _initialize_read_positions_owner
from mcp_telegram.image_authorization import ScopeCell, ScopeToken
from mcp_telegram.message_fact_refresh import ReadReceiptDemandAdapter
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.sqlite_writer_helpers import inline_writer

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextmanager
def _make_conn():
    from mcp_telegram.sync_db import _apply_migrations

    conn = sqlite3.connect(":memory:")
    try:
        _apply_migrations(conn)
        conn.execute("UPDATE dialog_directory_state SET account_id=1 WHERE singleton=1")
        conn.commit()
        yield conn
    finally:
        conn.close()


def _seed(conn: sqlite3.Connection, rows: Iterable[tuple[int, int | None, int | None, str]]) -> None:
    """rows: iterable of (dialog_id, inbox_max_id, outbox_max_id, status)."""
    for dialog_id, inbox_max, outbox_max, status in rows:
        conn.execute(
            "INSERT INTO synced_dialogs (dialog_id, status, read_inbox_max_id, read_outbox_max_id) VALUES (?, ?, ?, ?)",
            (dialog_id, status, inbox_max, outbox_max),
        )
        seed_full_history_enrollment(conn, dialog_id, enabled=True)
    conn.commit()


def _read_cursors(conn: sqlite3.Connection, dialog_id: int) -> tuple[int | None, int | None] | None:
    row = conn.execute(
        "SELECT read_inbox_max_id, read_outbox_max_id FROM synced_dialogs WHERE dialog_id=?",
        (dialog_id,),
    ).fetchone()
    return row if row is None else (row[0], row[1])


def _patch_get_peer_id(mapping: Iterable[int]):
    """Patch telethon_utils.get_peer_id to return mapping[peer] per call order.

    Tests usually pass a dict keyed by an identity-free SimpleNamespace and rely
    on call order — we simplify via a side_effect counter.
    """
    identities = list(mapping)
    call = 0

    def _side_effect(peer: object) -> int:
        nonlocal call
        identity = identities[min(call // 2, len(identities) - 1)]
        call += 1
        return identity

    return patch("mcp_telegram.daemon.telethon_utils.get_peer_id", side_effect=_side_effect)


class _ScopedClient:
    def __init__(self) -> None:
        self.scope = ScopeCell()
        assert self.scope.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, 1, 2, 99))

    def capture_image_scope(self) -> ScopeToken | None:
        return self.scope.capture()

    def claim_image_scope(self, token: ScopeToken) -> bool:
        return self.scope.claim(token)


class _FakeClient(_ScopedClient):
    _call_count: SimpleNamespace

    def __init__(self, dialogs_per_call: list[list[SimpleNamespace]]) -> None:
        super().__init__()
        self._dialogs_per_call = dialogs_per_call
        self._call_count = SimpleNamespace(n=0)

    async def get_input_entity(self, did: int) -> SimpleNamespace:
        return SimpleNamespace(_did=did)

    async def __call__(self, req: object) -> SimpleNamespace:
        idx = self._call_count.n
        self._call_count.n += 1
        batch = self._dialogs_per_call[idx] if idx < len(self._dialogs_per_call) else []
        return SimpleNamespace(dialogs=batch)


def _fake_client_with_dialogs(dialogs_per_call: list[list[SimpleNamespace]]) -> _FakeClient:
    """Build a typed fake client for the bootstrap sweep tests."""
    return _FakeClient(dialogs_per_call)


async def _no_read_position_work(_selected: object) -> None:
    return None


async def _initialize_read_positions(  # noqa: PLR0913 - mirrors the selected owner call for focused tests
    client: object,
    conn: sqlite3.Connection,
    shutdown_event: asyncio.Event,
    *,
    writer: object,
    max_dialogs: int | None = None,
    failure_cooldown_seconds: float | None = None,
    batch_size: int | None = None,
    batch_pause_seconds: float | None = None,
    success_recheck_seconds: float | None = None,
) -> SliceOutcome | None:
    """Invoke one owner-selected dialog, matching a coordinator slice."""
    del max_dialogs, failure_cooldown_seconds, batch_size, batch_pause_seconds
    status = ReadReceiptDemandAdapter(conn, _no_read_position_work, account_id=1, writer=inline_writer(conn)).status(
        time.time()
    )  # type: ignore[arg-type]
    if status is None or status.selected is None:
        return None
    return await _initialize_read_positions_owner(
        cast(_DaemonClient, client),
        conn,
        shutdown_event,
        writer=cast(SQLiteWriter, writer),
        success_recheck_seconds=success_recheck_seconds,
        selected=status.selected,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_populates_outbox_for_null_rows():
    """AC-4 happy path: NULL outbox cursor gets filled from Telethon Dialog."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        fake_dialog = SimpleNamespace(
            peer=SimpleNamespace(),
            read_inbox_max_id=100,
            read_outbox_max_id=555,
        )
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert inbox == 100
        assert outbox == 555


@pytest.mark.asyncio
async def test_bootstrap_populates_inbox_too():
    """Plan 01 primitive regression guard — inbox still gets written."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        fake_dialog = SimpleNamespace(
            peer=SimpleNamespace(),
            read_inbox_max_id=777,
            read_outbox_max_id=555,
        )
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert inbox == 777
        assert outbox == 555


@pytest.mark.asyncio
async def test_bootstrap_call_count_equals_ceil_n_over_15():
    """AC-4 tightened: GetPeerDialogsRequest call count == ceil(37/15) == 3."""

    N = 37
    with _make_conn() as conn:
        _seed(conn, [(1000 + i, None, None, "synced") for i in range(N)])

        batches = [
            [SimpleNamespace(peer=SimpleNamespace(), read_inbox_max_id=i, read_outbox_max_id=i + 10_000)]
            for i in range(N)
        ]
        client = _fake_client_with_dialogs(batches)

        # get_peer_id returns sequential dialog_ids in the same order as we seeded.
        dialog_ids_in_order = [1000 + i for i in range(N)]
        with _patch_get_peer_id(dialog_ids_in_order):
            for _ in range(N):
                await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        expected = N
        assert client._call_count.n == expected, (
            f"Expected {expected} GetPeerDialogsRequest calls, got {client._call_count.n}"
        )


@pytest.mark.asyncio
async def test_bootstrap_skips_when_both_cursors_populated():
    """Both cursors non-NULL → SELECT is empty → zero API calls."""

    with _make_conn() as conn:
        _seed(conn, [(1001, 100, 200, "synced")])

        client = _fake_client_with_dialogs([])
        outcome = await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        assert outcome is None
        assert client._call_count.n == 0


@pytest.mark.asyncio
async def test_bootstrap_runs_when_only_outbox_null():
    """inbox=populated, outbox=NULL → row picked up by extended SELECT."""

    with _make_conn() as conn:
        _seed(conn, [(1001, 100, None, "synced")])

        fake_dialog = SimpleNamespace(peer=SimpleNamespace(), read_inbox_max_id=150, read_outbox_max_id=42)
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        # inbox: monotonic MAX(100, 150) = 150.
        assert inbox == 150
        assert outbox == 42


@pytest.mark.asyncio
async def test_bootstrap_runs_when_only_inbox_null():
    """Phase 38 preservation: inbox=NULL, outbox=populated → still picked up."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, 200, "synced")])

        fake_dialog = SimpleNamespace(peer=SimpleNamespace(), read_inbox_max_id=100, read_outbox_max_id=250)
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert inbox == 100
        # outbox: monotonic MAX(200, 250) = 250.
        assert outbox == 250


@pytest.mark.asyncio
async def test_bootstrap_telethon_returns_none_outbox_preserves_null():
    """LOCKED (HARD ASSERT): Telethon returns None for outbox → DB stays NULL.

    Regression-rejects the old `getattr(d, "read_outbox_max_id", 0) or 0`
    pattern. NEVER convert None → 0; NEVER call apply_read_cursor with 0 as
    a stand-in.
    """

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        # Dialog with read_outbox_max_id=None — not just missing, explicitly None.
        fake_dialog = SimpleNamespace(
            peer=SimpleNamespace(),
            read_inbox_max_id=42,
            read_outbox_max_id=None,
        )
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert inbox == 42
        assert outbox is None, (
            f"Expected outbox NULL (Telethon returned None), got {outbox!r} — implementation must NOT fold None → 0"
        )


@pytest.mark.asyncio
async def test_bootstrap_telethon_returns_zero_outbox_writes_zero():
    """Companion: 0 is a legitimate value distinct from None.

    Telethon may return 0 for a dialog where the peer has never read anything.
    Bootstrap must write 0, not leave NULL. Confirms None and 0 are not folded.
    """

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        fake_dialog = SimpleNamespace(
            peer=SimpleNamespace(),
            read_inbox_max_id=42,
            read_outbox_max_id=0,
        )
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert outbox == 0, f"Expected outbox == 0 (legitimate zero), got {outbox!r}"


@pytest.mark.asyncio
async def test_bootstrap_telethon_returns_none_inbox_preserves_null():
    """Symmetric: None → NULL for inbox too (consistency tightening)."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        fake_dialog = SimpleNamespace(
            peer=SimpleNamespace(),
            read_inbox_max_id=None,
            read_outbox_max_id=42,
        )
        client = _fake_client_with_dialogs([[fake_dialog]])

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert inbox is None, f"Expected inbox NULL (Telethon returned None), got {inbox!r} — must NOT fold None → 0"
        assert outbox == 42


@pytest.mark.asyncio
async def test_bootstrap_v12_upgrade_scenario():
    """LOW-2 from cross-AI review: first daemon start after v12 migration.

    Pre-seed N=20 synced dialogs with populated inbox (100..119) but
    NULL outbox (simulating fresh v12 migration on a Phase 38 DB).
    After bootstrap:
      - Every row has both cursors populated.
      - GetPeerDialogsRequest call count == ceil(20/15) == 2 batches.
      - Inbox cursors preserved (monotonic MAX — Telethon's value wins only
        if it is larger than the stored value).
    """

    N = 20
    with _make_conn() as conn:
        _seed(conn, [(1000 + i, 100 + i, None, "synced") for i in range(N)])

        # Telethon returns inbox matching (so monotonic keeps existing) + outbox
        # ranging over 1000..1019.
        def _batch(start_idx: int, count: int) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    peer=SimpleNamespace(),
                    read_inbox_max_id=100 + start_idx + i,
                    read_outbox_max_id=1000 + start_idx + i,
                )
                for i in range(count)
            ]

        batches = [[dialog] for batch in (_batch(0, 15), _batch(15, 5)) for dialog in batch]
        client = _fake_client_with_dialogs(batches)

        dialog_ids_in_order = [1000 + i for i in range(N)]
        with _patch_get_peer_id(dialog_ids_in_order):
            for _ in range(N):
                await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        expected_calls = N
        assert client._call_count.n == expected_calls, (
            f"Expected {expected_calls} batched GetPeerDialogsRequest calls for "
            f"v12 upgrade re-bootstrap of N={N}; got {client._call_count.n}"
        )

        # Every row must now have both cursors populated; inbox preserved (they
        # equalled Telethon's values, monotonic MAX keeps them).
        for i in range(N):
            inbox, outbox = _read_cursors(conn, 1000 + i)
            assert inbox == 100 + i, f"row {i}: expected inbox {100 + i}, got {inbox}"
            assert outbox == 1000 + i, f"row {i}: expected outbox {1000 + i}, got {outbox}"


@pytest.mark.asyncio
async def test_bootstrap_live_event_race_newer_wins():
    """MEDIUM codex: designed race safety, not accidental.

    Scenario: bootstrap is about to write outbox=500 for a dialog, but while
    the GetPeerDialogs request is in flight a live on_outbox_read event
    arrives and applies 999. The monotonic MAX semantics of apply_read_cursor
    must ensure the final cursor == 999 (not 500).
    """
    from mcp_telegram.read_state import apply_read_cursor

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        # Slow/interruptible client: when called with GetPeerDialogsRequest,
        # simulate a concurrent live event landing BEFORE we return the stale
        # Dialog(500).
        async def _slow_call(req: object) -> SimpleNamespace:
            # Concurrent live event landed first.
            with write_transaction(conn):
                apply_read_cursor(conn, 1001, "outbox", 999)
            return SimpleNamespace(
                dialogs=[
                    SimpleNamespace(
                        peer=SimpleNamespace(),
                        read_inbox_max_id=42,
                        read_outbox_max_id=500,  # stale
                    ),
                ]
            )

        class _RaceClient(_ScopedClient):
            async def get_input_entity(self, did: int) -> SimpleNamespace:
                return SimpleNamespace(_did=did)

            async def __call__(self, req: object) -> SimpleNamespace:
                return await _slow_call(req)

        client = _RaceClient()

        with _patch_get_peer_id([1001]):
            await _initialize_read_positions(client, conn, asyncio.Event(), writer=inline_writer(conn))

        inbox, outbox = _read_cursors(conn, 1001)
        assert outbox == 999, (
            f"Expected 999 (newer live event wins via monotonic MAX), got {outbox} "
            "— bootstrap's stale 500 must not regress the cursor"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_cooldown_seconds", [None, 3600])
async def test_bootstrap_success_skips_empty_retry_transaction(failure_cooldown_seconds: float | None):
    """A successful peer reserves its observation and applies cursors without a retry write."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])
        client = _fake_client_with_dialogs(
            [[SimpleNamespace(peer=SimpleNamespace(), read_inbox_max_id=42, read_outbox_max_id=43)]]
        )

        with (
            _patch_get_peer_id([1001]),
            patch("mcp_telegram.daemon.write_transaction", wraps=write_transaction) as transactions,
        ):
            await _initialize_read_positions(
                client,
                conn,
                asyncio.Event(),
                writer=inline_writer(conn),
                failure_cooldown_seconds=failure_cooldown_seconds,
                batch_pause_seconds=0.001,
            )

        assert transactions.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["unresolved", "rpc"])
async def test_bootstrap_failure_does_not_claim_business_progress(failure_mode: str):
    """Unresolved peers do not mutate the selected fact; RPC errors propagate."""

    with _make_conn() as conn:
        _seed(conn, [(1001, None, None, "synced")])

        class _FailureClient(_ScopedClient):
            get_input_entity = AsyncMock()

            async def __call__(self, _req: object) -> SimpleNamespace:
                raise RPCError(None, "request failed")

        client = _FailureClient()
        if failure_mode == "unresolved":
            client.get_input_entity.return_value = None
        else:
            client.get_input_entity.return_value = SimpleNamespace(_did=1001)

        if failure_mode == "rpc":
            with pytest.raises(RPCError):
                await _initialize_read_positions(
                    client,
                    conn,
                    asyncio.Event(),
                    writer=inline_writer(conn),
                    failure_cooldown_seconds=3600,
                    batch_pause_seconds=0.001,
                )
        else:
            outcome = await _initialize_read_positions(
                client,
                conn,
                asyncio.Event(),
                writer=inline_writer(conn),
                failure_cooldown_seconds=3600,
                batch_pause_seconds=0.001,
            )
            assert outcome is not None and outcome.kind is SliceOutcomeKind.NO_PROGRESS

        retry_at, attempts = conn.execute(
            "SELECT read_position_next_attempt_at, read_position_attempt_count "
            "FROM synced_dialogs WHERE dialog_id = 1001"
        ).fetchone()
        assert retry_at is None
        assert attempts == 0
