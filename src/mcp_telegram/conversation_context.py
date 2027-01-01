"""Download the messages around the account's conversations that were never stored.

Work is the anchor set of ``message_protection`` minus the settled anchors. One slice reads
one page for one dialog; all progress is in the database.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Flag, auto
from pathlib import Path
from typing import Protocol, cast

from .entity_profile.repository import bound_profile_account
from .hydration_queue import HydrationPriority
from .image_authorization import ScopeToken
from .message_contracts import ReceivedMessage, StoredMessage
from .message_expiry import release_messages
from .message_history.contracts import (
    MESSAGE_HISTORY_PAGE_SIZE,
    MessageHistoryAccessLostError,
    MessageHistoryUnavailableError,
)
from .message_history.telegram_adapter import (
    BoundedHistoryQuery,
    HistoryPeerUnknownError,
    fetch_bounded_history,
)
from .message_protection import anchor_message_ids, followed_message_ids, peer_id_of, topic_ids, topic_of
from .messages.sqlite_bundle import ReceivedMessageScopeChangedError, persist_received_messages
from .messages.telegram_adapter import extract_received_messages
from .models import GENERAL_TOPIC_ID
from .observation_order import allocate_observation_order
from .reactions.contracts import ReactionAggregateSource, ReactionObservationBoundary
from .reactions.persistence import allocate_observation_boundary
from .sqlite_writer import SQLiteWriter
from .sync_db import open_sync_db_reader
from .sync_transactions import write_transaction
from .telegram_demand import DemandStatus, DurableDemandAdapter, RpcAttemptBudget, durable_demand_context
from .telegram_demand_progress import SliceOutcome, SliceOutcomeKind, WorkKey, WorkRevision
from .telegram_rpc_consumers import DemandKind
from .telegram_rpc_scheduler import rpc_attempt_budget

logger = logging.getLogger(__name__)

_MATURITY_S = 24 * 60 * 60  # the messages that follow an anchor need time to exist
_RECHECK_S = 6 * 60 * 60
_UNKNOWN_TOPIC = -1  # an unstored anchor of a forum

_DIALOGS_SQL = (
    "SELECT s.dialog_id, COALESCE(c.next_check_at,0), COALESCE(c.revision,0) FROM synced_dialogs s "
    "LEFT JOIN conversation_context_state c USING(dialog_id) "
    "WHERE s.dialog_id<0 AND s.status!='access_lost' AND (:dialog IS NULL OR s.dialog_id=:dialog) "
    "AND NOT EXISTS (SELECT 1 FROM full_history_enrollment e WHERE e.dialog_id=s.dialog_id AND e.enabled=1) "
    "AND (EXISTS (SELECT 1 FROM messages m WHERE m.dialog_id=s.dialog_id AND m.is_deleted IN (0,1) "
    "AND m.is_service=0 AND m.out=1) "
    "OR EXISTS (SELECT 1 FROM message_mentions t WHERE t.dialog_id=s.dialog_id AND t.kind='exact')) ORDER BY 2,1"
)


class _ScopedClient(Protocol):
    def capture_image_scope(self) -> ScopeToken | None: ...

    def claim_image_scope(self, token: ScopeToken) -> bool: ...


class Sides(Flag):
    """The sides of an anchor whose context is proven."""

    NONE = 0
    OLDER = auto()
    NEWER = auto()
    BOTH = OLDER | NEWER


@dataclass(frozen=True, slots=True)
class _Probe:
    """The anchor the next page is for, and the sides earlier pages finished with."""

    anchor_id: int
    pages: int = 0
    sides: Sides = Sides.NONE

    @property
    def aim(self) -> Sides:
        """The one side a later page reads; the first page reads around the anchor."""
        if not self.pages:
            return Sides.NONE
        return Sides.NEWER if Sides.OLDER in self.sides else Sides.OLDER


@dataclass(frozen=True, slots=True)
class _Plan:
    """The unsettled anchors of one dialog, read before the request."""

    dialog_id: int
    anchors: frozenset[int]
    followed: frozenset[int]  # anchors whose replies belong to the conversation
    pending: tuple[tuple[int, int | None], ...]  # anchor and its topic
    topics: frozenset[int] | None  # None: the dialog has no topics
    probe: _Probe | None  # None: nothing is old enough to ask for


@dataclass(frozen=True, slots=True)
class _Page:
    """One returned history window and the id interval it covers without gaps."""

    query: BoundedHistoryQuery
    received: tuple[ReceivedMessage, ...]
    low: int
    high: int


@dataclass(frozen=True, slots=True)
class _Finding:
    """What one page shows about one anchor."""

    sides: Sides
    context: tuple[int, ...]
    absent: bool = False
    young: bool = False

    @property
    def settles(self) -> bool:
        return not self.young and (self.absent or self.sides is Sides.BOTH)


@dataclass(frozen=True, slots=True)
class _Verdict:
    """What one page lets the dialog keep, settle and ask for next."""

    keep: frozenset[int]
    settled: frozenset[int]
    probe: _Probe | None


def _anchor_topic(row: tuple[int, int | None] | None, topics: frozenset[int] | None) -> int | None:
    if row is None:
        return None if topics is None else _UNKNOWN_TOPIC
    return topic_of(row[1], topics)


def _read_plan(conn: sqlite3.Connection, dialog_id: int, now: int) -> _Plan:
    anchors = anchor_message_ids(conn, dialog_id)
    settled = {
        message_id
        for (message_id,) in cast(
            list[tuple[int]],
            conn.execute("SELECT message_id FROM conversation_context_settled WHERE dialog_id=?", (dialog_id,)),
        )
    }
    topics = topic_ids(conn, dialog_id)
    pending: list[tuple[int, int | None]] = []
    ready: list[int] = []
    for anchor in sorted(anchors - settled):
        row = cast(
            tuple[int, int | None] | None,
            conn.execute(
                "SELECT sent_at,forum_topic_id FROM messages WHERE dialog_id=? AND message_id=?", (dialog_id, anchor)
            ).fetchone(),
        )
        pending.append((anchor, _anchor_topic(row, topics)))
        if row is None or row[0] <= now - _MATURITY_S:
            ready.append(anchor)
    state = cast(
        tuple[int | None, int, int] | None,
        conn.execute(
            "SELECT probe_message_id,probe_pages,probe_sides FROM conversation_context_state WHERE dialog_id=?",
            (dialog_id,),
        ).fetchone(),
    )
    probe = None
    if state is not None and state[0] in ready:
        probe = _Probe(cast(int, state[0]), state[1], Sides(state[2]))
    elif ready:
        probe = _Probe(ready[0])
    return _Plan(dialog_id, anchors, followed_message_ids(conn, dialog_id), tuple(pending), topics, probe)


def _page_query(plan: _Plan, probe: _Probe, context: int) -> BoundedHistoryQuery:
    """Aim the first page forward to cover a cluster; aim later ones at the unproven side."""
    anchor, limit = probe.anchor_id, MESSAGE_HISTORY_PAGE_SIZE
    offset_id, add_offset = anchor, min(2 * context, limit // 2) - limit
    if probe.aim is Sides.OLDER:
        offset_id, add_offset = anchor + 1, -1  # the anchor and what precedes it
    elif probe.aim is Sides.NEWER:
        add_offset = 1 - limit  # the anchor and what follows it
    topic = dict(plan.pending)[anchor]
    return BoundedHistoryQuery(
        plan.dialog_id,
        offset_id,
        None,
        add_offset,
        limit,
        None if topic in (None, _UNKNOWN_TOPIC, GENERAL_TOPIC_ID) else topic,
    )


def _build_page(query: BoundedHistoryQuery, raw: Sequence[object]) -> _Page:
    """The interval ends at the outermost returned ids: a short page does not prove that history ends."""
    bodies = extract_received_messages(raw)
    ids = [item.bundle.message.message_id for item in bodies]
    received = tuple(item for item in bodies if item.bundle.message.dialog_id == query.dialog_id)
    return _Page(query, received, min(ids, default=query.offset_id), max(ids, default=query.offset_id - 1))


class _PageEvidence:
    def __init__(self, plan: _Plan, page: _Page, context: int, young_after: int) -> None:
        self._page, self.context, self._young_after = page, context, young_after
        self.rows: dict[int, StoredMessage] = {
            item.bundle.message.message_id: item.bundle.message for item in page.received
        }
        self._neighbours: dict[int | None, list[int]] = {}
        for message_id, row in sorted(self.rows.items()):
            if not row.is_service:
                self._neighbours.setdefault(topic_of(row.forum_topic_id, plan.topics), []).append(message_id)
        self._topics = plan.topics

    def about(self, anchor: int, topic: int | None) -> _Finding | None:
        """None when the page says nothing about this anchor."""
        row = self.rows.get(anchor)
        if row is None and not (self._page.low <= anchor <= self._page.high and self._reads(topic)):
            return None
        if row is not None:
            topic = topic_of(row.forum_topic_id, self._topics)
        ids = self._neighbours.get(topic, [])
        older = ids[max(0, bisect_left(ids, anchor) - self.context) : bisect_left(ids, anchor)]
        newer = ids[bisect_right(ids, anchor) :][: self.context]
        return _Finding(
            self._proven(older, newer),
            (*older, *newer),
            absent=row is None,
            young=row is not None and row.sent_at > self._young_after,
        )

    def _proven(self, older: list[int], newer: list[int]) -> Sides:
        """A side is proven only by enough neighbours; an edge of history costs that side its own page."""
        sides = Sides.NONE
        if len(older) == self.context:
            sides |= Sides.OLDER
        if len(newer) == self.context:
            sides |= Sides.NEWER
        return sides

    def _reads(self, topic: int | None) -> bool:
        """A topic page proves absence only for messages of its topic."""
        return self._page.query.topic_id in (None, topic)


def _is_direct_reply(row: StoredMessage, plan: _Plan) -> bool:
    """Replies to an ancestor are other people's branches: under a channel post, every comment."""
    if row.reply_to_msg_id not in plan.followed:
        return False
    if row.reply_to_peer_id not in (None, plan.dialog_id, peer_id_of(plan.dialog_id)):
        return False
    # In a forum, every plain message of a topic names the topic's first message.
    return plan.topics is None or row.reply_to_msg_id != topic_of(row.forum_topic_id, plan.topics)


def _kept(plan: _Plan, evidence: _PageEvidence, findings: Iterable[_Finding]) -> frozenset[int]:
    """Anchors, their context and the replies that continue the conversation; the rest is dropped."""
    keep = {message_id for message_id, row in evidence.rows.items() if _is_direct_reply(row, plan)}
    keep.update(plan.anchors & evidence.rows.keys())
    for finding in findings:
        keep.update(finding.context)
    return frozenset(keep)


def _judge(plan: _Plan, probe: _Probe, page: _Page, context: int, young_after: int) -> _Verdict:
    evidence = _PageEvidence(plan, page, context, young_after)
    findings = {
        anchor: finding for anchor, topic in plan.pending if (finding := evidence.about(anchor, topic)) is not None
    }
    keep = _kept(plan, evidence, findings.values())
    settled = frozenset(anchor for anchor, finding in findings.items() if finding.settles)
    target = findings.get(probe.anchor_id)
    if probe.anchor_id in settled or (target is not None and target.young):
        return _Verdict(keep, settled, None)
    # A side that had a page of its own is finished, proven or not: at most three pages per anchor.
    sides = probe.sides | probe.aim | (Sides.NONE if target is None else target.sides)
    if sides is Sides.BOTH:
        return _Verdict(keep, settled | {probe.anchor_id}, None)
    return _Verdict(keep, settled, _Probe(probe.anchor_id, probe.pages + 1, sides))


@dataclass(frozen=True, slots=True)
class _Request:
    """The fences taken before the request, applied when its answer is published."""

    scope: ScopeToken
    order: int
    reactions: ReactionObservationBoundary


@dataclass(slots=True)
class ConversationContextDemandAdapter(DurableDemandAdapter):
    """One history page per slice for the dialog that was checked longest ago."""

    client: _ScopedClient
    conn: sqlite3.Connection
    db_path: Path = field(kw_only=True)
    writer: SQLiteWriter = field(kw_only=True)
    account_id: int = field(kw_only=True)
    context: int = field(kw_only=True)
    inaccessible_retry: timedelta = field(kw_only=True)
    demand_kind = DemandKind.CONVERSATION_CONTEXT_PAGE

    def status(self, now: float, *, excluded: frozenset[WorkRevision] = frozenset()) -> DemandStatus | None:
        del now
        if bound_profile_account(self.conn) != self.account_id:
            return None
        for dialog_id, next_check_at, revision in self._dialogs(self.conn, None):
            selected = self._work(dialog_id, revision)
            if selected not in excluded:
                return DemandStatus(release_at=float(next_check_at), selected=selected)
        return None

    async def run_slice(self, budget: RpcAttemptBudget) -> SliceOutcome:
        selected = budget.selected
        if selected is None:
            raise ValueError("conversation context demand requires a selected revision")
        dialog_id = int(selected.key.target)
        current = next(iter(self._dialogs(self.conn, dialog_id)), None)
        scope = self.client.capture_image_scope()
        if current is None or self._work(dialog_id, current[2]) != selected:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        if scope is None or scope.scope.account_id != self.account_id:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        now = int(time.time())
        if current[1] > now:
            return SliceOutcome(selected, SliceOutcomeKind.DEFERRED)
        plan = await asyncio.to_thread(self._load_plan, dialog_id, now)
        try:
            revision = await self._advance(plan, scope, budget, now)
        except ReceivedMessageScopeChangedError:
            return SliceOutcome(selected, SliceOutcomeKind.STALE)
        except (MessageHistoryAccessLostError, HistoryPeerUnknownError) as exc:
            revision = await self._back_off(dialog_id, exc)
        except MessageHistoryUnavailableError:
            return SliceOutcome(selected, SliceOutcomeKind.RETRYABLE_FAILURE)
        return SliceOutcome(selected, SliceOutcomeKind.PROGRESSED, str(revision))

    async def _advance(self, plan: _Plan, scope: ScopeToken, budget: RpcAttemptBudget, now: int) -> int:
        if plan.probe is None:
            return await self.writer.run(lambda db: self._rest(db, plan, now))
        return await self._read_page(plan, plan.probe, scope, budget)

    def _work(self, dialog_id: int, revision: int) -> WorkRevision:
        return WorkRevision(WorkKey(self.demand_kind, self.account_id, str(dialog_id)), str(revision))

    @staticmethod
    def _dialogs(conn: sqlite3.Connection, dialog_id: int | None) -> list[tuple[int, int, int]]:
        return cast(list[tuple[int, int, int]], conn.execute(_DIALOGS_SQL, {"dialog": dialog_id}).fetchall())

    def _load_plan(self, dialog_id: int, now: int) -> _Plan:
        with closing(open_sync_db_reader(self.db_path)) as conn:
            return _read_plan(conn, dialog_id, now)

    async def _read_page(self, plan: _Plan, probe: _Probe, scope: ScopeToken, budget: RpcAttemptBudget) -> int:
        def fence(db: sqlite3.Connection) -> _Request:
            with write_transaction(db):
                return _Request(
                    scope,
                    allocate_observation_order(db),
                    allocate_observation_boundary(db, ReactionAggregateSource.HISTORY),
                )

        request = await self.writer.run(fence)
        query = _page_query(plan, probe, self.context)
        with durable_demand_context(self.demand_kind):
            with rpc_attempt_budget(budget):
                raw = await fetch_bounded_history(self.client, query)
        now = int(time.time())
        page = _build_page(query, raw)
        verdict = _judge(plan, probe, page, self.context, now - _MATURITY_S)
        return await self.writer.run(lambda db: self._publish(db, plan, request, page, verdict))

    def _publish(self, db: sqlite3.Connection, plan: _Plan, request: _Request, page: _Page, verdict: _Verdict) -> int:
        with write_transaction(db):
            if not self._dialogs(db, plan.dialog_id):
                raise ReceivedMessageScopeChangedError
            kept = tuple(item for item in page.received if item.bundle.message.message_id in verdict.keep)
            persist_received_messages(
                db,
                kept,
                scope=request.scope,
                claim_scope=self.client.claim_image_scope,
                observation_order=request.order,
                expected_dialog_id=plan.dialog_id,
                reaction_boundary=request.reactions,
                requested_history=True,
                hydration_priority=HydrationPriority.BACKFILL,
            )
            release_messages(db, plan.dialog_id, tuple(verdict.keep))
            now = int(time.time())
            db.executemany(
                "INSERT OR IGNORE INTO conversation_context_settled VALUES(?,?,?)",
                ((plan.dialog_id, anchor, now) for anchor in verdict.settled),
            )
            pending = sum(anchor not in verdict.settled for anchor, _ in plan.pending)
            revision = self._save_state(db, plan.dialog_id, now, pending, verdict.probe)
        if not pending:
            self._log_settled(db, plan)
        return revision

    def _rest(self, db: sqlite3.Connection, plan: _Plan, now: int) -> int:
        with write_transaction(db):
            return self._save_state(db, plan.dialog_id, now + _RECHECK_S, len(plan.pending), None)

    @staticmethod
    def _save_state(
        db: sqlite3.Connection, dialog_id: int, next_check_at: int, pending: int, probe: _Probe | None
    ) -> int:
        row = cast(
            tuple[int],
            db.execute(
                "INSERT INTO conversation_context_state"
                "(dialog_id,next_check_at,revision,pending,probe_message_id,probe_pages,probe_sides) "
                "VALUES(?,?,1,?,?,?,?) ON CONFLICT(dialog_id) DO UPDATE SET "
                "next_check_at=excluded.next_check_at,revision=revision+1,pending=excluded.pending,"
                "probe_message_id=excluded.probe_message_id,probe_pages=excluded.probe_pages,"
                "probe_sides=excluded.probe_sides RETURNING revision",
                (
                    dialog_id,
                    next_check_at,
                    pending,
                    None if probe is None else probe.anchor_id,
                    0 if probe is None else probe.pages,
                    0 if probe is None else probe.sides.value,
                ),
            ).fetchone(),
        )
        return row[0]

    async def _back_off(self, dialog_id: int, error: Exception) -> int:
        """Leave an inaccessible dialog alone for days; only access lifecycle owners change its status."""

        def save(db: sqlite3.Connection) -> int:
            with write_transaction(db):
                row = cast(
                    tuple[int],
                    db.execute(
                        "INSERT INTO conversation_context_state(dialog_id,next_check_at,revision) VALUES(?,?,1) "
                        "ON CONFLICT(dialog_id) DO UPDATE SET next_check_at=excluded.next_check_at,"
                        "revision=revision+1 RETURNING revision",
                        (dialog_id, int(time.time()) + int(self.inaccessible_retry.total_seconds())),
                    ).fetchone(),
                )
            logger.warning("conversation_context_backoff dialog_id=%d error_type=%s", dialog_id, type(error).__name__)
            return row[0]

        return await self.writer.run(save)

    @staticmethod
    def _log_settled(db: sqlite3.Connection, plan: _Plan) -> None:
        remaining = cast(tuple[int], db.execute("SELECT TOTAL(pending) FROM conversation_context_state").fetchone())
        logger.info(
            "conversation_context_dialog_settled dialog_id=%d anchors=%d remaining_total=%d",
            plan.dialog_id,
            len(plan.anchors),
            remaining[0],
        )
