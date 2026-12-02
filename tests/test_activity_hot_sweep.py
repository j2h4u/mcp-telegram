"""Tests for the durable HotSweep demand adapter."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import cast

import pytest
from telethon.tl import types

from mcp_telegram.activity_hot_sweep import HeldActivityRecovery, HotActivityDemandAdapter
from mcp_telegram.activity_peer_sweep import (
    SkipReason,
    SweepResult,
    WorkingSetEnrollmentSliceResult,
    _load_dialog_state,
    _save_dialog_state,
    enroll_activity_dialog,
)
from mcp_telegram.config import ActivityHotSweepConfig
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _apply_migrations, ensure_sync_schema
from mcp_telegram.sync_transactions import note_activity_fact_change, write_transaction
from mcp_telegram.telegram_demand import RpcAttemptBudget
from sqlite_writer_helpers import inline_writer
from tests.history_scope_helpers import HistoryScope

_TEST_TIMEOUT_S = 120.0
_POLICY = ActivityHotSweepConfig(jitter_max_seconds=0)


def _selected_budget(adapter: HotActivityDemandAdapter) -> RpcAttemptBudget:
    status = adapter.status(time.time())
    assert status is not None and status.selected is not None
    return RpcAttemptBudget(limit=1, selected=status.selected)


@contextmanager
def _make_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    _apply_migrations(conn)
    conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


class _FakeClient(HistoryScope):
    async def __call__(self, request: object) -> object:
        del request
        return object()

    async def get_input_entity(self, dialog_id: int) -> object:
        del dialog_id
        return object()


def _enroll(conn: sqlite3.Connection, dialog_id: int, *, hot_cursor: int | None = None) -> None:
    now = int(time.time())
    enroll_activity_dialog(conn, dialog_id, "supergroup", last_activity_at=now)
    conn.execute(
        "UPDATE activity_dialog_state SET hot_next_due_at = ? WHERE dialog_id = ?",
        (now - 1, dialog_id),
    )
    conn.commit()
    if hot_cursor is not None:
        _save_dialog_state(conn, dialog_id, hot_cursor=hot_cursor)


def _get_state(conn: sqlite3.Connection, dialog_id: int) -> dict[str, int | str | None]:
    return cast(dict[str, int | str | None], _load_dialog_state(conn, dialog_id))


def _make_sweep_result(
    ids: list[int],
    *,
    skip_reason: SkipReason = SkipReason.NONE,
    min_id: int | None = None,
) -> SweepResult:
    if not ids and skip_reason is SkipReason.NONE:
        skip_reason = SkipReason.HISTORY_FLOOR
    return SweepResult(
        persisted=len(ids),
        min_id=min(ids) if min_id is None and ids else min_id,
        max_id=max(ids) if ids else None,
        skip_reason=skip_reason,
        pages_fetched=1,
        rpc_calls=1,
        extracted=len(ids),
        genuinely_new=len(ids),
        completed=skip_reason in (SkipReason.NONE, SkipReason.HISTORY_FLOOR),
    )


def _patch_sweep(
    monkeypatch: pytest.MonkeyPatch,
    results_by_dialog: dict[int, list[SweepResult]],
) -> dict[int, list[tuple[int, int]]]:
    call_log: dict[int, list[tuple[int, int]]] = {}

    async def _fake_sweep(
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
        queue = results_by_dialog.get(dialog_id, [])
        return queue.pop(0) if queue else _make_sweep_result([])

    monkeypatch.setattr("mcp_telegram.activity_hot_sweep.sweep_peer_once", _fake_sweep)
    return call_log


def test_hot_activity_adapter_reports_retry_gated_release() -> None:
    with _make_db() as conn:
        now = int(time.time())
        dialog_id = -100100000099
        _enroll(conn, dialog_id, hot_cursor=10)
        _save_dialog_state(conn, dialog_id, hot_next_retry_at=now + 90)
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        status = adapter.status(float(now))

        assert status is not None
        assert status.release_at == now + 90


@pytest.mark.asyncio
async def test_hot_activity_adapter_resumes_page_window_before_advancing_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000100
        _enroll(conn, dialog_id, hot_cursor=10)
        first_page = list(range(101, 201))
        second_page = [11, 12]
        call_log = _patch_sweep(
            monkeypatch,
            {dialog_id: [_make_sweep_result(first_page), _make_sweep_result(second_page), _make_sweep_result([])]},
        )
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        await adapter.run_slice(_selected_budget(adapter))

        state = _get_state(conn, dialog_id)
        resume = cast(
            tuple[int | None, int | None] | None,
            conn.execute(
                "SELECT hot_page_offset_id, hot_window_max_id FROM activity_dialog_state WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        assert state["hot_cursor"] == 10
        assert resume == (min(first_page), max(first_page))

        restarted = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        await restarted.run_slice(_selected_budget(restarted))

        state = _get_state(conn, dialog_id)
        resume = cast(
            tuple[int | None, int | None] | None,
            conn.execute(
                "SELECT hot_page_offset_id, hot_window_max_id FROM activity_dialog_state WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        assert state["hot_cursor"] == 10
        assert resume == (min(second_page), max(first_page))
        await restarted.run_slice(_selected_budget(restarted))
        state = _get_state(conn, dialog_id)
        resume = cast(
            tuple[int | None, int | None] | None,
            conn.execute(
                "SELECT hot_page_offset_id, hot_window_max_id FROM activity_dialog_state WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        assert call_log[dialog_id] == [(0, 10), (min(first_page), 10), (min(second_page), 10)]
        assert state["hot_cursor"] == max(first_page)
        assert resume == (None, None)


@pytest.mark.asyncio
async def test_hot_full_response_finishes_without_an_extra_page(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000101
        _enroll(conn, dialog_id, hot_cursor=10)
        result = _make_sweep_result([11, 12])
        result.exhausted = True
        calls = _patch_sweep(monkeypatch, {dialog_id: [result]})
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        await adapter.run_slice(_selected_budget(adapter))
        assert calls[dialog_id] == [(0, 10)]
        assert _get_state(conn, dialog_id)["hot_cursor"] == 12


@pytest.mark.asyncio
async def test_hot_adapter_runs_exact_excluded_page_when_enrollment_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_db() as conn:
        first_id, second_id = 100120, 100121
        _enroll(conn, first_id, hot_cursor=10)
        _enroll(conn, second_id, hot_cursor=20)
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_phase','supergroups')"
        )
        conn.execute("INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_cursor','')")
        conn.commit()
        call_log = _patch_sweep(monkeypatch, {second_id: [_make_sweep_result([21])]})
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        first_page = adapter.status(float(time.time()))
        assert first_page is not None and first_page.selected is not None
        assert first_page.selected.key.target == f"peer:{first_id}"
        second_page = adapter.status(float(time.time()), excluded=frozenset({first_page.selected}))
        assert second_page is not None and second_page.selected is not None
        enrollment = adapter.status(float(time.time()), excluded=frozenset({first_page.selected, second_page.selected}))
        assert enrollment is not None and enrollment.selected is not None
        assert enrollment.selected.key.target == "enrollment"
        second_page = adapter.status(float(time.time()), excluded=frozenset({enrollment.selected, first_page.selected}))
        assert second_page is not None and second_page.selected is not None
        assert second_page.selected.key.target == f"peer:{second_id}"

        await adapter.run_slice(RpcAttemptBudget(limit=1, selected=second_page.selected))

        assert call_log == {second_id: [(0, 20)]}


@pytest.mark.asyncio
async def test_enrollment_and_ready_pages_both_progress_after_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        first_id, second_id = 100140, 100141
        _enroll(conn, first_id, hot_cursor=10)
        _enroll(conn, second_id, hot_cursor=20)
        conn.execute(
            "INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_phase','supergroups')"
        )
        conn.execute("INSERT OR REPLACE INTO activity_sync_state(key,value) VALUES('activity_working_set_cursor','')")
        conn.commit()
        calls = _patch_sweep(monkeypatch, {first_id: [_make_sweep_result([])], second_id: [_make_sweep_result([])]})
        enrollments = 0

        async def enroll(*args: object, **kwargs: object) -> WorkingSetEnrollmentSliceResult:
            nonlocal enrollments
            enrollments += 1
            return WorkingSetEnrollmentSliceResult(consumed=True)

        monkeypatch.setattr("mcp_telegram.activity_hot_sweep.run_working_set_enrollment_slice", enroll)
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        await adapter.run_slice(_selected_budget(adapter))
        assert list(calls) == [first_id]
        selected = _selected_budget(adapter).selected
        assert selected is not None and selected.key.target == "enrollment"
        await adapter.run_slice(_selected_budget(adapter))
        assert enrollments == 1
        selected = _selected_budget(adapter).selected
        assert selected is not None and selected.key.target == f"peer:{second_id}"
        restarted = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        await restarted.run_slice(_selected_budget(restarted))
        assert list(calls) == [first_id, second_id]
        selected = _selected_budget(restarted).selected
        assert selected is not None and selected.key.target == "enrollment"


@pytest.mark.asyncio
async def test_empty_hot_cycles_receive_new_business_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = 100130
        _enroll(conn, dialog_id, hot_cursor=10)
        conn.execute("UPDATE activity_dialog_state SET hot_next_due_at=100 WHERE dialog_id=?", (dialog_id,))
        conn.commit()
        calls = _patch_sweep(monkeypatch, {dialog_id: [_make_sweep_result([]), _make_sweep_result([])]})
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr("mcp_telegram.activity_hot_sweep.time.time", lambda: 100)
            first = adapter.status(100.0)
            assert first is not None and first.selected is not None
            await adapter.run_slice(RpcAttemptBudget(limit=1, selected=first.selected))
        conn.execute("UPDATE activity_dialog_state SET hot_next_due_at=90 WHERE dialog_id=?", (dialog_id,))
        conn.commit()

        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr("mcp_telegram.activity_hot_sweep.time.time", lambda: 90)
            second = adapter.status(90.0, excluded=frozenset({first.selected}))
            assert second is not None and second.selected is not None
            assert second.selected.revision != first.selected.revision
            await adapter.run_slice(RpcAttemptBudget(limit=1, selected=second.selected))

        assert conn.execute(
            "SELECT hot_last_sync_at,hot_empty_streak FROM activity_dialog_state WHERE dialog_id=?", (dialog_id,)
        ).fetchone() == (90, 2)
        assert len(calls[dialog_id]) == 2


@pytest.mark.asyncio
async def test_hot_activity_adapter_access_skip_preserves_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000007
        prior_cursor = 999
        _enroll(conn, dialog_id, hot_cursor=prior_cursor)
        _patch_sweep(monkeypatch, {dialog_id: [_make_sweep_result([], skip_reason=SkipReason.ACCESS_SKIP)]})
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        await adapter.run_slice(_selected_budget(adapter))

        state = _get_state(conn, dialog_id)
        assert state["hot_cursor"] == prior_cursor
        assert cast(int, state["hot_next_retry_at"]) > int(time.time())
        assert state["cold_status"] == "pending"
        assert state["cold_next_retry_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect", [None, "gap", "delta", "account", "own_only", "scope", "revoked", "stale", "shutdown", "postawait"]
)
async def test_local_coverage_completes_only_proved_window(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch, defect: str | None
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000131
        _enroll(conn, dialog_id, hot_cursor=10)
        conn.execute(
            "UPDATE activity_dialog_state SET hot_page_offset_id=13,hot_window_max_id=15 WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute(
            "UPDATE synced_dialogs SET status='synced',history_depth_complete=1,last_synced_at=1,delta_message_id=15 WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,?,1)",
            [(dialog_id, i) for i in range(11, 16) if defect not in {"gap", "postawait"} or i != 14],
        )
        if defect == "delta":
            conn.execute("UPDATE synced_dialogs SET delta_message_id=14 WHERE dialog_id=?", (dialog_id,))
        if defect == "account":
            conn.execute("UPDATE dialog_directory_state SET account_id=124")
        if defect == "own_only":
            conn.execute("UPDATE synced_dialogs SET status='own_only' WHERE dialog_id=?", (dialog_id,))
        conn.commit()
        calls = _patch_sweep(
            monkeypatch, {dialog_id: [SweepResult(0, None, None, skip_reason=SkipReason.INCONCLUSIVE)]}
        )
        client = _FakeClient()
        shutdown = asyncio.Event()
        if defect == "scope":
            client.cell.begin_change()
        if defect == "revoked":
            monkeypatch.setattr(client, "claim_image_scope", lambda token: False)
        if defect in {"stale", "shutdown"}:
            capture = client.capture_image_scope

            def mutate_window() -> object:
                if defect == "stale":
                    conn.execute(
                        "UPDATE activity_dialog_state SET hot_window_max_id=16 WHERE dialog_id=?", (dialog_id,)
                    )
                    conn.commit()
                else:
                    shutdown.set()
                return capture()

            monkeypatch.setattr(client, "capture_image_scope", mutate_window)
        writer = inline_writer(conn)
        if defect == "postawait":
            run = writer.run
            count = 0

            async def mutate_after_preflight(operation: object) -> object:
                nonlocal count
                result = await run(operation)  # type: ignore[arg-type]
                count += 1
                if count == 3:
                    conn.execute(
                        "UPDATE activity_dialog_state SET hot_window_max_id=16 WHERE dialog_id=?", (dialog_id,)
                    )
                    conn.commit()
                return result

            monkeypatch.setattr(writer, "run", mutate_after_preflight)
        adapter = HotActivityDemandAdapter(
            client, conn, shutdown, _POLICY, _TEST_TIMEOUT_S, writer=writer, account_id=123
        )
        result = await adapter.run_slice(_selected_budget(adapter))
        if defect is None:
            assert result.kind.value == "terminal"
            assert not calls
            assert _get_state(conn, dialog_id)["hot_cursor"] == 15
            assert _get_state(conn, dialog_id)["hot_last_sync_at"] is None
        elif defect in {"stale", "scope", "revoked", "shutdown", "postawait"}:
            assert result.kind.value == ("stale" if defect in {"stale", "postawait"} else "deferred")
            assert not calls
            assert _get_state(conn, dialog_id)["hot_cursor"] == 10
        else:
            assert result.kind.value == "no_progress"
            assert len(calls[dialog_id]) == 1
            assert _get_state(conn, dialog_id)["hot_cursor"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_complete", [True, False])
async def test_held_window_recovers_from_local_facts_without_search(
    initially_complete: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _make_db() as conn:
        dialog_id = -100100000132
        _enroll(conn, dialog_id, hot_cursor=10)
        conn.execute(
            "UPDATE activity_dialog_state SET hot_page_offset_id=13,hot_window_max_id=15,"
            "hot_last_error='inconclusive_page' WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute(
            "UPDATE synced_dialogs SET status='synced',history_depth_complete=1,last_synced_at=1,delta_message_id=15 "
            "WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,?,1)",
            [(dialog_id, i) for i in range(11, 16) if initially_complete or i != 14],
        )
        conn.commit()
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        recovery = HeldActivityRecovery(
            adapter.client, adapter.writer, adapter.shutdown_event, adapter.account_id, 3600
        )
        task = asyncio.create_task(recovery.run())
        try:
            await asyncio.sleep(0)
            if not initially_complete:
                assert _get_state(conn, dialog_id)["hot_cursor"] == 10
                assert _get_state(conn, dialog_id)["hot_last_error"] == "inconclusive_page"
                conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,14,1)", (dialog_id,))
                conn.commit()
                recovery.facts_changed({dialog_id: False})
                await asyncio.sleep(0)
            assert _get_state(conn, dialog_id)["hot_cursor"] == 15
            assert _get_state(conn, dialog_id)["hot_last_error"] is None
            conn.execute("UPDATE synced_dialogs SET last_event_at=? WHERE dialog_id=?", (int(time.time()), dialog_id))
            conn.execute("UPDATE activity_dialog_state SET hot_last_sync_at=1 WHERE dialog_id=?", (dialog_id,))
            conn.commit()
            calls = _patch_sweep(monkeypatch, {})
            await adapter.run_slice(_selected_budget(adapter))
            assert calls[dialog_id] == [(0, 15)]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_held_recovery_uses_writer_notifications(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    dialog_id = -100100000133
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
        conn.commit()
        _enroll(conn, dialog_id, hot_cursor=10)
        conn.execute(
            "UPDATE activity_dialog_state SET hot_page_offset_id=12,hot_window_max_id=12,"
            "hot_last_error='inconclusive_page' WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute(
            "UPDATE synced_dialogs SET status='synced',history_depth_complete=1,last_synced_at=1,delta_message_id=12 "
            "WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,11,1)", (dialog_id,))
        conn.commit()
    writer = await SQLiteWriter.open(path)
    recovery = HeldActivityRecovery(_FakeClient(), writer, asyncio.Event(), 123, 3600)
    task = asyncio.create_task(recovery.run())
    try:
        while writer.activity_fact_observer is None or dialog_id not in recovery._held:
            await asyncio.sleep(0.001)

        def insert(conn: sqlite3.Connection) -> None:
            with write_transaction(conn):
                conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,12,1)", (dialog_id,))
                note_activity_fact_change(dialog_id)

        await writer.run(insert)
        async with asyncio.timeout(3):
            while dialog_id in recovery._held:
                await asyncio.sleep(0.001)
        with closing(sqlite3.connect(path)) as conn:
            assert _get_state(conn, dialog_id)["hot_cursor"] == 12
            due = _get_state(conn, dialog_id)["hot_next_due_at"]
            assert isinstance(due, int) and due > int(time.time())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await writer.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["account", "scope", "own_only", "delta"])
async def test_held_recovery_preserves_unproven_window(defect: str) -> None:
    with _make_db() as conn:
        dialog_id = -100100000134
        _enroll(conn, dialog_id, hot_cursor=10)
        conn.execute(
            "UPDATE activity_dialog_state SET hot_page_offset_id=12,hot_window_max_id=12,"
            "hot_last_error='inconclusive_page' WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.execute(
            "UPDATE synced_dialogs SET status=?,history_depth_complete=1,last_synced_at=1,delta_message_id=? "
            "WHERE dialog_id=?",
            ("own_only" if defect == "own_only" else "synced", 11 if defect == "delta" else 12, dialog_id),
        )
        conn.executemany(
            "INSERT INTO messages(dialog_id,message_id,sent_at) VALUES(?,?,1)", [(dialog_id, 11), (dialog_id, 12)]
        )
        if defect == "account":
            conn.execute("UPDATE dialog_directory_state SET account_id=124")
        conn.commit()
        client = _FakeClient()
        if defect == "scope":
            client.cell.begin_change()
        writer = inline_writer(conn)
        recovery = HeldActivityRecovery(client, writer, asyncio.Event(), 123, 3600)
        task = asyncio.create_task(recovery.run())
        try:
            await asyncio.sleep(0)
            assert _get_state(conn, dialog_id)["hot_cursor"] == 10
            assert _get_state(conn, dialog_id)["hot_last_error"] == "inconclusive_page"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_inconclusive_page_is_held_across_restart_and_time(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000018
        _enroll(conn, dialog_id, hot_cursor=500)
        calls = _patch_sweep(
            monkeypatch, {dialog_id: [SweepResult(0, None, None, skip_reason=SkipReason.INCONCLUSIVE)]}
        )
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        selected = _selected_budget(adapter)
        receipt = await adapter.run_slice(selected)
        assert receipt.kind.value == "no_progress"
        state = _get_state(conn, dialog_id)
        assert state["hot_cursor"] == 500
        assert state["hot_last_error"] == "inconclusive_page"
        restarted = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        status = restarted.status(time.time() + 3600)
        assert status is None or status.selected is None or status.selected.key.target != f"peer:{dialog_id}"
        stale = await restarted.run_slice(selected)
        assert stale.kind.value == "stale"
        assert len(calls[dialog_id]) == 1


@pytest.mark.asyncio
async def test_shutdown_after_terminal_page_leaves_window_resumable(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000021
        _enroll(conn, dialog_id, hot_cursor=5)
        shutdown = asyncio.Event()

        async def finish_during_shutdown(*args: object, **kwargs: object) -> SweepResult:
            shutdown.set()
            return SweepResult(0, None, None, skip_reason=SkipReason.HISTORY_FLOOR)

        monkeypatch.setattr("mcp_telegram.activity_hot_sweep.sweep_peer_once", finish_during_shutdown)
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, shutdown, _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        receipt = await adapter.run_slice(_selected_budget(adapter))
        assert receipt.kind.value == "deferred"
        state = cast(
            tuple[int, int, int, str | None] | None,
            conn.execute(
                "SELECT hot_cursor,hot_page_offset_id,hot_window_max_id,hot_last_error "
                "FROM activity_dialog_state WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        assert state == (5, 0, 5, None)


@pytest.mark.asyncio
async def test_real_search_inconclusive_page_holds_sqlite_window(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def resolve(*args: object, **kwargs: object) -> object:
        return object()

    async def search(client: object, request: object, *, timeout_s: float) -> object:
        calls.append(request)
        return types.messages.ChannelMessages(pts=1, count=10, messages=[], topics=[], chats=[], users=[])

    monkeypatch.setattr("mcp_telegram.activity_peer_sweep.resolve_input_peer", resolve)
    monkeypatch.setattr("mcp_telegram.activity_peer_sweep.call_with_timeout", search)
    with _make_db() as conn:
        dialog_id = -100100000019
        _enroll(conn, dialog_id, hot_cursor=5)
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        receipt = await adapter.run_slice(_selected_budget(adapter))
        assert receipt.kind.value == "no_progress"
        assert _get_state(conn, dialog_id)["hot_last_error"] == "inconclusive_page"
        assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        SweepResult(1, 20, 30, continuation_safe=False),
        SweepResult(1, 50, 100),
        SweepResult(1, 5, 30),
    ],
)
async def test_unsafe_page_never_advances_window(monkeypatch: pytest.MonkeyPatch, result: SweepResult) -> None:
    with _make_db() as conn:
        dialog_id = -100100000020
        _enroll(conn, dialog_id, hot_cursor=5)
        conn.execute(
            "UPDATE activity_dialog_state SET hot_page_offset_id=100, hot_window_max_id=150 WHERE dialog_id=?",
            (dialog_id,),
        )
        conn.commit()
        _patch_sweep(monkeypatch, {dialog_id: [result]})
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        receipt = await adapter.run_slice(_selected_budget(adapter))
        assert receipt.kind.value == "no_progress"
        state = cast(
            tuple[int, int, int, str] | None,
            conn.execute(
                "SELECT hot_cursor, hot_page_offset_id, hot_window_max_id, hot_last_error "
                "FROM activity_dialog_state WHERE dialog_id=?",
                (dialog_id,),
            ).fetchone(),
        )
        assert state == (5, 100, 150, "inconclusive_page")


@pytest.mark.asyncio
async def test_hot_activity_adapter_full_page_without_min_id_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_db() as conn:
        dialog_id = -100100000017
        prior_cursor = 500
        _enroll(conn, dialog_id, hot_cursor=prior_cursor)
        fetched_ids = list(range(501, 601))
        _patch_sweep(
            monkeypatch,
            {
                dialog_id: [
                    SweepResult(
                        persisted=len(fetched_ids),
                        min_id=None,
                        max_id=max(fetched_ids),
                        skip_reason=SkipReason.NONE,
                        pages_fetched=1,
                        rpc_calls=1,
                        extracted=len(fetched_ids),
                        genuinely_new=len(fetched_ids),
                    )
                ]
            },
        )
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )

        await adapter.run_slice(_selected_budget(adapter))

        state = _get_state(conn, dialog_id)
        assert state["hot_cursor"] == prior_cursor
        assert state["hot_last_error"] == "inconclusive_page"
        assert state["hot_next_retry_at"] is None
        assert state["cold_status"] == "pending"
        assert state["cold_next_retry_at"] is None


@pytest.mark.asyncio
async def test_hot_sweep_includes_adjacent_id_with_exclusive_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[int] = []

    async def exclusive_sweep(*args: object, min_id: int, offset_id: int, **kwargs: object) -> SweepResult:
        del args, kwargs
        page = [message_id for message_id in [11] if message_id > min_id and (not offset_id or message_id < offset_id)]
        fetched.extend(page)
        return _make_sweep_result(page)

    monkeypatch.setattr("mcp_telegram.activity_hot_sweep.sweep_peer_once", exclusive_sweep)
    with _make_db() as conn:
        dialog_id = -100100000088
        _enroll(conn, dialog_id, hot_cursor=10)
        adapter = HotActivityDemandAdapter(
            _FakeClient(), conn, asyncio.Event(), _POLICY, _TEST_TIMEOUT_S, writer=inline_writer(conn), account_id=123
        )
        await adapter.run_slice(_selected_budget(adapter))
        assert fetched == [11]
        await adapter.run_slice(_selected_budget(adapter))
        assert _get_state(conn, dialog_id)["hot_cursor"] == 11


def test_hot_completed_cycle_advances_identity_when_new_count_does_not_advance_cursor() -> None:
    from mcp_telegram.activity_hot_sweep import _save_hot_completed_state

    with _make_db() as conn:
        dialog_id = -100100000019
        _enroll(conn, dialog_id, hot_cursor=20)
        for expected_streak in (1, 2):
            _save_hot_completed_state(
                conn, dialog_id, hot_cursor=20, completion_at=100, genuinely_new=1, policy=_POLICY
            )
            assert conn.execute(
                "SELECT hot_empty_streak,hot_last_sync_at FROM activity_dialog_state WHERE dialog_id=?", (dialog_id,)
            ).fetchone() == (expected_streak, 100)
