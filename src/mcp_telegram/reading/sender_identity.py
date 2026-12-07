"""Resolve a message author from the retained local identity directory."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ..local_entity_username import local_username_candidates
from ..resolver import Candidates, Resolved, latinize, resolve
from ..sync_db import open_sync_db_reader
from ..sync_transactions import read_snapshot


@dataclass(frozen=True, slots=True)
class SenderResolution:
    sender_id: int | None = None
    candidate_ids: tuple[int, ...] = ()


def resolve_sender_from_reader(path: Path, owner: int | None, selector: str) -> SenderResolution:
    conn = open_sync_db_reader(path)
    try:
        with read_snapshot(conn):
            return resolve_sender(conn, owner, selector)
    finally:
        conn.close()


def _choose(ids: set[int]) -> SenderResolution:
    if len(ids) == 1:
        return SenderResolution(sender_id=next(iter(ids)))
    return SenderResolution(candidate_ids=tuple(sorted(ids)[:10]))


def resolve_sender(conn: sqlite3.Connection, owner: int | None, selector: str) -> SenderResolution:
    query = selector.strip()
    ids = set(local_username_candidates(conn, query.removeprefix("@")))
    if ids:
        return _choose(ids)
    if query.startswith("@"):
        return SenderResolution()
    return _resolve_name(conn, owner, query)


def _resolve_name(conn: sqlite3.Connection, owner: int | None, query: str) -> SenderResolution:
    names, normalized, retained = _read_names(conn, owner)
    normalized_query = latinize(query)
    exact = {entity_id for entity_id, name in normalized.items() if name == normalized_query}
    exact.update(entity_id for entity_id, name in retained if latinize(name) == normalized_query)
    if exact:
        return _choose(exact)
    for entity_id, name in retained:
        names.setdefault(entity_id, name)
        normalized.setdefault(entity_id, latinize(name))
    result = resolve(query, names, normalized_name_map=normalized)
    if isinstance(result, Resolved):
        return SenderResolution(sender_id=result.entity_id)
    if isinstance(result, Candidates):
        return _choose({match["entity_id"] for match in result.matches})
    return SenderResolution()


def _read_names(
    conn: sqlite3.Connection, owner: int | None
) -> tuple[dict[int, str], dict[int, str], tuple[tuple[int, str], ...]]:
    rows = cast(
        list[tuple[int, str, str | None]],
        conn.execute("SELECT id, name, name_normalized FROM entities WHERE name IS NOT NULL").fetchall(),
    )
    names = {int(row[0]): str(row[1]) for row in rows}
    normalized = {int(row[0]): str(row[2]) if row[2] else latinize(str(row[1])) for row in rows}
    retained = cast(
        list[tuple[int, str]],
        conn.execute(
            "SELECT entity_id, value FROM retained_peer_identity WHERE owner_account_id = ? AND field = 'name'",
            (owner,),
        ).fetchall(),
    )
    return names, normalized, tuple(retained)
