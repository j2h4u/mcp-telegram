from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mcp_telegram.message_fact_refresh import (
    _NEXT_READ_AT_RELEASE_SQL,
    MessageFactRefreshDemandAdapter,
    MessageFactRefreshDeps,
    MessageFactRefreshPolicy,
    _claim_reaction_pages,
    _cutoff_backlog_suppressed,
    _next_release_at,
    _reaction_candidates,
    _read_at_candidates,
    _terminal_read_at_suppressed,
    refresh_message_facts_once,
)
from mcp_telegram.models import ReadMessage
from mcp_telegram.reactions import ReactionDetailRefresher
from mcp_telegram.reactions.detail import ReactionDetailResult
from mcp_telegram.telegram_demand import DemandStatus, RpcAttemptBudget, RpcAttemptBudgetExhaustedError
from mcp_telegram.telegram_demand_progress import SliceOutcome, SliceOutcomeKind
from mcp_telegram.telegram_fact_queries import (
    _persist_message_too_old,
    _refresh_stale_read_at_facts,
    persist_read_at,
)
from mcp_telegram.telegram_reading import ReadDateFetchResult, ReadDateReason, TelegramReadReceiptGateway
from mcp_telegram.telegram_rpc_consumers import TelegramRpcSource
from mcp_telegram.telegram_rpc_scheduler import RpcAdmissionClosedError, rpc_scope
from tests.history_enrollment_helpers import seed_full_history_enrollment
from tests.sqlite_writer_helpers import inline_writer


def _make_db(path: str | Path = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE synced_dialogs (
            dialog_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            read_outbox_max_id INTEGER
        );
        CREATE TABLE full_history_enrollment (
            dialog_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),

            updated_at INTEGER NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE entities (
            id INTEGER PRIMARY KEY,
            type TEXT NOT NULL
        );
        CREATE TABLE dialogs (
            dialog_id INTEGER PRIMARY KEY,
            type TEXT
        );
        CREATE TABLE messages (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            sent_at INTEGER NOT NULL,
            out INTEGER NOT NULL,
            media_kind TEXT,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (dialog_id, message_id)
        );
        CREATE TABLE message_reaction_aggregate_state (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            observed_at INTEGER NOT NULL,
            observation_sequence INTEGER NOT NULL,
            source TEXT NOT NULL,
            source_rank INTEGER NOT NULL,
            aggregate_row_count INTEGER NOT NULL,
            can_see_list INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        );
        CREATE TABLE message_reaction_event_status (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            aggregate_generation INTEGER NOT NULL,
            detail_generation INTEGER NOT NULL DEFAULT 0,
            display_generation INTEGER NOT NULL DEFAULT 0,
            published_generation INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            checked_at INTEGER NOT NULL DEFAULT 0,
            next_offset TEXT,
            next_attempt_at INTEGER,
            staged_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (dialog_id, message_id)
        );
        CREATE TABLE message_read_facts (
            dialog_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            read_at INTEGER,
            checked_at INTEGER NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL CHECK (reason IN (
                'resolved', 'date_omitted', 'message_not_read_yet', 'flood_wait',
                'transient', 'message_too_old', 'privacy_restricted',
                'not_mutual_contact', 'invalid_target', 'access_lost'
            )),
            next_attempt_at INTEGER,
            PRIMARY KEY (dialog_id, message_id)
        ) WITHOUT ROWID;
        CREATE INDEX idx_reaction_detail_pending_due
        ON message_reaction_event_status(dialog_id, COALESCE(next_attempt_at, 0), message_id)
        WHERE status='stale' OR (status IN ('partial','unavailable') AND next_attempt_at IS NOT NULL);
        CREATE INDEX idx_message_reaction_detail_due
        ON message_reaction_event_status(status, next_attempt_at, aggregate_generation);
        CREATE TABLE read_date_expiry_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            expired_through_sent_at INTEGER,
            observed_at INTEGER,
            witness_dialog_id INTEGER,
            witness_message_id INTEGER
        ) WITHOUT ROWID;
        INSERT INTO read_date_expiry_state(singleton) VALUES (1);
        CREATE INDEX idx_message_read_facts_checked
        ON message_read_facts(dialog_id, checked_at);
        CREATE INDEX idx_message_read_facts_next_attempt
        ON message_read_facts(dialog_id, next_attempt_at)
        WHERE next_attempt_at IS NOT NULL;
        CREATE TABLE reaction_detail_pacing_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            window_started_at INTEGER NOT NULL,
            release_at INTEGER NOT NULL,
            claimed_pages INTEGER NOT NULL DEFAULT 0,
            started_pages INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO reaction_detail_pacing_state VALUES (1, 0, 0, 0, 0);
        """
    )
    return conn


def _policy(*, reaction_max: int = 10, read_at_max: int = 10) -> MessageFactRefreshPolicy:
    return MessageFactRefreshPolicy(
        reaction_max_messages_per_cycle=reaction_max,
        read_at_max_messages_per_cycle=read_at_max,
        pause_seconds=0.01,
        read_at_ttl_seconds=600,
    )


def _reaction_status(conn: sqlite3.Connection, now: float) -> DemandStatus | None:
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, object()),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    return _message_adapter(deps, _policy(read_at_max=0)).status(now)


def _message_adapter(*args: object, **kwargs: object) -> MessageFactRefreshDemandAdapter:
    return MessageFactRefreshDemandAdapter(*args, account_id=1, **kwargs)  # type: ignore[arg-type]


async def _run_message_adapter(adapter: MessageFactRefreshDemandAdapter, *, limit: int = 1) -> SliceOutcome | None:
    status = adapter.status(adapter._deps.clock())
    if status is None or status.selected is None:
        return None
    return await adapter.run_slice(RpcAttemptBudget(limit=limit, selected=status.selected))


@pytest.mark.asyncio
async def test_read_date_progress_receipt_is_owned_by_accepted_sqlite_write() -> None:
    conn = _make_db()
    conn.executescript(
        "INSERT INTO synced_dialogs VALUES (20, 'synced', 1);"
        "INSERT INTO entities VALUES (20, 'user');"
        "INSERT INTO messages VALUES (20, 1, 100, 1, NULL, 0);"
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    class Gateway:
        def __init__(self, *, compete: bool) -> None:
            self.compete = compete

        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            del entity
            if self.compete:
                persist_read_at(conn, 20, message_id, read_at=7, checked_at=101, status="complete", reason="resolved")
            return ReadDateFetchResult(read_at=8, status="complete")

    def build_adapter(*, compete: bool) -> MessageFactRefreshDemandAdapter:
        return _message_adapter(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, Gateway(compete=compete)),
                writer=inline_writer(conn),
                clock=lambda: 200,
            ),
            _policy(reaction_max=0),
        )

    committed = await _run_message_adapter(build_adapter(compete=False))
    assert committed is not None
    assert committed.kind is SliceOutcomeKind.PROGRESSED
    assert committed.committed_revision == "('complete', 8, 'resolved')"

    conn.execute("DELETE FROM message_read_facts")
    conn.commit()
    no_receipt = await _run_message_adapter(build_adapter(compete=True))
    assert no_receipt is not None
    assert no_receipt.kind is SliceOutcomeKind.NO_PROGRESS
    assert no_receipt.committed_revision is None
    assert conn.execute("SELECT read_at FROM message_read_facts WHERE dialog_id=20 AND message_id=1").fetchone() == (7,)
    conn.close()


class _ReadReceiptGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[object, int]] = []

    async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
        self.calls.append((entity, message_id))
        return ReadDateFetchResult(read_at=1_700_000_000 + message_id, status="complete")


class _BlockingReadReceiptGateway:
    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
        del entity, message_id
        self.entered.set()
        await asyncio.Event().wait()
        return ReadDateFetchResult(status="complete")


class _FailingReadReceiptGateway:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
        del entity, message_id
        raise self.error


def _budget_exhausted_error() -> Exception:
    return RpcAttemptBudgetExhaustedError("slice budget exhausted")


def _admission_closed_error() -> Exception:
    with rpc_scope(TelegramRpcSource.READ_RECEIPT_PROBE) as scope:
        return RpcAdmissionClosedError(scope, "scheduler closed")


def _seed_reaction_candidates(conn: sqlite3.Connection, count: int = 8) -> None:
    conn.execute("INSERT INTO synced_dialogs VALUES (1, 'synced', NULL)")
    seed_full_history_enrollment(conn, 1, enabled=True)
    for message_id in range(1, count + 1):
        conn.execute("INSERT INTO messages VALUES (1, ?, ?, 0, NULL, 0)", (message_id, message_id))
        conn.execute(
            "INSERT INTO message_reaction_aggregate_state VALUES (1, ?, 1, 1, ?, 'history', 1, 1, NULL)",
            (message_id, message_id),
        )
        conn.execute(
            "INSERT INTO message_reaction_event_status "
            "(dialog_id, message_id, aggregate_generation, status, checked_at, next_attempt_at) "
            "VALUES (1, ?, 1, 'stale', 1, 1)",
            (message_id,),
        )
    conn.commit()


@pytest.mark.asyncio
async def test_selected_reaction_sibling_progresses_and_stale_revision_is_rejected() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=2)
    calls: list[int] = []

    class ProgressingRefresher:
        async def refresh_one(self, dialog_id: int, message_id: int, generation: int, **kwargs: object) -> object:
            del dialog_id, generation, kwargs
            calls.append(message_id)
            return SimpleNamespace(
                fetched_pages=1,
                stop_cycle=False,
                status="complete",
                committed_revision="accepted",
                committed_terminal=False,
                retry_after=None,
            )

    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, ProgressingRefresher()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
            clock=lambda: 100,
        ),
        _policy(read_at_max=0),
    )
    blocked = adapter.status(100)
    assert blocked is not None and blocked.selected is not None
    selected = adapter.status(100, excluded=frozenset({blocked.selected}))
    assert selected is not None and selected.selected is not None
    assert selected.selected.key.target != blocked.selected.key.target
    _, dialog_id, message_id = selected.selected.key.target.split(":")
    selected_message_id = int(message_id)
    selected_dialog_id = int(dialog_id)

    budget = RpcAttemptBudget(limit=1, selected=selected.selected)
    outcome = await adapter.run_slice(budget)
    assert outcome.kind is SliceOutcomeKind.PROGRESSED
    assert calls == [selected_message_id]

    conn.execute(
        "UPDATE message_reaction_aggregate_state SET generation=2 WHERE dialog_id=? AND message_id=?",
        (selected_dialog_id, selected_message_id),
    )
    conn.commit()
    stale = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=selected.selected))
    assert stale.kind is SliceOutcomeKind.STALE
    assert calls == [selected_message_id]
    conn.close()


class _RecordingReactionRefresher:
    def __init__(self, calls: list[int], result: ReactionDetailResult | None = None) -> None:
        self.calls = calls
        self.result = result or ReactionDetailResult("partial", fetched_pages=1)

    async def refresh_one(
        self, dialog_id: int, message_id: int, generation: int, **kwargs: object
    ) -> ReactionDetailResult:
        cancellation_event = kwargs.get("cancellation_event")
        del dialog_id, generation
        self.calls.append(message_id)
        if isinstance(cancellation_event, asyncio.Event) and cancellation_event.is_set():
            return ReactionDetailResult("cancelled")
        return self.result


@pytest.mark.asyncio
async def test_reaction_pacing_caps_repeated_slices_and_opens_next_window() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn)
    calls: list[int] = []
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    policy = MessageFactRefreshPolicy(
        reaction_max_messages_per_cycle=10,
        read_at_max_messages_per_cycle=0,
        pause_seconds=0,
        read_at_ttl_seconds=600,
        reaction_detail_max_pages_per_cycle=5,
        reaction_detail_cycle_seconds=600,
    )

    for _ in range(3):
        conn.commit()
        await refresh_message_facts_once(deps, policy, now=100)
    assert len(calls) == 5
    assert conn.execute(
        "SELECT window_started_at, release_at, claimed_pages, started_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (100, 700, 5, 5)

    conn.commit()
    await refresh_message_facts_once(deps, policy, now=699)
    assert len(calls) == 5
    conn.commit()
    await refresh_message_facts_once(deps, policy, now=700)
    assert len(calls) == 10
    conn.close()


@pytest.mark.asyncio
async def test_reaction_pacing_claim_survives_cancellation_and_restart(tmp_path: object) -> None:
    path = cast(Path, tmp_path) / "sync.db"
    conn = _make_db(path)
    _seed_reaction_candidates(conn)
    calls: list[int] = []
    event = asyncio.Event()
    policy = MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600)
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    conn.commit()
    await refresh_message_facts_once(deps, policy, now=100, shutdown_event=event)
    assert len(calls) == 5
    event.set()
    conn.commit()
    await refresh_message_facts_once(deps, policy, now=100, shutdown_event=event)
    assert len(calls) == 5
    conn.close()

    reopened = sqlite3.connect(path)
    calls.clear()
    reopened_deps = MessageFactRefreshDeps(
        reopened,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(reopened),
    )
    await refresh_message_facts_once(reopened_deps, policy, now=100)
    assert calls == []
    assert reopened.execute("SELECT claimed_pages, started_pages FROM reaction_detail_pacing_state").fetchone() == (
        5,
        5,
    )
    reopened.close()


@pytest.mark.asyncio
async def test_open_reaction_window_accepts_only_one_claim_batch() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=2)
    calls: list[int] = []
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    policy = MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600)

    conn.commit()
    await refresh_message_facts_once(deps, policy, now=100)
    conn.execute("INSERT INTO messages VALUES (1, 3, 3, 0, NULL, 0)")
    conn.execute("INSERT INTO message_reaction_aggregate_state VALUES (1, 3, 1, 1, 3, 'history', 1, 1, NULL)")
    conn.execute(
        "INSERT INTO message_reaction_event_status "
        "(dialog_id, message_id, aggregate_generation, status, checked_at, next_attempt_at) "
        "VALUES (1, 3, 1, 'stale', 1, 1)"
    )
    conn.commit()
    conn.commit()
    await refresh_message_facts_once(deps, policy, now=101)
    assert len(calls) == 2
    assert conn.execute(
        "SELECT window_started_at, release_at, claimed_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (100, 700, 2)
    conn.close()


def test_concurrent_reaction_claims_share_one_window(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    conn = _make_db(path)
    _seed_reaction_candidates(conn)
    conn.close()

    def claim() -> int:
        worker_conn = sqlite3.connect(path, timeout=5)
        try:
            return len(
                _claim_reaction_pages(
                    worker_conn,
                    now=100,
                    max_pages=5,
                    cycle_seconds=600,
                    candidate_limit=10,
                )
            )
        finally:
            worker_conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(lambda _: claim(), range(2)))

    assert results == [0, 5]
    check = sqlite3.connect(path)
    assert check.execute(
        "SELECT window_started_at, release_at, claimed_pages, started_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (100, 700, 5, 0)
    check.close()


@pytest.mark.asyncio
async def test_empty_reaction_scan_does_not_open_or_reset_window() -> None:
    conn = _make_db()
    calls: list[int] = []
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    policy = MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600)

    conn.commit()
    await refresh_message_facts_once(deps, policy, now=100)
    assert calls == []
    assert conn.execute(
        "SELECT window_started_at, release_at, claimed_pages, started_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (0, 0, 0, 0)
    conn.close()


@pytest.mark.asyncio
async def test_set_shutdown_skips_reaction_claim() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    calls: list[int] = []
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    shutdown_event = asyncio.Event()
    shutdown_event.set()
    conn.commit()
    await refresh_message_facts_once(
        deps,
        MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600),
        now=100,
        shutdown_event=shutdown_event,
    )
    assert calls == []
    assert conn.execute(
        "SELECT window_started_at, release_at, claimed_pages, started_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (0, 0, 0, 0)
    conn.close()


@pytest.mark.asyncio
async def test_demand_adapter_passes_shutdown_to_message_fact_refresh() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    calls: list[int] = []
    shutdown_event = asyncio.Event()
    shutdown_event.set()
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600),
        shutdown_event=shutdown_event,
    )

    conn.commit()
    await _run_message_adapter(adapter, limit=1)

    assert calls == []
    assert conn.execute(
        "SELECT window_started_at, release_at, claimed_pages, started_pages FROM reaction_detail_pacing_state"
    ).fetchone() == (0, 0, 0, 0)
    conn.close()


@pytest.mark.asyncio
async def test_reaction_flood_wait_extends_durable_release() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    calls: list[int] = []
    result = ReactionDetailResult("unavailable", failure_kind="flood_wait", retry_after=1_000)
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls, result)),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
        clock=lambda: 350,
    )
    conn.commit()
    await refresh_message_facts_once(
        deps,
        MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600),
        now=100,
    )
    assert conn.execute("SELECT release_at FROM reaction_detail_pacing_state").fetchone() == (1_350,)
    conn.close()


@pytest.mark.asyncio
async def test_read_date_runs_before_reaction_when_both_lanes_are_due() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 2);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 2, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    order: list[str] = []

    class OrderedReadGateway(_ReadReceiptGateway):
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            order.append("read")
            return await super().fetch_outbox_read_date(entity, message_id)

    class OrderedReactionRefresher(_RecordingReactionRefresher):
        async def refresh_one(
            self, dialog_id: int, message_id: int, generation: int, **kwargs: object
        ) -> ReactionDetailResult:
            order.append("reaction")
            return await super().refresh_one(dialog_id, message_id, generation, **kwargs)

    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, OrderedReactionRefresher([])),
            cast(TelegramReadReceiptGateway, OrderedReadGateway()),
            writer=inline_writer(conn),
        ),
        MessageFactRefreshPolicy(10, 1, 0, 600, 5, 600),
        now=2_000,
    )
    assert order == ["read", "reaction"]
    conn.close()


def test_open_reaction_pacing_boundary_does_not_hide_due_read_dates() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    conn.execute("UPDATE reaction_detail_pacing_state SET release_at=700 WHERE singleton=1")
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 2);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 2, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, object()),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
    )
    policy = MessageFactRefreshPolicy(10, 1, 0, 600, 5, 600)
    status = _message_adapter(deps, policy).status(100)
    assert not any("FROM message_reaction_aggregate_state a" in query for query in queries)
    assert status is not None
    assert status.release_at == 0
    conn.close()


@pytest.mark.asyncio
async def test_cached_retry_boundary_restarts_empty_sweep_when_due() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    conn.execute(
        "UPDATE message_reaction_event_status SET status='partial', next_offset=NULL, next_attempt_at=120 "
        "WHERE dialog_id=1 AND message_id=1"
    )
    conn.commit()
    clock = [100]
    calls: list[int] = []
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
            clock=lambda: clock[0],
        ),
        MessageFactRefreshPolicy(10, 0, 0, 600, 5, 600),
    )

    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    before_due = adapter.status(119)
    at_due = adapter.status(120)
    clock[0] = 120
    conn.commit()
    await _run_message_adapter(adapter, limit=1)

    assert before_due is not None and before_due.release_at == 120
    assert at_due is not None and at_due.release_at == 120
    assert calls == [1]
    conn.close()


@pytest.mark.asyncio
async def test_late_page_partial_candidate_outranks_earlier_missing_candidate() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=257)
    conn.execute(
        "UPDATE message_reaction_event_status SET status='partial', next_offset='page-token', "
        "next_attempt_at=1 WHERE dialog_id=1 AND message_id=257"
    )
    conn.commit()
    calls: list[int] = []
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
            clock=lambda: 100,
        ),
        MessageFactRefreshPolicy(1, 0, 0, 600, 1, 600),
    )

    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    assert calls == [257]
    conn.commit()
    await _run_message_adapter(adapter, limit=1)

    assert calls == [257]
    conn.close()


def test_due_reaction_window_without_pacing_reads_normal_release() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=1)
    status = _reaction_status(conn, 100)
    assert status is not None and status.release_at == 1
    conn.close()


def test_terminal_reaction_does_not_hide_future_retry_release() -> None:
    conn = _make_db()
    try:
        _seed_reaction_candidates(conn, count=2)
        conn.execute(
            "UPDATE message_reaction_event_status SET status='unavailable', next_attempt_at=NULL "
            "WHERE dialog_id=1 AND message_id=1"
        )
        conn.execute(
            "UPDATE message_reaction_event_status SET status='partial', next_attempt_at=120 "
            "WHERE dialog_id=1 AND message_id=2"
        )
        conn.commit()

        status = _reaction_status(conn, 100)
        assert status is not None and status.release_at == 120
        assert _reaction_candidates(conn, stale_before_utc=100, limit=5) == []
        assert _reaction_candidates(conn, stale_before_utc=120, limit=5) == [(1, 2, 1, None)]
    finally:
        conn.close()


def test_reaction_candidates_do_not_scan_unrelated_messages() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=2)
    conn.executemany(
        "INSERT INTO messages VALUES (1, ?, ?, 0, NULL, 0)",
        ((message_id, message_id) for message_id in range(3, 10003)),
    )
    conn.execute("UPDATE message_reaction_event_status SET status='partial', next_offset='next' WHERE message_id=1")
    conn.commit()
    callbacks = 0

    def count_work() -> int:
        nonlocal callbacks
        callbacks += 1
        return 0

    conn.set_progress_handler(count_work, 100)
    assert _reaction_candidates(conn, stale_before_utc=100, limit=2) == [(1, 1, 1, "next"), (1, 2, 1, None)]
    assert callbacks < 20
    callbacks = 0
    assert _reaction_candidates(conn, stale_before_utc=100, limit=2, keys=[(1, 2), (1, 2)]) == [(1, 2, 1, None)]
    assert callbacks < 20
    conn.close()


@pytest.mark.parametrize("background_status", ["complete", "partial"])
def test_reaction_selection_skips_large_completed_and_future_history(background_status: str) -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=10001)
    conn.execute(
        "UPDATE message_reaction_event_status SET status=?, next_attempt_at=1000, next_offset='resume' "
        "WHERE message_id>1",
        (background_status,),
    )
    conn.commit()
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        _policy(read_at_max=0),
    )
    callbacks = 0

    def count_work() -> int:
        nonlocal callbacks
        callbacks += 1
        return 0

    conn.set_progress_handler(count_work, 100)
    status = adapter.status(100)
    assert status is not None and status.selected is not None
    assert status.selected.key.target == "reaction:1:1"
    assert callbacks < 30
    conn.set_progress_handler(None, 0)
    conn.execute("UPDATE message_reaction_event_status SET status='complete' WHERE message_id=1")
    conn.commit()
    callbacks = 0
    conn.set_progress_handler(count_work, 100)
    status = adapter.status(100)
    if background_status == "partial":
        assert status is not None and status.release_at == 1000
        assert status.selected is not None and status.selected.key.target == "reaction:1:2"
    else:
        assert status is None
    assert callbacks < 30
    conn.close()


def test_no_future_reaction_skips_per_dialog_probes() -> None:
    conn = _make_db()
    conn.executemany("INSERT INTO synced_dialogs VALUES (?, 'synced', NULL)", ((i,) for i in range(1, 101)))
    conn.executemany(
        "INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES (?,1,0)",
        ((i,) for i in range(1, 101)),
    )
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        _policy(read_at_max=0),
    )
    assert adapter.status(100) is None
    assert sum("SELECT 1 FROM message_reaction_event_status WHERE status IN" in sql for sql in queries) == 1
    assert not any("d.dialog_id=sd.dialog_id AND sd.dialog_id=" in sql for sql in queries)
    conn.close()


def test_future_reaction_selection_skips_excluded_revision_and_revalidates_target() -> None:
    conn = _make_db()
    _seed_reaction_candidates(conn, count=3)
    conn.executemany(
        "UPDATE message_reaction_event_status SET status='partial', next_attempt_at=? WHERE message_id=?",
        [(120, 1), (130, 2), (140, 3)],
    )
    conn.commit()
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        _policy(read_at_max=0),
    )
    first = adapter.status(100)
    assert first is not None and first.selected is not None and first.release_at == 120
    second = adapter.status(100, excluded=frozenset({first.selected}))
    assert second is not None and second.selected is not None and second.release_at == 130
    assert second.selected.key.target == "reaction:1:2"
    assert adapter.status(100, target="reaction:1:1") is None
    assert adapter.status(120, target="reaction:1:1") is not None
    conn.close()


def test_read_at_status_uses_one_release_query_per_selection() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 5);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    clock = [100]
    deps = MessageFactRefreshDeps(
        conn,
        cast(ReactionDetailRefresher, object()),
        cast(TelegramReadReceiptGateway, object()),
        writer=inline_writer(conn),
        clock=lambda: clock[0],
    )
    adapter = _message_adapter(deps, _policy(reaction_max=0))

    first = adapter.status(100)
    second = adapter.status(101)
    clock[0] = 160
    third = adapter.status(160)
    fourth = adapter.status(161)

    assert first is not None and first.release_at == 0
    assert second is not None and second.release_at == 0
    assert third is not None and third.release_at == 0
    assert fourth is not None and fourth.release_at == 0
    assert sum("MIN(CASE WHEN f.dialog_id IS NULL" in query for query in queries) == 4
    conn.close()


@pytest.mark.asyncio
async def test_empty_reaction_pages_have_bounded_vm_and_read_at_status_work() -> None:
    conn = _make_db()
    conn.executemany(
        "INSERT INTO message_reaction_aggregate_state VALUES (?, ?, 1, 1, ?, 'history', 1, 1, NULL)",
        ((dialog_id, message_id, message_id) for message_id in range(1, 6001) for dialog_id in (1,)),
    )
    conn.commit()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    clock = [100]
    observations: list[Mapping[str, object]] = []
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
            read_at_observer=observations.append,
            clock=lambda: clock[0],
        ),
        MessageFactRefreshPolicy(1, 1, 0, 600, 1, 600),
    )
    work_calls = [0]

    def limit_vm_work() -> int:
        work_calls[0] += 1
        return int(work_calls[0] > 200)

    conn.set_progress_handler(limit_vm_work, 200)
    maximum_page_callbacks = 0
    for index in range(24):
        work_calls[0] = 0
        conn.commit()
        await _run_message_adapter(adapter, limit=1)
        maximum_page_callbacks = max(maximum_page_callbacks, work_calls[0])
        assert work_calls[0] <= 200
        if index == 0:
            adapter.status(101)
            adapter.status(159)
            clock[0] = 160
            adapter.status(160)

    conn.set_progress_handler(None, 0)
    assert maximum_page_callbacks < 200
    assert sum("MIN(CASE WHEN f.dialog_id IS NULL" in query for query in queries) <= 2
    assert observations == []
    conn.close()


@pytest.mark.asyncio
async def test_frozen_reaction_upper_and_claim_revalidation() -> None:
    conn = _make_db()
    conn.execute("INSERT INTO synced_dialogs VALUES (1, 'synced', NULL)")
    seed_full_history_enrollment(conn, 1, enabled=True)
    conn.execute("INSERT INTO entities VALUES (1, 'channel')")
    conn.executemany(
        "INSERT INTO message_reaction_aggregate_state VALUES (1, ?, 1, 1, ?, 'history', 1, 1, NULL)",
        ((message_id, message_id) for message_id in range(1, 257)),
    )
    conn.commit()
    calls: list[int] = []
    clock = [0]
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, _RecordingReactionRefresher(calls)),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
            clock=lambda: clock[0],
        ),
        MessageFactRefreshPolicy(1, 0, 0, 600, 1, 600),
    )

    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    conn.execute("INSERT INTO message_reaction_aggregate_state VALUES (1, 257, 2, 1, 257, 'history', 1, 1, NULL)")
    conn.execute(
        "INSERT INTO message_reaction_event_status "
        "(dialog_id, message_id, aggregate_generation, status, next_attempt_at) VALUES (1, 257, 2, 'stale', 0)"
    )
    conn.execute("INSERT INTO messages VALUES (1, 257, 257, 0, NULL, 0)")
    conn.commit()
    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    assert calls == [257]
    clock[0] = 60
    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    conn.commit()
    await _run_message_adapter(adapter, limit=1)
    assert calls == [257]

    conn.close()
    conn = _make_db()
    _seed_reaction_candidates(conn, count=2)
    conn.execute(
        "UPDATE message_reaction_event_status SET status='partial', next_offset='fresh-offset', "
        "next_attempt_at=1, aggregate_generation=1 WHERE dialog_id=1 AND message_id=1"
    )
    conn.execute("UPDATE message_reaction_aggregate_state SET generation=3 WHERE dialog_id=1 AND message_id=1")
    conn.execute("UPDATE message_reaction_event_status SET aggregate_generation=3 WHERE dialog_id=1 AND message_id=1")
    conn.execute(
        "UPDATE message_reaction_event_status SET status='partial', next_attempt_at=200 "
        "WHERE dialog_id=1 AND message_id=2"
    )
    conn.execute("UPDATE reaction_detail_pacing_state SET release_at=0 WHERE singleton=1")
    conn.commit()
    selected = _claim_reaction_pages(
        conn,
        now=100,
        max_pages=2,
        cycle_seconds=600,
        candidate_limit=2,
        candidates=[(1, 1, 1, None), (1, 2, 1, None)],
    )
    assert selected == [(1, 1, 3, "fresh-offset")]
    conn.close()


def test_broadcast_reaction_details_are_excluded_from_all_scheduler_paths() -> None:
    conn = _make_db()
    try:
        for dialog_id, dialog_type, next_attempt_at in (
            (1, "channel", 10),
            (2, "supergroup", 200),
            (3, None, 300),
        ):
            if dialog_type is not None:
                conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,?)", (dialog_id, dialog_type))
            conn.execute("INSERT INTO synced_dialogs VALUES (?, 'synced', NULL)", (dialog_id,))
            seed_full_history_enrollment(conn, dialog_id, enabled=True)
            conn.execute("INSERT INTO messages VALUES (?,1,1,0,NULL,0)", (dialog_id,))
            conn.execute(
                "INSERT INTO message_reaction_aggregate_state VALUES (?,1,1,1,1,'history',1,1,NULL)",
                (dialog_id,),
            )
            conn.execute(
                "INSERT INTO message_reaction_event_status "
                "(dialog_id,message_id,aggregate_generation,detail_generation,status,checked_at,next_attempt_at) "
                "VALUES (?,1,1,1,'unavailable',0,?)",
                (dialog_id, next_attempt_at),
            )
        conn.commit()

        assert _reaction_candidates(conn, stale_before_utc=1_000, limit=10) == [
            (2, 1, 1, None),
            (3, 1, 1, None),
        ]
        status = _reaction_status(conn, 1000)
        assert status is not None and status.release_at == 200

        claimed = _claim_reaction_pages(
            conn,
            now=1_000,
            max_pages=3,
            cycle_seconds=600,
            candidate_limit=3,
            candidates=[(1, 1, 1, None), (2, 1, 1, None), (3, 1, 1, None)],
        )
        assert claimed == [(2, 1, 1, None), (3, 1, 1, None)]
        assert conn.execute("SELECT COUNT(*) FROM message_reaction_aggregate_state").fetchone() == (3,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_read_at_cycle_telemetry_is_aggregate_and_terminal_safe() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES
                (20, 1, 1000, 1, NULL, 0),
                (20, 2, 1001, 1, NULL, 0),
                (20, 3, 1002, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 2, NULL, 1000, 'missing', 'date_omitted', 1600),
            (20, 3, 1700000003, 1000, 'complete', 'resolved', NULL);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    observations: list[Mapping[str, object]] = []
    try:
        conn.commit()
        await refresh_message_facts_once(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, _ReadReceiptGateway()),
                writer=inline_writer(conn),
                read_at_observer=observations.append,
            ),
            _policy(reaction_max=0),
            now=2_000,
        )
    finally:
        conn.close()

    assert observations == [
        {
            "first_attempts": 1,
            "retry_attempts": 1,
            "terminal_suppressed": 1,
            "complete": 2,
            "missing": 0,
            "unavailable": 0,
            "reason_counts": {
                "resolved": 2,
                "date_omitted": 0,
                "message_not_read_yet": 0,
                "flood_wait": 0,
                "transient": 0,
                "message_too_old": 0,
                "privacy_restricted": 0,
                "not_mutual_contact": 0,
                "invalid_target": 0,
                "access_lost": 0,
            },
            "rpc_attempts": 2,
            "message_too_old_responses": 0,
            "invalid_cutoff_witnesses": 0,
            "locally_classified": 0,
            "cutoff_backlog_suppressed": 0,
            "cutoff_skipped": 0,
            "fresh_skipped": 0,
            "candidate_count": 2,
            "measurement_complete": True,
        }
    ]


@pytest.mark.asyncio
async def test_read_at_cycle_groups_interleaved_candidates_by_dialog() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10), (21, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user'), (21, 'user');
        INSERT INTO messages VALUES
            (20, 1, 400, 1, NULL, 0),
            (21, 1, 300, 1, NULL, 0),
            (20, 2, 200, 1, NULL, 0),
            (21, 2, 100, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    seed_full_history_enrollment(conn, 21, enabled=True)
    calls: list[tuple[int, int]] = []

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            calls.append((int(cast(int, entity)), message_id))
            return ReadDateFetchResult(status="complete", read_at=1700000000 + message_id)

    try:
        assert [
            (message.dialog_id, message.message_id)
            for message in _read_at_candidates(conn, stale_before_utc=1000, limit=10)
        ] == [
            (20, 1),
            (21, 1),
            (20, 2),
            (21, 2),
        ]
        conn.commit()
        await refresh_message_facts_once(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, Gateway()),
                writer=inline_writer(conn),
            ),
            MessageFactRefreshPolicy(10, 4, 0, 600, 5, 600),
            now=1000,
        )
    finally:
        conn.close()

    assert calls == [(20, 1), (20, 2), (21, 1), (21, 2)]


@pytest.mark.asyncio
async def test_read_at_attempt_telemetry_distinguishes_equal_message_ids_across_dialogs() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10), (21, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user'), (21, 'user');
            INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0), (21, 1, 1001, 1, NULL, 0);
            INSERT INTO message_read_facts VALUES (20, 1, NULL, 1000, 'missing', 'date_omitted', 1600);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    seed_full_history_enrollment(conn, 21, enabled=True)
    observations: list[Mapping[str, object]] = []
    try:
        conn.commit()
        await refresh_message_facts_once(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, _ReadReceiptGateway()),
                writer=inline_writer(conn),
                read_at_observer=observations.append,
            ),
            _policy(reaction_max=0),
            now=2_000,
        )
    finally:
        conn.close()

    assert observations[0]["first_attempts"] == 1
    assert observations[0]["retry_attempts"] == 1


@pytest.mark.asyncio
async def test_canceled_read_at_cycle_publishes_no_incomplete_telemetry() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    gateway = _BlockingReadReceiptGateway()
    observations: list[Mapping[str, object]] = []
    conn.commit()
    task = asyncio.create_task(
        refresh_message_facts_once(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, gateway),
                writer=inline_writer(conn),
                read_at_observer=observations.append,
            ),
            _policy(reaction_max=0),
            now=2_000,
        )
    )
    await gateway.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert observations == []
    assert conn.execute("SELECT COUNT(*) FROM message_read_facts").fetchone() == (0,)
    conn.close()


@pytest.mark.asyncio
async def test_message_too_old_cutoff_is_global_and_sent_at_based() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10), (21, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user'), (21, 'user');
        INSERT INTO messages VALUES
            (20, 1, 100, 1, NULL, 0),
            (20, 2, 300, 1, NULL, 0),
            (21, 1, 50, 1, NULL, 0),
            (21, 2, 301, 1, NULL, 0),
            (21, 3, 302, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    seed_full_history_enrollment(conn, 21, enabled=True)
    calls: list[tuple[int, int]] = []
    observations: list[Mapping[str, object]] = []

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            dialog_id = int(cast(int, entity))
            calls.append((dialog_id, message_id))
            if (dialog_id, message_id) == (20, 2):
                return ReadDateFetchResult(status="unavailable", reason=ReadDateReason.MESSAGE_TOO_OLD)
            return ReadDateFetchResult(read_at=1_700_000_000, status="complete")

    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, Gateway()),
            writer=inline_writer(conn),
            read_at_observer=observations.append,
        ),
        _policy(reaction_max=0, read_at_max=10),
        now=2_000,
    )

    assert calls == [(21, 3), (21, 2), (21, 1), (20, 2)]
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (300,)
    assert conn.execute(
        "SELECT message_id, reason FROM message_read_facts WHERE dialog_id=20 ORDER BY message_id"
    ).fetchall() == [(1, "message_too_old"), (2, "message_too_old")]
    assert conn.execute(
        "SELECT message_id, reason FROM message_read_facts WHERE dialog_id=21 ORDER BY message_id"
    ).fetchall() == [(1, "resolved"), (2, "resolved"), (3, "resolved")]
    assert [message.message_id for message in _read_at_candidates(conn, stale_before_utc=2_000, limit=10)] == []

    first_observation = observations[0]
    assert first_observation["candidate_count"] == 5
    assert first_observation["rpc_attempts"] == 4
    assert cast(int, first_observation["first_attempts"]) + cast(int, first_observation["retry_attempts"]) == 4
    assert first_observation["message_too_old_responses"] == 1
    assert first_observation["locally_classified"] == 1
    assert first_observation["cutoff_backlog_suppressed"] == 0
    assert first_observation["cutoff_skipped"] == 1
    assert first_observation["fresh_skipped"] == 0

    # History imported after the witness remains outside both candidate and
    # release SQL, so it cannot trigger a gateway call.
    conn.execute("INSERT INTO messages VALUES (20, 3, 200, 1, NULL, 0)")
    conn.commit()
    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, Gateway()),
            writer=inline_writer(conn),
            read_at_observer=observations.append,
        ),
        _policy(reaction_max=0, read_at_max=10),
        now=2_001,
    )
    assert _read_at_candidates(conn, stale_before_utc=2_001, limit=10) == []
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) is None
    assert calls == [(21, 3), (21, 2), (21, 1), (20, 2)]
    second_observation = observations[1]
    assert second_observation["candidate_count"] == 0
    assert second_observation["rpc_attempts"] == 0
    assert second_observation["cutoff_backlog_suppressed"] == 1
    assert second_observation["cutoff_skipped"] == 0
    assert second_observation["fresh_skipped"] == 0
    conn.close()


def test_older_message_too_old_witness_does_not_advance_or_reclassify() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 2);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 100, 1, NULL, 0), (20, 2, 300, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 2, NULL, 1000, 'unavailable', 'message_too_old', NULL);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.execute(
        "UPDATE read_date_expiry_state SET expired_through_sent_at=300, observed_at=1000, "
        "witness_dialog_id=20, witness_message_id=2 WHERE singleton=1"
    )
    conn.commit()

    classified = _persist_message_too_old(conn, 20, 1, sent_at=100, checked_at=2000)

    assert classified == 0
    assert conn.execute(
        "SELECT expired_through_sent_at, observed_at, witness_dialog_id, witness_message_id FROM read_date_expiry_state"
    ).fetchone() == (300, 1000, 20, 2)
    assert conn.execute("SELECT COUNT(*) FROM message_read_facts WHERE reason='message_too_old'").fetchone() == (2,)
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE full_history_enrollment SET enabled=0 WHERE dialog_id=20",
        "UPDATE synced_dialogs SET status='access_lost' WHERE dialog_id=20",
        "UPDATE synced_dialogs SET read_outbox_max_id=0 WHERE dialog_id=20",
        "UPDATE entities SET type='channel' WHERE id=20",
        "UPDATE messages SET is_deleted=1 WHERE dialog_id=20 AND message_id=1",
        "UPDATE messages SET sent_at=101 WHERE dialog_id=20 AND message_id=1",
        "INSERT INTO message_read_facts VALUES (20,1,150,2000,'complete','resolved',NULL)",
    ],
)
async def test_witness_invalidated_during_rpc_cannot_advance_cutoff(change: str) -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 1);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 100, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            conn.execute(change)
            conn.commit()
            return ReadDateFetchResult(status="unavailable", reason=ReadDateReason.MESSAGE_TOO_OLD)

    accepted: list[str] = []
    await _refresh_stale_read_at_facts(
        Gateway(),
        20,
        [ReadMessage(message_id=1, sent_at=100, dialog_id=20, out=1)],
        writer=inline_writer(conn),
        stale_before_utc=2000,
        checked_at=2000,
        read_at_ttl_seconds=600,
        accepted_revisions=accepted,
    )
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (None,)
    assert accepted == []
    if change.startswith("INSERT"):
        assert conn.execute("SELECT read_at FROM message_read_facts").fetchone() == (150,)
    else:
        assert conn.execute("SELECT COUNT(*) FROM message_read_facts").fetchone() == (0,)
    conn.close()


def test_cutoff_classifies_retryable_tail_but_preserves_terminal_facts() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 5);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES
            (20, 1, 100, 1, NULL, 0), (20, 2, 300, 1, NULL, 0),
            (20, 3, 90, 1, NULL, 0), (20, 4, 80, 1, NULL, 0),
            (20, 5, 70, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 1, NULL, 1000, 'missing', 'message_not_read_yet', 5000),
            (20, 3, NULL, 1000, 'unavailable', 'transient', 5000),
            (20, 4, 1700000004, 1000, 'complete', 'resolved', NULL),
            (20, 5, NULL, 1000, 'unavailable', 'privacy_restricted', NULL);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    classified = _persist_message_too_old(conn, 20, 2, sent_at=300, checked_at=2000)

    assert classified == 2
    assert conn.execute("SELECT message_id, reason FROM message_read_facts ORDER BY message_id").fetchall() == [
        (1, "message_too_old"),
        (2, "message_too_old"),
        (3, "message_too_old"),
        (4, "resolved"),
        (5, "privacy_restricted"),
    ]
    conn.close()


def test_cutoff_candidate_and_release_partition_matches_eligible_set() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 8);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES
            (20, 1, 101, 1, NULL, 0), (20, 2, 102, 1, NULL, 0),
            (20, 3, 103, 1, NULL, 0), (20, 4, 104, 1, NULL, 0),
            (20, 5, 100, 1, NULL, 0), (20, 6, 99, 1, NULL, 0),
            (20, 7, 98, 1, NULL, 0), (20, 8, 97, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 2, NULL, 1000, 'unavailable', 'transient', 2000),
            (20, 3, 1700000003, 1000, 'complete', 'resolved', NULL),
            (20, 4, NULL, 1000, 'unavailable', 'privacy_restricted', NULL),
            (20, 6, NULL, 1000, 'unavailable', 'transient', 2000),
            (20, 7, 1700000007, 1000, 'complete', 'resolved', NULL),
            (20, 8, NULL, 1000, 'unavailable', 'privacy_restricted', NULL);
        UPDATE read_date_expiry_state SET expired_through_sent_at=100 WHERE singleton=1;
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    assert [message.message_id for message in _read_at_candidates(conn, stale_before_utc=2000, limit=10)] == [2, 1]
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) == 0
    assert _cutoff_backlog_suppressed(conn, 2000) == 2

    # A witness at the boundary advances the cutoff; only the newer retryable
    # row remains in the candidate/release partition, while the covered tail
    # is classified locally.
    assert _persist_message_too_old(conn, 20, 1, sent_at=101, checked_at=2001) == 2
    assert [message.message_id for message in _read_at_candidates(conn, stale_before_utc=2000, limit=10)] == [2]
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) == 2000
    assert _cutoff_backlog_suppressed(conn, 2000) == 0
    assert conn.execute("SELECT message_id, reason FROM message_read_facts ORDER BY message_id").fetchall() == [
        (1, "message_too_old"),
        (2, "transient"),
        (3, "resolved"),
        (4, "privacy_restricted"),
        (5, "message_too_old"),
        (6, "message_too_old"),
        (7, "resolved"),
        (8, "privacy_restricted"),
    ]
    conn.close()


@pytest.mark.asyncio
async def test_fresh_recheck_skip_is_counted_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mcp_telegram.telegram_fact_queries as fact_queries

    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 1);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()
    calls: list[int] = []

    def selected_then_fresh(
        connection: sqlite3.Connection,
        dialog_id: int,
        message_ids: tuple[int, ...],
        stale_before_utc: int,
    ) -> list[int]:
        del stale_before_utc
        connection.execute(
            "INSERT INTO message_read_facts VALUES (?, ?, NULL, ?, 'unavailable', 'transient', ?)",
            (dialog_id, message_ids[0], 2000, 3000),
        )
        connection.commit()
        return list(message_ids)

    monkeypatch.setattr(fact_queries, "stale_read_at_ids", selected_then_fresh)

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            del entity
            calls.append(message_id)
            return ReadDateFetchResult(status="complete", read_at=1700000000)

    metrics: dict[str, int] = {}
    await _refresh_stale_read_at_facts(
        Gateway(),
        20,
        [ReadMessage(message_id=1, sent_at=1000, dialog_id=20, out=1)],
        writer=inline_writer(conn),
        stale_before_utc=2000,
        checked_at=2000,
        read_at_ttl_seconds=600,
        cycle_metrics=metrics,
    )

    assert calls == []
    assert metrics == {"fresh_skipped": 1}
    conn.close()


def test_message_too_old_requires_a_clean_local_transaction() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 1);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 100, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.execute("UPDATE read_date_expiry_state SET observed_at=1000 WHERE singleton=1")
    assert conn.in_transaction

    with pytest.raises(RuntimeError, match="requires no open transaction"):
        _persist_message_too_old(conn, 20, 1, sent_at=100, checked_at=2000)

    assert conn.execute("SELECT expired_through_sent_at, observed_at FROM read_date_expiry_state").fetchone() == (
        None,
        1000,
    )
    conn.rollback()
    conn.close()


def test_future_dated_message_too_old_witness_fails_without_cutoff_or_classification() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 2);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 300, 1, NULL, 0), (20, 2, 100, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 2, NULL, 100, 'unavailable', 'transient', 5000);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    with pytest.raises(ValueError, match="0 < sent_at <= checked_at"):
        _persist_message_too_old(conn, 20, 1, sent_at=300, checked_at=200)

    assert conn.in_transaction is False
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (None,)
    assert conn.execute(
        "SELECT status, reason, next_attempt_at FROM message_read_facts WHERE dialog_id=20 AND message_id=2"
    ).fetchone() == ("unavailable", "transient", 5000)
    conn.close()


@pytest.mark.asyncio
async def test_corrected_invalid_witness_during_rpc_is_not_quarantined() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 1);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 300, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES (20, 1, NULL, 100, 'unavailable', 'transient', 200);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            conn.execute("UPDATE messages SET sent_at=150 WHERE dialog_id=20 AND message_id=1")
            conn.commit()
            return ReadDateFetchResult(status="unavailable", reason=ReadDateReason.MESSAGE_TOO_OLD)

    accepted: list[str] = []
    await _refresh_stale_read_at_facts(
        Gateway(),
        20,
        [ReadMessage(message_id=1, sent_at=300, dialog_id=20, out=1)],
        writer=inline_writer(conn),
        stale_before_utc=200,
        checked_at=200,
        read_at_ttl_seconds=600,
        accepted_revisions=accepted,
    )
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (None,)
    assert conn.execute("SELECT checked_at, reason, next_attempt_at FROM message_read_facts").fetchone() == (
        100,
        "transient",
        200,
    )
    assert accepted == []
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_sent_at", [0, -1, 300])
async def test_invalid_witness_is_quarantined_and_cycle_continues(invalid_sent_at: int) -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 2);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 300, 1, NULL, 0), (20, 2, 200, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES
            (20, 1, NULL, 200, 'unavailable', 'transient', 200);
        """
    )
    conn.execute("UPDATE messages SET sent_at=? WHERE dialog_id=20 AND message_id=1", (invalid_sent_at,))
    seed_full_history_enrollment(conn, 20, enabled=True)
    conn.commit()
    observations: list[Mapping[str, object]] = []
    calls: list[int] = []

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            del entity
            calls.append(message_id)
            if message_id == 1:
                return ReadDateFetchResult(status="unavailable", reason=ReadDateReason.MESSAGE_TOO_OLD)
            return ReadDateFetchResult(status="complete", read_at=1700000200)

    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, Gateway()),
            writer=inline_writer(conn),
            read_at_observer=observations.append,
        ),
        _policy(reaction_max=0, read_at_max=2),
        now=200,
    )

    assert calls == ([1, 2] if invalid_sent_at == 300 else [2, 1])
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (None,)
    assert conn.execute(
        "SELECT status, reason, next_attempt_at FROM message_read_facts WHERE dialog_id=20 AND message_id=1"
    ).fetchone() == ("unavailable", "message_too_old", None)
    assert conn.execute("SELECT checked_at FROM message_read_facts WHERE dialog_id=20 AND message_id=1").fetchone() == (
        200,
    )
    assert conn.execute(
        "SELECT status, reason FROM message_read_facts WHERE dialog_id=20 AND message_id=2"
    ).fetchone() == ("complete", "resolved")
    assert observations[0]["message_too_old_responses"] == 1
    assert observations[0]["invalid_cutoff_witnesses"] == 1
    assert observations[0]["locally_classified"] == 0

    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, Gateway()),
            writer=inline_writer(conn),
            read_at_observer=observations.append,
        ),
        _policy(reaction_max=0, read_at_max=2),
        now=201,
    )
    assert calls == ([1, 2] if invalid_sent_at == 300 else [2, 1])
    assert observations[1]["candidate_count"] == 0

    # The invalid witness remains recoverable by a real exact date, even when
    # that date arrives with an older local observation time.
    persist_read_at(
        conn,
        20,
        1,
        read_at=1700000300,
        checked_at=100,
        status="complete",
    )
    assert conn.execute(
        "SELECT status, reason, read_at FROM message_read_facts WHERE dialog_id=20 AND message_id=1"
    ).fetchone() == ("complete", "resolved", 1700000300)
    conn.close()


@pytest.mark.asyncio
async def test_privacy_outcome_does_not_advance_read_date_cutoff() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 1);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 100, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)

    class Gateway:
        async def fetch_outbox_read_date(self, entity: object, message_id: int) -> ReadDateFetchResult:
            del entity, message_id
            return ReadDateFetchResult(status="unavailable", reason=ReadDateReason.PRIVACY_RESTRICTED)

    conn.commit()
    await refresh_message_facts_once(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, Gateway()),
            writer=inline_writer(conn),
        ),
        _policy(reaction_max=0, read_at_max=1),
        now=2_000,
    )
    assert conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state").fetchone() == (None,)
    assert conn.execute(
        "SELECT status, reason, next_attempt_at FROM message_read_facts WHERE dialog_id=20 AND message_id=1"
    ).fetchone() == ("unavailable", "privacy_restricted", None)
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [_budget_exhausted_error, _admission_closed_error],
    ids=["budget-exhausted", "admission-closed"],
)
async def test_read_at_control_errors_leave_facts_and_telemetry_untouched(
    error_factory: Callable[[], Exception],
) -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    observations: list[Mapping[str, object]] = []
    error = error_factory()

    try:
        with pytest.raises(type(error)):
            conn.commit()
            await refresh_message_facts_once(
                MessageFactRefreshDeps(
                    conn,
                    cast(ReactionDetailRefresher, object()),
                    cast(TelegramReadReceiptGateway, _FailingReadReceiptGateway(error)),
                    writer=inline_writer(conn),
                    read_at_observer=observations.append,
                ),
                _policy(reaction_max=0),
                now=2_000,
            )
        assert conn.execute("SELECT COUNT(*) FROM message_read_facts").fetchone() == (0,)
        assert observations == []
    finally:
        conn.close()


def test_read_at_cursor_null_has_no_candidate_or_release() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', NULL);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 1, 1000, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)

    assert _read_at_candidates(conn, stale_before_utc=2_000, limit=10) == []
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) is None
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        _policy(reaction_max=0),
    )
    assert adapter.status(2_000) is None
    conn.close()


def test_read_at_message_above_cursor_is_excluded() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 5);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES
            (20, 5, 1000, 1, NULL, 0),
            (20, 6, 1001, 1, NULL, 0);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)

    assert [message.message_id for message in _read_at_candidates(conn, stale_before_utc=2_000, limit=10)] == [5]
    conn.close()


def test_terminal_read_at_set_has_no_status_or_release() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 5);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES (20, 5, 1000, 1, NULL, 0);
        INSERT INTO message_read_facts VALUES (20, 5, 1700000005, 1000, 'complete', 'resolved', NULL);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)
    adapter = _message_adapter(
        MessageFactRefreshDeps(
            conn,
            cast(ReactionDetailRefresher, object()),
            cast(TelegramReadReceiptGateway, object()),
            writer=inline_writer(conn),
        ),
        _policy(reaction_max=0),
    )

    assert _read_at_candidates(conn, stale_before_utc=2_000, limit=10) == []
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) is None
    assert adapter.status(2_000) is None
    conn.close()


def test_read_at_candidate_and_release_boundaries_match_v70_schedule() -> None:
    conn = _make_db()
    conn.executescript(
        """
        INSERT INTO synced_dialogs VALUES (20, 'synced', 10);
        INSERT INTO entities VALUES (20, 'user');
        INSERT INTO messages VALUES
            (20, 1, 1000, 1, NULL, 0),
            (20, 2, 1001, 1, NULL, 0),
            (20, 3, 1002, 1, NULL, 0),
            (20, 4, 1003, 1, NULL, 0),
            (20, 5, 1004, 1, NULL, 1);
        INSERT INTO message_read_facts VALUES
            (20, 1, NULL, 1000, 'unavailable', 'transient', 2000),
            (20, 2, NULL, 1000, 'unavailable', 'transient', 3000),
            (20, 3, NULL, 1000, 'unavailable', 'invalid_target', NULL),
            (20, 4, 1700000004, 1000, 'complete', 'resolved', NULL),
            (20, 5, NULL, 1000, 'unavailable', 'invalid_target', NULL);
        """
    )
    seed_full_history_enrollment(conn, 20, enabled=True)

    assert [message.message_id for message in _read_at_candidates(conn, stale_before_utc=2000, limit=10)] == [1]
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) == 2000
    assert _terminal_read_at_suppressed(conn) == 2

    conn.execute("UPDATE message_read_facts SET next_attempt_at = 3000 WHERE message_id = 1")
    conn.commit()
    assert _read_at_candidates(conn, stale_before_utc=2000, limit=10) == []
    assert _next_release_at(conn, _NEXT_READ_AT_RELEASE_SQL) == 3000

    conn.close()


@pytest.mark.asyncio
async def test_refresh_message_facts_once_respects_zero_budget() -> None:
    conn = _make_db()
    read_receipts = _ReadReceiptGateway()

    try:
        conn.commit()
        result = await refresh_message_facts_once(
            MessageFactRefreshDeps(
                conn,
                cast(ReactionDetailRefresher, object()),
                cast(TelegramReadReceiptGateway, read_receipts),
                writer=inline_writer(conn),
            ),
            _policy(reaction_max=0, read_at_max=0),
            now=2_000,
            shutdown_event=asyncio.Event(),
        )
    finally:
        conn.close()

    assert result.reaction_refreshed == 0
    assert read_receipts.calls == []
