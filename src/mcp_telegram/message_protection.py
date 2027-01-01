"""Which stored messages belong to the account's conversations in one dialog."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from typing import cast

from .models import GENERAL_TOPIC_ID
from .own_only_contracts import CHANNEL_PEER_ID_OFFSET
from .topics.catalog import TopicCatalogRepository

# The evidence of a conversation is the account's own messages (``:own``) and the ids of ``:evidence``.
# Anchors are the evidence, its ancestors and the descendants of own messages. Descendants of an
# ancestor or of other evidence are not followed: under a channel post that would keep every comment.
# Only a topic dialog separates neighbours by topic, by the rule of ``topic_of``. ``position`` is twice the count of non-service messages so far, plus one on a service
# message, so one RANGE frame spans N non-service neighbours on each side of either kind.
_ANCHORS_CTE = """
WITH RECURSIVE
own(id) AS (SELECT message_id FROM messages WHERE :own AND dialog_id=:dialog AND out=1 AND is_service=0),
up(id) AS (
    SELECT id FROM own
    UNION
    SELECT value FROM json_each(:evidence)
    UNION
    SELECT m.reply_to_msg_id FROM up CROSS JOIN messages m ON m.dialog_id=:dialog AND m.message_id=up.id
    WHERE m.reply_to_msg_id IS NOT NULL AND COALESCE(m.reply_to_peer_id,:peer) IN (:peer,:dialog)
),
down(id) AS (
    SELECT id FROM own
    UNION
    SELECT m.message_id FROM down CROSS JOIN messages m INDEXED BY idx_messages_reply
    ON m.dialog_id=:dialog AND m.reply_to_msg_id=down.id
    WHERE COALESCE(m.reply_to_peer_id,:peer) IN (:peer,:dialog)
),
anchors(id) AS (SELECT id FROM up UNION SELECT id FROM down)
"""
_PROTECTED_SQL = (
    _ANCHORS_CTE
    + """,
topical AS (
    SELECT message_id, is_service, CASE WHEN :by_topic THEN
           CASE WHEN forum_topic_id IN (SELECT value FROM json_each(:topics)) THEN forum_topic_id ELSE :general END
           END AS topic
    FROM messages WHERE dialog_id=:dialog
),
positioned AS (
    SELECT message_id, topic, is_service, message_id IN (SELECT id FROM anchors) AS anchor,
           2 * SUM(is_service=0) OVER (PARTITION BY topic ORDER BY message_id) + is_service AS position
    FROM topical
),
nearby AS (
    SELECT message_id, is_service, anchor, MAX(anchor) OVER (
        PARTITION BY topic ORDER BY position RANGE BETWEEN :span PRECEDING AND :span FOLLOWING
    ) AS near_anchor
    FROM positioned
)
SELECT message_id FROM nearby WHERE anchor OR (near_anchor AND is_service=0)
"""
)


def has_topics(conn: sqlite3.Connection, dialog_id: int) -> bool:
    """A forum, or a dialog whose observed capability has topics (private bot topics)."""
    return (
        TopicCatalogRepository(conn).known_capability(dialog_id) is True
        or conn.execute("SELECT 1 FROM dialogs WHERE dialog_id=? AND lower(type)='forum'", (dialog_id,)).fetchone()
        is not None
    )


def topic_ids(conn: sqlite3.Connection, dialog_id: int) -> frozenset[int] | None:
    """The catalogued topics of a topic dialog; None for a dialog without topics."""
    return TopicCatalogRepository(conn).known_topic_ids(dialog_id) if has_topics(conn, dialog_id) else None


def topic_of(forum_topic_id: int | None, topics: frozenset[int] | None) -> int | None:
    """Any value but a catalogued topic names a reply thread of General; None outside topic dialogs."""
    if topics is None:
        return None
    return forum_topic_id if forum_topic_id in topics else GENERAL_TOPIC_ID


def peer_id_of(dialog_id: int) -> int:
    """The bare peer id by which a reply names this dialog."""
    return -dialog_id - CHANNEL_PEER_ID_OFFSET if dialog_id < -CHANNEL_PEER_ID_OFFSET else -dialog_id


def _exact_mentions(conn: sqlite3.Connection, dialog_id: int) -> list[int]:
    rows = cast(
        list[tuple[int]],
        conn.execute(
            "SELECT message_id FROM message_mentions WHERE dialog_id=? AND kind='exact'", (dialog_id,)
        ).fetchall(),
    )
    return [message_id for (message_id,) in rows]


def _message_ids(
    conn: sqlite3.Connection, sql: str, dialog_id: int, evidence: Collection[int], parameters: Mapping[str, object]
) -> frozenset[int]:
    bound = {"dialog": dialog_id, "peer": peer_id_of(dialog_id), "evidence": json.dumps(sorted(evidence))}
    rows = cast(list[tuple[int]], conn.execute(sql, {**bound, **parameters}).fetchall())
    return frozenset(message_id for (message_id,) in rows)


def anchor_message_ids(conn: sqlite3.Connection, dialog_id: int) -> frozenset[int]:
    """Own messages and exact mentions with their ancestors (stored or only referenced), and own descendants."""
    exact = _exact_mentions(conn, dialog_id)
    return _message_ids(conn, _ANCHORS_CTE + "SELECT id FROM anchors", dialog_id, exact, {"own": True})


def followed_message_ids(conn: sqlite3.Connection, dialog_id: int) -> frozenset[int]:
    """Own messages and their descendants: the anchors whose replies are anchors too."""
    return _message_ids(conn, _ANCHORS_CTE + "SELECT id FROM down", dialog_id, (), {"own": True})


def near_message_ids(
    conn: sqlite3.Connection, dialog_id: int, evidence: Collection[int], *, own: bool, context: int
) -> frozenset[int]:
    """The anchors of this evidence and ``context`` neighbours, per topic where topics exist."""
    topics = topic_ids(conn, dialog_id)
    return _message_ids(
        conn,
        _PROTECTED_SQL,
        dialog_id,
        evidence,
        {
            "own": own,
            "span": 2 * context,
            "by_topic": topics is not None,
            "topics": json.dumps(sorted(topics or ())),
            "general": GENERAL_TOPIC_ID,
        },
    )


def protected_message_ids(conn: sqlite3.Connection, dialog_id: int, *, context: int) -> frozenset[int]:
    """What retention keeps: near the account's own messages or any exact mention."""
    return near_message_ids(conn, dialog_id, _exact_mentions(conn, dialog_id), own=True, context=context)
