"""Tests for activity_cold_backfill.py — Tier B ColdBackfill scheduler.

Covers:
  (a) cold_offset_id decreases across passes (backward walk).
  (b) SkipReason.HISTORY_FLOOR sets cold_status='complete'; peer no longer selected.
  (c) SkipReason.ACCESS_SKIP sets cold_next_retry_at + cold_status='pending',
      leaves cold_offset_id UNCHANGED, does NOT complete (concern 3).
  (d) Messages older than 30 days ARE collected — no time ceiling (D-04).
  (e) SkipReason.FLOOD_WAIT sets cold_next_retry_at; does NOT touch any hot_* column.
  (f) Structured ColdPassResult: outcome ∈ {NO_DUE_PEER, WROTE, ZERO_PERSISTED, FLOOD_WAIT}
      matches each scenario (cycle-4 MEDIUM — idle vs zero-write distinction).
  (g) FloodWait tier isolation: no hot_* column written by Tier B (concern 5).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from telethon.tl import types

from mcp_telegram.activity_cold_backfill import (
    ColdBackfillHistoryPacing,
    ColdBackfillPacing,
    ColdPassOutcome,
    ColdPassResult,
    ColdPeerPageDemandAdapter,
    _claim_cold_backfill_peer,
    run_cold_backfill_pass,
)
from mcp_telegram.activity_peer_sweep import (
    SkipReason,
    SweepResult,
    _load_dialog_state,
    _save_dialog_state,
    enroll_activity_dialog,
)
from mcp_telegram.daemon_activity_stats import DaemonActivityStatsService, _parse_recent_activity_request
from mcp_telegram.messages.sqlite_bundle import insert_messages_with_fts
from mcp_telegram.sync_db import _apply_migrations
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import AcquisitionKind, RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind
from mcp_telegram.telegram_rpc_consumers import DemandKind
from mcp_telegram.telegram_rpc_scheduler import current_rpc_scope
from sqlite_writer_helpers import inline_writer
from tests.history_scope_helpers import HistoryScope
from tests.test_message_sqlite_persistence import _message

_TEST_TIMEOUT_S = 120.0

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


_DialogState = dict[str, int | str | None]
_PACING = ColdBackfillPacing(
    history=ColdBackfillHistoryPacing(batch_s=5.0, enroll_s=1_800.0, access_retry_s=3_600.0),
)


@contextlib.contextmanager
def _make_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    try:
        _apply_migrations(conn)
        conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
        conn.commit()
        yield conn
    finally:
        conn.close()


def _enroll(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    cold_offset_id: int | None = None,
    cold_status: str = "pending",
    cold_next_retry_at: int | None = None,
) -> None:
    """Enroll a peer in activity_dialog_state and optionally set cold fields."""
    enroll_activity_dialog(conn, dialog_id, "supergroup", last_activity_at=int(time.time()))
    fields: dict[str, int | str] = {}
    if cold_offset_id is not None:
        fields["cold_offset_id"] = cold_offset_id
    if cold_status != "pending":
        fields["cold_status"] = cold_status
    if cold_next_retry_at is not None:
        fields["cold_next_retry_at"] = cold_next_retry_at
    if fields:
        _save_dialog_state(conn, dialog_id, **fields)


def _get_state(conn: sqlite3.Connection, dialog_id: int) -> _DialogState:
    return cast(_DialogState, _load_dialog_state(conn, dialog_id))


class _FakeClient(HistoryScope):
    async def __call__(self, request: object) -> object:
        del request
        return object()

    async def get_input_entity(self, dialog_id: int) -> object:
        del dialog_id
        return object()


# ---------------------------------------------------------------------------
# Fake SweepResult builders
# ---------------------------------------------------------------------------


def _normal_result(ids: list[int], persisted: int | None = None) -> SweepResult:
    """A normal non-empty batch (SkipReason.NONE)."""
    return SweepResult(
        persisted=persisted if persisted is not None else len(ids),
        min_id=min(ids) if ids else None,
        max_id=max(ids) if ids else None,
        skip_reason=SkipReason.NONE,
    )


def _floor_result() -> SweepResult:
    """Genuine empty batch from a reachable peer — history floor."""
    return SweepResult(
        persisted=0,
        min_id=None,
        max_id=None,
        skip_reason=SkipReason.HISTORY_FLOOR,
    )


def _access_skip_result() -> SweepResult:
    """Transient access-loss (resolve_input_peer returned None or timeout)."""
    return SweepResult(
        persisted=0,
        min_id=None,
        max_id=None,
        skip_reason=SkipReason.ACCESS_SKIP,
    )


def _flood_result(seconds: int) -> SweepResult:
    """TelegramRpcThrottled surfaced during the sweep."""
    return SweepResult(
        persisted=0,
        min_id=None,
        max_id=None,
        skip_reason=SkipReason.FLOOD_WAIT,
        flood_wait_seconds=seconds,
    )


# ---------------------------------------------------------------------------
# Patch helper
# ---------------------------------------------------------------------------


def _patch_sweep(
    monkeypatch: pytest.MonkeyPatch, scripted: dict[int, list[SweepResult]]
) -> dict[int, list[tuple[int, int]]]:
    """Patch sweep_peer_once to return scripted results per dialog_id.

    Returns a call_log: {dialog_id: [(offset_id, min_id), ...]}
    """
    call_log: dict[int, list[tuple[int, int]]] = {}

    async def _fake(
        *args: object,
        offset_id: int,
        min_id: int,
        limit: int,
        timeout_s: float,
        **_kwargs: object,
    ) -> SweepResult:
        del limit, timeout_s
        _client, _conn, dialog_id = cast(tuple[object, object, int], args)
        call_log.setdefault(dialog_id, []).append((offset_id, min_id))
        queue = scripted.get(dialog_id, [])
        if queue:
            return queue.pop(0)
        # Default: history floor (empty batch from reachable peer)
        return _floor_result()

    monkeypatch.setattr(
        "mcp_telegram.activity_cold_backfill.sweep_peer_once",
        _fake,
    )
    return call_log


# ---------------------------------------------------------------------------
# (f/idle) NO_DUE_PEER when no peer enrolled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_due_peer_when_none_enrolled(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no enrolled peers, run_cold_backfill_pass returns NO_DUE_PEER."""
    with _make_db() as conn:
        shutdown = asyncio.Event()
        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert result.outcome == ColdPassOutcome.NO_DUE_PEER
        assert result.persisted == 0


@pytest.mark.asyncio
async def test_no_due_peer_when_all_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """With all peers cold_status='complete', returns NO_DUE_PEER."""
    with _make_db() as conn:
        _enroll(conn, -100100000001, cold_status="complete")
        _patch_sweep(monkeypatch, {})
        shutdown = asyncio.Event()
        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert result.outcome == ColdPassOutcome.NO_DUE_PEER


@pytest.mark.asyncio
async def test_no_due_peer_when_retry_not_due(monkeypatch: pytest.MonkeyPatch) -> None:
    """With cold_next_retry_at in the future, peer is not selected."""
    with _make_db() as conn:
        future = int(time.time()) + 7200
        _enroll(conn, -100100000002, cold_next_retry_at=future)
        _patch_sweep(monkeypatch, {})
        shutdown = asyncio.Event()
        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert result.outcome == ColdPassOutcome.NO_DUE_PEER


@pytest.mark.asyncio
async def test_no_due_peer_when_access_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """ColdBackfill must not keep retrying dialogs already marked access_lost."""
    with _make_db() as conn:
        dialog_id = -100100000003
        now = int(time.time())
        _enroll(conn, dialog_id)
        conn.execute(
            "UPDATE synced_dialogs SET status = 'access_lost', access_lost_at = ? WHERE dialog_id = ?",
            (now, dialog_id),
        )
        conn.commit()
        call_log = _patch_sweep(monkeypatch, {dialog_id: [_normal_result([10])]})
        shutdown = asyncio.Event()

        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        assert result.outcome == ColdPassOutcome.NO_DUE_PEER
        assert call_log == {}


def test_cold_adapter_status_uses_retry_lease_and_access_filter() -> None:
    with _make_db() as conn:
        now = int(time.time())
        immediate_id = -100100000020
        delayed_id = -100100000021
        _enroll(conn, immediate_id)
        _enroll(conn, delayed_id, cold_next_retry_at=now + 120)
        adapter = ColdPeerPageDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _PACING, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        status = adapter.status(float(now))
        assert status is not None
        assert status.release_at == 0

        conn.execute("UPDATE synced_dialogs SET status = 'access_lost' WHERE dialog_id = ?", (immediate_id,))
        conn.commit()
        status = adapter.status(float(now))
        assert status is not None
        assert status.release_at == now + 120


def test_cold_adapter_falls_back_to_due_peer_when_enrollment_is_held() -> None:
    with _make_db() as conn:
        dialog_id = -100100000024
        _enroll(conn, dialog_id)
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_phase','supergroups')"
        )
        conn.execute("INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_cursor','')")
        conn.commit()
        adapter = ColdPeerPageDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _PACING, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        enrollment = adapter.status(float(time.time()))
        assert enrollment is not None and enrollment.selected is not None
        assert enrollment.selected.key.target == "enrollment"
        peer = adapter.status(float(time.time()), excluded=frozenset({enrollment.selected}))

        assert peer is not None and peer.selected is not None
        assert peer.selected.key.target == f"peer:{dialog_id}"


def test_cold_peer_claim_rechecks_access_loss_at_final_cas() -> None:
    with _make_db() as conn:
        dialog_id = -100100000025
        _enroll(conn, dialog_id)
        conn.execute("UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=?", (dialog_id,))
        conn.commit()

        claim = _claim_cold_backfill_peer(conn, now=100, claim_until=200, expected_dialog=dialog_id, expected_offset=0)

        assert claim is None
        assert conn.execute(
            "SELECT cold_status,cold_next_retry_at FROM activity_dialog_state WHERE dialog_id=?", (dialog_id,)
        ).fetchone() == ("pending", None)


@pytest.mark.asyncio
async def test_atomic_cold_claim_excludes_overlapping_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000022
        _enroll(conn, dialog_id)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _blocking_sweep(*args: object, **kwargs: object) -> SweepResult:
            del args, kwargs
            entered.set()
            await release.wait()
            return _normal_result([10])

        monkeypatch.setattr("mcp_telegram.activity_cold_backfill.sweep_peer_once", _blocking_sweep)
        first = asyncio.create_task(
            run_cold_backfill_pass(
                _FakeClient(),
                conn,
                asyncio.Event(),
                pacing=_PACING,
                timeout_s=_TEST_TIMEOUT_S,
                writer=inline_writer(conn),
            )
        )
        await entered.wait()

        overlapping = await run_cold_backfill_pass(
            _FakeClient(), conn, asyncio.Event(), pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        release.set()
        completed = await first

        assert overlapping.outcome is ColdPassOutcome.NO_DUE_PEER
        assert completed.outcome is ColdPassOutcome.WROTE


@pytest.mark.asyncio
async def test_cold_adapter_runs_one_peer_page(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000023
        _enroll(conn, dialog_id)
        calls = _patch_sweep(monkeypatch, {dialog_id: [_normal_result([50, 60])]})
        adapter = ColdPeerPageDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _PACING, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        status = adapter.status(time.time())
        assert status is not None and status.selected is not None
        await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))

        assert calls[dialog_id] == [(0, 0)]
        assert _get_state(conn, dialog_id)["cold_offset_id"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [None, 4_000_000_000])
@pytest.mark.parametrize("has_send_as", [False, True])
async def test_covered_history_finishes_pending_peer_without_search(
    monkeypatch: pytest.MonkeyPatch, retry: int | None, has_send_as: bool
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000025
        _enroll(conn, dialog_id, cold_next_retry_at=retry)
        conn.execute(
            "UPDATE synced_dialogs SET status='synced', history_depth_complete=1, last_synced_at=100 WHERE dialog_id=?",
            (dialog_id,),
        )
        if has_send_as:
            conn.execute(
                "INSERT INTO messages(dialog_id,message_id,sent_at,text,sender_id,out) VALUES (?,?,?,?,?,1)",
                (dialog_id, 1, int(time.time()), "sent as group", dialog_id),
            )
        conn.commit()
        conn.row_factory = sqlite3.Row
        calls = _patch_sweep(monkeypatch, {})
        adapter = ColdPeerPageDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _PACING, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        status = adapter.status(time.time())
        assert status is not None and status.selected is not None
        assert status.selected.key.target == f"peer:{dialog_id}"
        assert status.release_at == 0
        receipt = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
        assert receipt.kind is SliceOutcomeKind.TERMINAL
        assert receipt.committed_revision == "covered"
        state = _get_state(conn, dialog_id)
        assert state["cold_status"] == "covered"
        assert state["cold_next_retry_at"] is None
        assert state["cold_last_error"] is None
        assert calls == {}
        parsed, error = _parse_recent_activity_request({"dialog_kinds": ["all"]})
        assert error is None and parsed is not None
        result = DaemonActivityStatsService._recent_activity_sync(conn, parsed)
        comments = cast(list[dict[str, object]], cast(dict[str, object], result["data"])["comments"])
        assert [comment["text"] for comment in comments] == (["sent as group"] if has_send_as else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id, depth", [(999, 1), (123, 0)])
async def test_partial_or_other_account_history_still_searches(
    monkeypatch: pytest.MonkeyPatch, account_id: int, depth: int
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000026
        _enroll(conn, dialog_id)
        conn.execute(
            "UPDATE synced_dialogs SET status='synced', history_depth_complete=?, last_synced_at=100 WHERE dialog_id=?",
            (depth, dialog_id),
        )
        conn.commit()
        calls = _patch_sweep(monkeypatch, {dialog_id: [_normal_result([50])]})
        await run_cold_backfill_pass(
            _FakeClient(),
            conn,
            asyncio.Event(),
            pacing=_PACING,
            timeout_s=_TEST_TIMEOUT_S,
            writer=inline_writer(conn),
            profile_owner_account_id=account_id,
        )
        assert calls[dialog_id] == [(0, 0)]
        assert _get_state(conn, dialog_id)["cold_status"] == "pending"


@pytest.mark.asyncio
async def test_known_recovery_gap_remains_owned_and_cold_search_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000027
        _enroll(conn, dialog_id)
        conn.execute(
            "UPDATE synced_dialogs SET status='synced', history_depth_complete=1, last_synced_at=100 WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute(
            "INSERT INTO delta_access_recovery_state(dialog_id,stage,probe_succeeded_at,updated_at) "
            "VALUES (?, 'gap_fill', 100, 100)",
            (dialog_id,),
        )
        conn.commit()
        calls = _patch_sweep(monkeypatch, {dialog_id: [_normal_result([50])]})
        await run_cold_backfill_pass(
            _FakeClient(),
            conn,
            asyncio.Event(),
            pacing=_PACING,
            timeout_s=_TEST_TIMEOUT_S,
            writer=inline_writer(conn),
            profile_owner_account_id=123,
        )
        assert calls[dialog_id] == [(0, 0)]
        assert _get_state(conn, dialog_id)["cold_status"] == "pending"
        assert conn.execute(
            "SELECT stage FROM delta_access_recovery_state WHERE dialog_id=?", (dialog_id,)
        ).fetchone() == ("gap_fill",)


@pytest.mark.asyncio
async def test_covered_history_does_not_steal_live_cold_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000028
        _enroll(conn, dialog_id, cold_status="running", cold_next_retry_at=int(time.time()) + 300)
        conn.execute(
            "UPDATE synced_dialogs SET status='synced', history_depth_complete=1, last_synced_at=100 WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.commit()
        calls = _patch_sweep(monkeypatch, {})
        result = await run_cold_backfill_pass(
            _FakeClient(),
            conn,
            asyncio.Event(),
            pacing=_PACING,
            timeout_s=_TEST_TIMEOUT_S,
            writer=inline_writer(conn),
            profile_owner_account_id=123,
        )
        assert result.outcome is ColdPassOutcome.NO_DUE_PEER
        assert _get_state(conn, dialog_id)["cold_status"] == "running"
        assert calls == {}


@pytest.mark.asyncio
async def test_legacy_cold_pass_installs_exact_root_and_nested_acquisition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000024
        _enroll(conn, dialog_id)
        observed: list[tuple[DemandKind | None, AcquisitionKind | None]] = []

        async def _capture_scope(*args: object, **kwargs: object) -> SweepResult:
            del args, kwargs
            scope = current_rpc_scope()
            observed.append((scope.demand_kind, scope.acquisition_kind))
            return _normal_result([70, 80])

        monkeypatch.setattr("mcp_telegram.activity_cold_backfill.sweep_peer_once", _capture_scope)

        await run_cold_backfill_pass(
            _FakeClient(), conn, asyncio.Event(), pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        assert observed == [(DemandKind.COLD_PEER_PAGE, AcquisitionKind.MESSAGE_SEARCH_PAGE)]


# ---------------------------------------------------------------------------
# (a) cold_offset_id decreases across passes (backward walk, concern 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backward_walk_cold_offset_id_decreases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each non-empty batch sets cold_offset_id = result.min_id (walks backward)."""
    with _make_db() as conn:
        dialog_id = -100200000001
        _enroll(conn, dialog_id)  # cold_offset_id starts as None

        # Two passes: first returns ids 100-200, second returns ids 50-99
        scripted = {
            dialog_id: [
                _normal_result(
                    list(range(100, 201)),
                ),  # pass 1: min_id=100
                _normal_result(
                    list(range(50, 100)),
                ),  # pass 2: min_id=50
            ]
        }
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        # Pass 1
        r1 = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert r1.outcome == ColdPassOutcome.WROTE
        assert r1.persisted > 0
        state1 = _get_state(conn, dialog_id)
        offset_after_pass1 = cast(int, state1["cold_offset_id"])
        assert offset_after_pass1 == 100, f"After pass 1, cold_offset_id should be min_id=100, got {offset_after_pass1}"

        # Pass 2
        r2 = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert r2.outcome == ColdPassOutcome.WROTE
        state2 = _get_state(conn, dialog_id)
        offset_after_pass2 = cast(int, state2["cold_offset_id"])
        assert offset_after_pass2 == 50, f"After pass 2, cold_offset_id should be min_id=50, got {offset_after_pass2}"
        # Confirm offset decreased (walked backward)
        assert offset_after_pass2 < offset_after_pass1


# ---------------------------------------------------------------------------
# (b) HISTORY_FLOOR sets cold_status='complete'; peer no longer selected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_floor_completes_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    """SkipReason.HISTORY_FLOOR is the ONLY path that sets cold_status='complete'."""
    with _make_db() as conn:
        dialog_id = -100200000002
        _enroll(conn, dialog_id)

        scripted = {dialog_id: [_floor_result()]}
        call_log = _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        # Returns ZERO_PERSISTED (a peer was processed, just wrote 0 rows)
        assert result.outcome == ColdPassOutcome.ZERO_PERSISTED, (
            f"HISTORY_FLOOR should return ZERO_PERSISTED, got {result.outcome}"
        )
        assert result.persisted == 0

        state = _get_state(conn, dialog_id)
        assert state["cold_status"] == "complete", (
            f"cold_status should be 'complete' after HISTORY_FLOOR, got {state['cold_status']}"
        )
        assert state["cold_next_retry_at"] is None

        # On next pass the peer must NOT be selected (cold_status='complete')
        r2 = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert r2.outcome == ColdPassOutcome.NO_DUE_PEER, "Completed peer must not be selected on next pass"
        # sweep_peer_once was called only once (for the HISTORY_FLOOR pass)
        assert len(call_log.get(dialog_id, [])) == 1


# ---------------------------------------------------------------------------
# (c) ACCESS_SKIP — concern 3: transient miss never completes backfill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [SkipReason.ACCESS_SKIP, SkipReason.INCONCLUSIVE])
async def test_access_skip_does_not_complete(monkeypatch: pytest.MonkeyPatch, reason: SkipReason) -> None:
    """ACCESS_SKIP sets cold_next_retry_at+pending, leaves cold_offset_id unchanged."""
    with _make_db() as conn:
        dialog_id = -100200000003
        prior_offset = 500
        _enroll(conn, dialog_id, cold_offset_id=prior_offset)

        result_page = _access_skip_result()
        result_page.skip_reason = reason
        scripted = {dialog_id: [result_page]}
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()
        before = int(time.time())

        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        # Returns ZERO_PERSISTED (a peer was processed)
        expected = ColdPassOutcome.INCONCLUSIVE if reason is SkipReason.INCONCLUSIVE else ColdPassOutcome.ZERO_PERSISTED
        assert result.outcome == expected, f"ACCESS_SKIP should return ZERO_PERSISTED, got {result.outcome}"
        assert result.persisted == 0

        state = _get_state(conn, dialog_id)

        # Must NOT complete — concern 3
        assert state["cold_status"] != "complete", "ACCESS_SKIP must NEVER set cold_status='complete' (concern 3)"
        assert state["cold_status"] == "pending"

        # cold_offset_id must remain unchanged (resume from same point on retry)
        assert state["cold_offset_id"] == prior_offset, (
            f"cold_offset_id must be unchanged after ACCESS_SKIP, expected {prior_offset}, got {state['cold_offset_id']}"
        )

        # cold_next_retry_at must be set in the future
        if reason is SkipReason.ACCESS_SKIP:
            assert state["cold_next_retry_at"] is not None
            assert cast(int, state["cold_next_retry_at"]) > before
        else:
            assert state["cold_next_retry_at"] is None

        # Peer must remain re-selectable (next_retry_at is in the future now,
        # but the field is set — a later pass after the backoff will re-select it)


# ---------------------------------------------------------------------------
# (d) Old messages (>30 days) ARE collected — no time ceiling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_time_ceiling_old_messages_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Messages well beyond 30 days are collected — Tier B has NO time ceiling."""
    with _make_db() as conn:
        dialog_id = -100200000004
        _enroll(conn, dialog_id)

        # Message IDs that correspond to old timestamps (conceptually; the sweep
        # does not filter by date, only by message_id range)
        # The test verifies that the pass returns WROTE and advances cold_offset_id,
        # regardless of message age — no date filter is applied by Tier B.
        old_msg_ids = [1001, 1002, 1003]  # small IDs represent old messages
        scripted = {dialog_id: [_normal_result(old_msg_ids, persisted=3)]}
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        assert result.outcome == ColdPassOutcome.WROTE, (
            f"Old messages should be collected (no time ceiling), got {result.outcome}"
        )
        assert result.persisted == 3

        state = _get_state(conn, dialog_id)
        # cold_offset_id advanced to min of old ids (walked backward)
        assert state["cold_offset_id"] == min(old_msg_ids), (
            f"cold_offset_id should be {min(old_msg_ids)}, got {state['cold_offset_id']}"
        )
        # NOT complete — more history may exist below
        assert state["cold_status"] != "complete"


# ---------------------------------------------------------------------------
# (e) FloodWait: cold_next_retry_at set; NO hot_* column touched (concern 5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flood_wait_sets_cold_retry_not_hot(monkeypatch: pytest.MonkeyPatch) -> None:
    """FloodWait sets cold_next_retry_at and NEVER writes any hot_* column."""
    with _make_db() as conn:
        dialog_id = -100200000005
        _enroll(conn, dialog_id)

        flood_seconds = 180
        scripted = {dialog_id: [_flood_result(flood_seconds)]}
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        before = int(time.time())
        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        assert result.outcome == ColdPassOutcome.FLOOD_WAIT, (
            f"FloodWait should return FLOOD_WAIT outcome, got {result.outcome}"
        )
        assert result.persisted == 0

        state = _get_state(conn, dialog_id)

        # The shared RPC coordinator owns the FloodWait delay.
        assert state["cold_next_retry_at"] is None

        # cold_status must be 'pending' (not 'complete')
        assert state["cold_status"] == "pending"

        # Tier isolation (concern 5): NO hot_* column must be written
        assert state.get("hot_cursor") is None, "FloodWait must NOT write hot_cursor (tier isolation — concern 5)"
        assert state.get("hot_next_retry_at") is None, (
            "FloodWait must NOT write hot_next_retry_at (tier isolation — concern 5)"
        )
        assert state.get("hot_last_sync_at") is None, (
            "FloodWait must NOT write hot_last_sync_at (tier isolation — concern 5)"
        )


# ---------------------------------------------------------------------------
# (g) Comprehensive tier isolation — FloodWait + normal pass leave hot_* clean
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_pass_never_writes_hot_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A normal Tier B pass must NEVER write any hot_* column."""
    with _make_db() as conn:
        dialog_id = -100200000006
        _enroll(conn, dialog_id)

        scripted = {dialog_id: [_normal_result([200, 300, 400])]}
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )

        state = _get_state(conn, dialog_id)
        assert state.get("hot_cursor") is None, "Normal cold pass must NOT write hot_cursor"
        assert state.get("hot_next_retry_at") is None, "Normal cold pass must NOT write hot_next_retry_at"
        assert state.get("hot_last_sync_at") is None, "Normal cold pass must NOT write hot_last_sync_at"
        assert state.get("hot_last_error") is None, "Normal cold pass must NOT write hot_last_error"


# ---------------------------------------------------------------------------
# (f) ColdPassResult structured outcomes — full scenario matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_pass_result_outcomes_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_cold_backfill_pass returns the correct ColdPassResult for each scenario."""
    with _make_db() as conn:
        # Enroll four peers for the four scenarios
        peer_wrote = -100300000001
        peer_floor = -100300000002
        peer_access = -100300000003
        peer_flood = -100300000004

        for did in [peer_wrote, peer_floor, peer_access, peer_flood]:
            _enroll(conn, did)

        scripted = {
            peer_wrote: [_normal_result([10, 20, 30])],
            peer_floor: [_floor_result()],
            peer_access: [_access_skip_result()],
            peer_flood: [_flood_result(60)],
        }
        _patch_sweep(monkeypatch, scripted)
        shutdown = asyncio.Event()

        # Collect each result from its own exact peer so another peer's durable
        # retry/checkpoint cannot change which scenario this matrix exercises.
        outcomes: dict[ColdPassOutcome, ColdPassResult] = {}
        for dialog_id in (peer_wrote, peer_floor, peer_access, peer_flood):
            r = await run_cold_backfill_pass(
                _FakeClient(),
                conn,
                shutdown,
                pacing=_PACING,
                timeout_s=_TEST_TIMEOUT_S,
                writer=inline_writer(conn),
                expected_dialog=dialog_id,
                expected_offset=0,
            )
            outcomes[r.outcome] = r

        # All four distinct outcomes must appear across the four passes
        assert ColdPassOutcome.WROTE in outcomes, "WROTE outcome missing"
        assert ColdPassOutcome.ZERO_PERSISTED in outcomes, "ZERO_PERSISTED outcome missing"
        assert ColdPassOutcome.FLOOD_WAIT in outcomes, "FLOOD_WAIT outcome missing"

        # WROTE outcome must carry persisted > 0
        wrote_result = outcomes[ColdPassOutcome.WROTE]
        assert wrote_result.persisted > 0, "WROTE outcome must have persisted > 0"

        # ZERO_PERSISTED must carry persisted == 0
        zero_result = outcomes[ColdPassOutcome.ZERO_PERSISTED]
        assert zero_result.persisted == 0, "ZERO_PERSISTED outcome must have persisted == 0"
        assert outcomes[ColdPassOutcome.FLOOD_WAIT].flood_wait_seconds == 60


@pytest.mark.asyncio
async def test_no_due_peer_outcome_when_all_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    """NO_DUE_PEER is returned when all enrolled peers are either complete or in future retry."""
    with _make_db() as conn:
        future = int(time.time()) + 3600
        _enroll(conn, -100300000010, cold_status="complete")
        _enroll(conn, -100300000011, cold_next_retry_at=future)

        _patch_sweep(monkeypatch, {})
        shutdown = asyncio.Event()

        result = await run_cold_backfill_pass(
            _FakeClient(), conn, shutdown, pacing=_PACING, timeout_s=_TEST_TIMEOUT_S, writer=inline_writer(conn)
        )
        assert result.outcome == ColdPassOutcome.NO_DUE_PEER
        assert result.persisted == 0


@pytest.mark.asyncio
async def test_cold_hold_rearms_only_for_new_relevant_facts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "cold.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        _apply_migrations(conn)
        conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
        conn.commit()
        dialog_id = 42
        _enroll(conn, dialog_id, cold_offset_id=500)
        _save_dialog_state(conn, dialog_id, cold_last_error="inconclusive", cold_next_retry_at=1)
        calls = 0

        def persist(message_id: int, out: int = 1) -> None:
            item = _message(message_id, text="evidence", out=out)
            with write_transaction(conn):
                insert_messages_with_fts(conn, [item])

        async def resolve(client: object, dialog_id: int) -> object:
            return object()

        async def search(client: object, request: object, *, timeout_s: float) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                persist(400)
            if calls == 3:
                return types.messages.Messages(messages=[], topics=[], chats=[], users=[])
            return types.messages.MessagesNotModified(count=10)

        monkeypatch.setattr("mcp_telegram.activity_peer_sweep.resolve_input_peer", resolve)
        monkeypatch.setattr("mcp_telegram.activity_peer_sweep.call_with_timeout", search)
        shutdown = asyncio.Event()
        writer = inline_writer(conn)

        async def run() -> ColdPassResult:
            return await run_cold_backfill_pass(
                _FakeClient(),
                conn,
                shutdown,
                pacing=_PACING,
                timeout_s=_TEST_TIMEOUT_S,
                writer=writer,
                profile_owner_account_id=123,
            )

        await run()
        assert _get_state(conn, dialog_id)["cold_last_error"] is None
        await run()
        assert _get_state(conn, dialog_id)["cold_last_error"] == "inconclusive_held"
        assert (await run()).outcome is ColdPassOutcome.NO_DUE_PEER
        conn.close()
        conn = sqlite3.connect(path)
        writer = inline_writer(conn)
        adapter = ColdPeerPageDemandAdapter(
            _FakeClient(), conn, shutdown, _PACING, _TEST_TIMEOUT_S, writer=writer, account_id=123
        )
        assert adapter._cold_peer_rows() == []
        persist(400)  # duplicate
        persist(600)  # newer than the held position
        persist(300, out=0)  # unrelated author
        assert (await run()).outcome is ColdPassOutcome.NO_DUE_PEER
        persist(200)
        assert _get_state(conn, dialog_id)["cold_last_error"] is None
        await run()
        assert (_get_state(conn, dialog_id)["cold_status"], calls) == ("complete", 3)
        conn.close()


def test_new_message_batch_rearms_once_per_dialog() -> None:
    with _make_db() as conn:
        _enroll(conn, 42, cold_offset_id=500)
        _save_dialog_state(conn, 42, cold_last_error="inconclusive_held")
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        with write_transaction(conn):
            insert_messages_with_fts(conn, [_message(i, text="evidence", out=1) for i in (700, 200, 600)])
        conn.set_trace_callback(None)
        updates = [sql for sql in statements if sql.startswith("UPDATE activity_dialog_state SET cold_last_error=CASE")]
        assert len(updates) == 1
        assert _get_state(conn, 42)["cold_last_error"] is None
