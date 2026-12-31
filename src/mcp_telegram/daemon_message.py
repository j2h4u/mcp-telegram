"""Message serialization helpers for daemon API responses."""

import dataclasses
import json
import sqlite3
from collections.abc import Sequence
from typing import cast

from .formatter import format_reaction_counts
from .message_content import project_message_text
from .message_contracts import FORWARD_SOURCE_NAME_SQL
from .models import ContentKind, ReadMessage
from .reactions.contracts import ReactionFreshness
from .telegram_fact_queries import enrich_reaction_events, reaction_event_projection_by_message, read_at_map
from .telegram_message_projection import MessageLike as _MessageLike
from .telegram_message_projection import message_to_dict
from .todo_content import todo_content

__all__ = [
    "_MessageLike",
    "cached_reaction_freshness",
    "fetch_reaction_counts",
    "fetch_text_links",
    "message_to_dict",
    "project_cached_message_facts",
    "project_cached_message_facts_by_dialog",
    "project_read_message_content",
]


def cached_reaction_freshness(message_count: int) -> ReactionFreshness:
    """Return a local-only freshness marker for a projected message page."""
    return ReactionFreshness(
        requested_count=message_count,
        fresh_count=0,
        stale_count=0,
        refreshed_count=0,
        status="cached_only",
    )


def fetch_text_links_by_message(
    conn: sqlite3.Connection, keys: Sequence[tuple[int, int]]
) -> dict[tuple[int, int], list[tuple[int, int, str]]]:
    """Return persisted hidden links for a page of message identities."""
    if not keys:
        return {}
    facts = _batch_message_facts(
        conn,
        json.dumps(list(set(keys))),
        "message_entities",
        "offset, length, value",
        "AND type='text_url' AND value IS NOT NULL ORDER BY t.message_id, offset",
        optional=True,
    )
    return {
        key: [(int(cast(int | str, row[0])), int(cast(int | str, row[1])), str(row[2])) for row in rows]
        for key, rows in facts.items()
    }


def fetch_forward_sources_by_message(
    conn: sqlite3.Connection, keys: Sequence[tuple[int, int]]
) -> dict[tuple[int, int], str]:
    """Return the displayed source of every forwarded message in a page of identities."""
    rows = cast(
        list[tuple[int, int, str | None]],
        conn.execute(
            f"SELECT mf.dialog_id, mf.message_id, {FORWARD_SOURCE_NAME_SQL} FROM json_each(?) j "
            "JOIN message_forwards mf ON mf.dialog_id = json_extract(j.value, '$[0]') "
            "AND mf.message_id = json_extract(j.value, '$[1]')",
            (json.dumps(keys),),
        ).fetchall(),
    )
    return {(dialog_id, message_id): name for dialog_id, message_id, name in rows if name}


def fetch_reaction_counts_by_message(
    conn: sqlite3.Connection, keys: Sequence[tuple[int, int]]
) -> dict[tuple[int, int], list[tuple[str, int]]]:
    """Return persisted reaction counts for a page of message identities."""
    if not keys:
        return {}
    facts = _batch_message_facts(
        conn, json.dumps(list(set(keys))), "message_reactions", "emoji, count", "ORDER BY count DESC, emoji"
    )
    return {key: [(str(row[0]), int(cast(int | str, row[1]))) for row in rows] for key, rows in facts.items()}


def fetch_text_links(
    conn: sqlite3.Connection, dialog_id: int, message_ids: list[int]
) -> dict[int, list[tuple[int, int, str]]]:
    """Return persisted Telegram hidden links for one message page."""
    return {
        message_id: links
        for (_, message_id), links in fetch_text_links_by_message(
            conn, [(dialog_id, message_id) for message_id in message_ids]
        ).items()
    }


def fetch_reaction_counts(
    conn: sqlite3.Connection, dialog_id: int, message_ids: list[int]
) -> dict[int, list[tuple[str, int]]]:
    """Return persisted reaction counts for one message page."""
    return {
        message_id: counts
        for (_, message_id), counts in fetch_reaction_counts_by_message(
            conn, [(dialog_id, message_id) for message_id in message_ids]
        ).items()
    }


def project_cached_message_facts(
    conn: sqlite3.Connection,
    dialog_id: int,
    messages: Sequence[ReadMessage],
) -> list[ReadMessage]:
    """Attach cached reactions, reaction events, and read dates to messages."""
    if not messages:
        return list(messages)
    message_ids = [message.message_id for message in messages]
    reaction_map = fetch_reaction_counts(conn, dialog_id, message_ids)
    text_link_map = fetch_text_links(conn, dialog_id, message_ids)
    read_dates = read_at_map(conn, dialog_id, message_ids)
    with_reactions = [
        _project_cached_message(
            message,
            text_links=text_link_map.get(message.message_id, []),
            reactions_display=format_reaction_counts(reaction_map.get(message.message_id, [])),
        )
        for message in messages
    ]
    with_events = enrich_reaction_events(conn, dialog_id, with_reactions)
    return [dataclasses.replace(message, read_at=read_dates.get(message.message_id)) for message in with_events]


def _project_cached_message(
    message: ReadMessage,
    *,
    text_links: list[tuple[int, int, str]],
    reactions_display: str,
) -> ReadMessage:
    projected = project_read_message_content(message, text_links=text_links)
    return dataclasses.replace(projected, reactions_display=reactions_display)


def project_read_message_content(
    message: ReadMessage,
    *,
    text_links: Sequence[tuple[int, int, str]] = (),
) -> ReadMessage:
    """Project one read-model message through canonical content semantics."""
    rendered_text = project_message_text(message.text, tuple(text_links))
    if rendered_text is None and message.media_kind == "todo":
        rendered_text = todo_content(message.media_payload).text or None
    content_kind: ContentKind = (
        "message_text" if rendered_text is not None else ("media_description" if message.media_description else "none")
    )
    return dataclasses.replace(
        message,
        text=rendered_text,
        media_description=message.media_description,
        content_kind=content_kind,
        media_kind=message.media_kind,
    )


def project_cached_message_facts_by_dialog(
    conn: sqlite3.Connection,
    messages: Sequence[ReadMessage],
) -> list[ReadMessage]:
    """Attach cached facts to a cross-dialog message list while preserving order."""
    if not messages:
        return []
    message_keys = [(message.dialog_id, message.message_id) for message in messages]
    keys = json.dumps(list(set(message_keys)))
    reactions = fetch_reaction_counts_by_message(conn, message_keys)
    links = fetch_text_links_by_message(conn, message_keys)
    dates = _batch_message_facts(conn, keys, "message_read_facts", "read_at", "")
    events, statuses = reaction_event_projection_by_message(conn, keys)
    result = []
    for message in messages:
        key = (message.dialog_id, message.message_id)
        projected = _project_cached_message(
            message,
            text_links=links.get(key, []),
            reactions_display=format_reaction_counts(reactions.get(key, [])),
        )
        date_rows = dates.get(key, [])
        read_at = None if not date_rows or date_rows[0][0] is None else int(cast(int | str, date_rows[0][0]))
        result.append(
            dataclasses.replace(
                projected,
                reaction_events=events.get(key, ()),
                reaction_events_status=statuses.get(key, "unavailable"),
                read_at=read_at,
            )
        )
    return result


def _batch_message_facts(  # noqa: PLR0913 - query parts describe one bounded fact lookup
    conn: sqlite3.Connection, keys: str, table: str, fields: str, suffix: str, *, optional: bool = False
) -> dict[tuple[int, int], list[tuple[object, ...]]]:
    try:
        rows = cast(
            list[tuple[int, int, *tuple[object, ...]]],
            conn.execute(
                "WITH keys AS MATERIALIZED (SELECT json_extract(value,'$[0]') AS dialog_id, "
                "json_extract(value,'$[1]') AS message_id FROM json_each(?)) "
                f"SELECT t.dialog_id, t.message_id, {fields} FROM keys k CROSS JOIN {table} t "
                "WHERE t.dialog_id=k.dialog_id AND t.message_id=k.message_id "
                f"{suffix}",
                (keys,),
            ).fetchall(),
        )
    except sqlite3.OperationalError as exc:
        if not optional or "no such table" not in str(exc).lower():
            raise
        return {}
    result: dict[tuple[int, int], list[tuple[object, ...]]] = {}
    for dialog_id, message_id, *values in rows:
        result.setdefault((int(dialog_id), int(message_id)), []).append(tuple(values))
    return result
