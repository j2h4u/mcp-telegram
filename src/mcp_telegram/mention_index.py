"""Check stored group and channel messages against the mention search profiles.

Triggers of migrations 119 to 121 queue a changed message in ``mention_checks``; all progress is in
the database. Local work only: no Telegram request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import cast

from .dialog_selector import SQLITE_INT64_MIN
from .entity_profile.repository import bound_profile_account
from .mention_matcher import Mention, MentionMatcher, MentionProfile, MentionVocabulary
from .sqlite_writer import SQLiteWriter
from .sync_db import open_sync_db_reader
from .sync_transactions import write_transaction

logger = logging.getLogger(__name__)

_BATCH = 500
_FILL_CHUNK = 20_000
_TICK_BUDGET_S = 20.0  # the daemon heartbeat waits for one run

_QUEUED_SQL = "SELECT dialog_id,message_id FROM mention_checks ORDER BY dialog_id,message_id LIMIT ?"
# A message that left the scope or the store reads as empty, so its mention goes.
# Of the account's own messages only the forward source is read.
_CANDIDATES_SQL = (
    'SELECT k.value->>0, k.value->>1, m.sender_id, CASE WHEN m."out"=0 THEN m.text END, f.fwd_from_peer_id, '
    "e.type, e.value FROM json_each(?) k "
    "LEFT JOIN messages m ON m.dialog_id=k.value->>0 AND m.message_id=k.value->>1 AND m.is_service=0 "
    "LEFT JOIN message_forwards f ON f.dialog_id=m.dialog_id AND f.message_id=m.message_id "
    "LEFT JOIN message_entities e ON e.dialog_id=m.dialog_id AND e.message_id=m.message_id "
    "AND m.\"out\"=0 AND e.type IN ('text_url','mention_name') "
    "ORDER BY k.key, e.offset, e.length, e.type"
)
_NEXT_CHUNK_END_SQL = (
    "SELECT dialog_id,message_id FROM messages WHERE dialog_id<0 AND (dialog_id,message_id)>(?,?) "
    "ORDER BY dialog_id,message_id LIMIT 1 OFFSET ?"
)
_ENQUEUE_SQL = (
    "INSERT OR IGNORE INTO mention_checks SELECT dialog_id,message_id FROM messages "
    "WHERE dialog_id<0 AND is_service=0 AND (dialog_id,message_id)>(?,?) "
    'AND (dialog_id,message_id)<=(?,?) AND ("out"=0 OR EXISTS ('
    "SELECT 1 FROM message_forwards f WHERE f.dialog_id=messages.dialog_id AND f.message_id=messages.message_id "
    "AND f.fwd_from_peer_id IS NOT NULL))"
)

type MessageKey = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Candidate:
    """What the matcher reads of one queued message."""

    key: MessageKey
    sender_id: int | None
    text: str | None
    entities: tuple[tuple[str, str | None], ...]
    forwarded_from: int | None


def read_vocabulary(conn: sqlite3.Connection, profiles: tuple[MentionProfile, ...]) -> MentionVocabulary | None:
    """The profiles with the account's current identity; None while no account is known."""
    account_id = bound_profile_account(conn)
    if account_id is None:
        return None
    row = cast(
        tuple[str | None] | None, conn.execute("SELECT username FROM entities WHERE id=?", (account_id,)).fetchone()
    )
    return MentionVocabulary(profiles, account_id, None if row is None else row[0])


def adopt_vocabulary(conn: sqlite3.Connection, vocabulary: MentionVocabulary) -> None:
    """Check the whole history again when the vocabulary is not the recorded one."""
    with write_transaction(conn):
        changed = conn.execute(
            "INSERT INTO mention_state(singleton,fingerprint,fill_dialog_id,fill_after_message) VALUES(1,?,?,0) "
            "ON CONFLICT(singleton) DO UPDATE SET fingerprint=excluded.fingerprint,"
            "fill_dialog_id=excluded.fill_dialog_id,fill_after_message=0 WHERE fingerprint!=excluded.fingerprint",
            # Without profiles there is nothing to find in the history.
            (vocabulary.fingerprint, SQLITE_INT64_MIN if vocabulary.profiles else None),
        ).rowcount
        if changed:
            conn.execute(
                "DELETE FROM message_mentions WHERE profile_id NOT IN (SELECT value FROM json_each(?))",
                (json.dumps([profile.id for profile in vocabulary.profiles]),),
            )
    if changed:
        logger.info("mention_history_check_started profiles=%d", len(vocabulary.profiles))


def enqueue_history_chunk(conn: sqlite3.Connection) -> bool:
    """Queue the next stored messages; whether some are still not queued."""
    with write_transaction(conn):
        cursor = cast(
            tuple[int, int] | None,
            conn.execute(
                "SELECT fill_dialog_id,fill_after_message FROM mention_state WHERE fill_dialog_id IS NOT NULL"
            ).fetchone(),
        )
        if cursor is None:
            return False
        end = cast(
            tuple[int, int] | None,
            conn.execute(_NEXT_CHUNK_END_SQL, (*cursor, _FILL_CHUNK - 1)).fetchone(),
        )
        conn.execute(_ENQUEUE_SQL, (*cursor, *((-1, 2**63 - 1) if end is None else end)))
        conn.execute("UPDATE mention_state SET fill_dialog_id=?,fill_after_message=?", tuple(end or (None, None)))
    return end is not None


def _read_candidates(conn: sqlite3.Connection, keys: Sequence[MessageKey]) -> list[Candidate]:
    messages: dict[MessageKey, tuple[int | None, str | None, int | None]] = {}
    entities: dict[MessageKey, list[tuple[str, str | None]]] = {}
    rows = cast(
        list[tuple[int, int, int | None, str | None, int | None, str | None, str | None]],
        conn.execute(_CANDIDATES_SQL, (json.dumps(keys),)).fetchall(),
    )
    for dialog_id, message_id, sender_id, text, forwarded_from, kind, value in rows:
        key = (dialog_id, message_id)
        messages[key] = (sender_id, text, forwarded_from)
        pairs = entities.setdefault(key, [])
        if kind is not None:
            pairs.append((kind, value))
    return [
        Candidate(key, sender_id, text, tuple(entities[key]), forwarded_from)
        for key, (sender_id, text, forwarded_from) in messages.items()
    ]


def match_queued(conn: sqlite3.Connection, matcher: MentionMatcher) -> list[tuple[Candidate, tuple[Mention, ...]]]:
    """The next queued messages and what the matcher found in each."""
    queued = cast(list[tuple[int, int]], conn.execute(_QUEUED_SQL, (_BATCH,)).fetchall())
    keys = [(dialog_id, message_id) for dialog_id, message_id in queued]
    return [
        (item, matcher.match(item.text, item.entities, (item.key[0], item.sender_id), item.forwarded_from))
        for item in _read_candidates(conn, keys)
    ]


def _record(conn: sqlite3.Connection, checked: Sequence[tuple[Candidate, tuple[Mention, ...]]], found_at: int) -> None:
    conn.executemany(
        "DELETE FROM message_mentions WHERE dialog_id=? AND message_id=? AND NOT EXISTS ("
        "SELECT 1 FROM json_each(?) WHERE value->>0=profile_id AND value->>1=signal)",
        ((*item.key, json.dumps([(m.profile_id, m.signal) for m in mentions])) for item, mentions in checked),
    )
    conn.executemany(
        "INSERT INTO message_mentions(dialog_id,message_id,profile_id,signal,kind,term,found_at) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(dialog_id,message_id,profile_id,signal) DO UPDATE SET kind=excluded.kind,term=excluded.term",
        (
            (*item.key, mention.profile_id, mention.signal, mention.kind, mention.term, found_at)
            for item, mentions in checked
            for mention in mentions
        ),
    )
    conn.executemany("DELETE FROM mention_checks WHERE dialog_id=? AND message_id=?", (item.key for item, _ in checked))


def publish_matches(
    conn: sqlite3.Connection, matches: Sequence[tuple[Candidate, tuple[Mention, ...]]], *, found_at: int
) -> tuple[int, int]:
    """Record the findings and dequeue; a message that changed since it was read stays queued.

    Returns how many messages were checked and how many of them are mentions.
    """
    with write_transaction(conn):
        current = {item.key: item for item in _read_candidates(conn, [item.key for item, _ in matches])}
        checked = [(item, mentions) for item, mentions in matches if current[item.key] == item]
        _record(conn, checked, found_at)
    return len(checked), sum(bool(mentions) for _, mentions in checked)


def mention_checks_unfinished(conn: sqlite3.Connection, profiles: tuple[MentionProfile, ...]) -> bool:
    """Whether some stored message is not yet checked against the current vocabulary."""
    if not profiles:
        return False
    vocabulary = read_vocabulary(conn, profiles)
    return (
        vocabulary is None
        or conn.execute(
            "SELECT 1 FROM mention_state WHERE fingerprint=? AND fill_dialog_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM mention_checks)",
            (vocabulary.fingerprint,),
        ).fetchone()
        is None
    )


@dataclass(frozen=True, slots=True)
class MentionIndexer:
    writer: SQLiteWriter
    db_path: Path
    profiles: tuple[MentionProfile, ...]

    async def run(self, stop: asyncio.Event) -> None:
        """Work through the queue for at most one tick budget."""
        vocabulary = await asyncio.to_thread(self._load_vocabulary)
        if vocabulary is None:
            return
        await self.writer.run(partial(adopt_vocabulary, vocabulary=vocabulary))
        while not stop.is_set() and await self.writer.run(enqueue_history_chunk):
            pass
        await self._check_queued(MentionMatcher(vocabulary), stop)

    async def _check_queued(self, matcher: MentionMatcher, stop: asyncio.Event) -> None:
        deadline = time.monotonic() + _TICK_BUDGET_S
        checked = found = 0
        while not stop.is_set() and time.monotonic() < deadline:
            matches = await asyncio.to_thread(self._match_batch, matcher)
            if not matches:
                break
            done, mentions = await self.writer.run(partial(publish_matches, matches=matches, found_at=int(time.time())))
            if not done:
                break
            checked, found = checked + done, found + mentions
        if checked:
            logger.info("mention_check checked=%d found=%d", checked, found)

    def _load_vocabulary(self) -> MentionVocabulary | None:
        with closing(open_sync_db_reader(self.db_path)) as conn:
            return read_vocabulary(conn, self.profiles)

    def _match_batch(self, matcher: MentionMatcher) -> list[tuple[Candidate, tuple[Mention, ...]]]:
        with closing(open_sync_db_reader(self.db_path)) as conn:
            return match_queued(conn, matcher)
