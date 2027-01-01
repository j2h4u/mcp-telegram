"""Newest-first pages of the recorded findings of the mention search profiles."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import cast

from .daemon_message import project_cached_message_facts_by_dialog
from .dialog_identity import read_dialog_identities
from .dialog_selector import DialogSelector, optional_dialog_selector
from .mention_matcher import MentionKind, MentionProfile
from .message_protection import near_message_ids
from .models import DialogType, ReadMessage
from .pagination import MentionNavigationToken, decode_mention_navigation, encode_mention_navigation
from .reading.query_records import read_message_from_row
from .reading.sqlite_projection import LIST_MESSAGES_SELECT_SQL
from .temporal import read_time_bounds

DEFAULT_MENTION_LIMIT = 50
MAX_MENTION_LIMIT = 200
_DEFAULT_WINDOW_S = 7 * 24 * 60 * 60


_ALL_KINDS = "all"
_KIND_FILTERS = (*MentionKind, _ALL_KINDS)

_FINDINGS_SQL = (
    "SELECT t.dialog_id,t.message_id,m.sent_at,e.type,t.profile_id,t.kind,t.signal,t.term FROM message_mentions t "
    "CROSS JOIN messages m ON m.dialog_id=t.dialog_id AND m.message_id=t.message_id "
    "LEFT JOIN entities e ON e.id=m.sender_id "
    "WHERE t.profile_id IN (SELECT value FROM json_each(:profiles)) "
    "AND t.kind IN (SELECT value FROM json_each(:kinds)) AND (:signal IS NULL OR t.signal=:signal) "
    "AND m.sent_at>=:since "
    "AND (:until IS NULL OR m.sent_at<:until) AND (:dialog IS NULL OR t.dialog_id=:dialog) "
    "AND (:after_sent IS NULL OR (m.sent_at,t.dialog_id,t.message_id)<(:after_sent,:after_dialog,:after_message)) "
    "ORDER BY m.sent_at DESC,t.dialog_id DESC,t.message_id DESC,t.profile_id,t.signal"
)
_MESSAGE_SQL = LIST_MESSAGES_SELECT_SQL + "WHERE m.dialog_id=:dialog_id AND m.message_id=:message_id"


@dataclass(frozen=True, slots=True)
class MentionAccess:
    """What a page depends on besides its request."""

    profiles: tuple[MentionProfile, ...]
    context_messages: int
    self_id: int | None


@dataclass(frozen=True, slots=True)
class MentionsRequest:
    since_utc: int | None
    until_utc: int | None
    kind: str | None
    profile: str | None
    signal: str | None
    include_bots: bool | None
    without_me: bool | None
    selector: DialogSelector | None
    limit: int
    navigation: str | None


@dataclass(frozen=True, slots=True)
class _Scope:
    """The filters of one traversal and where its next page starts."""

    kind: str
    profile: str | None
    signal: str | None
    include_bots: bool
    without_me: bool
    since_utc: int
    until_utc: int | None
    dialog_id: int | None
    after: tuple[int, int, int] | None


@dataclass(frozen=True, slots=True)
class _Finding:
    profile_id: str
    kind: str
    signal: str
    term: str


@dataclass(frozen=True, slots=True)
class _Hit:
    """One message and the profiles that found it."""

    dialog_id: int
    message_id: int
    sent_at: int
    sender_is_bot: bool | None  # None: the sender's kind is unknown
    findings: tuple[_Finding, ...]


def _optional_text(req: dict[str, object], field: str) -> str | None:
    value = req.get(field)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string when present")
    return value


def _optional_flag(req: dict[str, object], field: str) -> bool | None:
    value = req.get(field)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean when present")
    return value


def parse_mentions_request(req: dict[str, object]) -> MentionsRequest:
    since_utc, until_utc = read_time_bounds(_optional_text(req, "since_utc"), _optional_text(req, "until_utc"))
    kind = _optional_text(req, "kind")
    limit = req.get("limit", DEFAULT_MENTION_LIMIT)
    if type(limit) is not int or not 1 <= limit <= MAX_MENTION_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_MENTION_LIMIT}")
    if kind is not None and kind not in _KIND_FILTERS:
        raise ValueError(f"kind must be one of: {', '.join(_KIND_FILTERS)}")
    return MentionsRequest(
        since_utc,
        until_utc,
        kind,
        _optional_text(req, "profile"),
        _optional_text(req, "signal"),
        _optional_flag(req, "include_bots"),
        _optional_flag(req, "without_me"),
        optional_dialog_selector(exact_id=req.get("dialog_id"), dialog=req.get("dialog")),
        limit,
        _optional_text(req, "navigation"),
    )


def _scope(request: MentionsRequest, dialog_id: int | None, now: int) -> _Scope:
    if request.navigation is None:
        since = request.since_utc
        if since is None:
            since = (now if request.until_utc is None else request.until_utc) - _DEFAULT_WINDOW_S
        return _Scope(
            request.kind or _ALL_KINDS,
            request.profile,
            request.signal,
            bool(request.include_bots),
            bool(request.without_me),
            since,
            request.until_utc,
            dialog_id,
            None,
        )
    token = decode_mention_navigation(request.navigation)
    kept = (
        token.mention_kind,
        token.profile,
        token.signal,
        token.include_bots,
        token.without_me,
        token.since_utc,
        token.until_utc,
        token.dialog_id,
    )
    supplied = (
        request.kind,
        request.profile,
        request.signal,
        request.include_bots,
        request.without_me,
        request.since_utc,
        request.until_utc,
        dialog_id,
    )
    if any(value is not None and value != previous for value, previous in zip(supplied, kept, strict=True)):
        raise ValueError("navigation belongs to other filters; omit them or repeat them unchanged")
    after = (token.after_sent_at, token.after_dialog_id, token.after_message_id)
    return _Scope(*kept, after=after)


def _findings(conn: sqlite3.Connection, scope: _Scope, profile_ids: Sequence[str]) -> sqlite3.Cursor:
    after = scope.after or (None, None, None)
    return conn.execute(
        _FINDINGS_SQL,
        {
            "profiles": json.dumps(profile_ids),
            "kinds": json.dumps(list(MentionKind) if scope.kind == _ALL_KINDS else [scope.kind]),
            "signal": scope.signal,
            "since": scope.since_utc,
            "until": scope.until_utc,
            "dialog": scope.dialog_id,
            "after_sent": after[0],
            "after_dialog": after[1],
            "after_message": after[2],
        },
    )


class _Proximity:
    """Whether a message lies near strong evidence of one profile (its exact findings, and for the
    account's profile the account's own conversation), or near the account's conversation alone."""

    def __init__(self, conn: sqlite3.Connection, access: MentionAccess) -> None:
        self._conn = conn
        self._context = access.context_messages
        self._own = {profile.id for profile in access.profiles if profile.account}
        self._near: dict[tuple[int, str | None], frozenset[int]] = {}

    def covers(self, dialog_id: int, message_id: int, profile_id: str) -> bool:
        key = (dialog_id, profile_id)
        if key not in self._near:
            rows = cast(
                list[tuple[int]],
                self._conn.execute(
                    "SELECT message_id FROM message_mentions WHERE dialog_id=? AND profile_id=? AND kind='exact'", key
                ).fetchall(),
            )
            evidence = [evidence_id for (evidence_id,) in rows]
            self._near[key] = near_message_ids(
                self._conn, dialog_id, evidence, own=profile_id in self._own, context=self._context
            )
        return message_id in self._near[key]

    def took_part(self, dialog_id: int, message_id: int) -> bool:
        key = (dialog_id, None)
        if key not in self._near:
            self._near[key] = near_message_ids(self._conn, dialog_id, (), own=True, context=self._context)
        return message_id in self._near[key]


def _is_bot(sender_type: str | None) -> bool | None:
    kind = DialogType.parse(sender_type)
    return kind is DialogType.BOT if kind in {DialogType.BOT, DialogType.USER} else None


def _found_messages(
    conn: sqlite3.Connection, scope: _Scope, profile_ids: Sequence[str], near: _Proximity
) -> Iterator[_Hit]:
    """Newest first. A possible finding counts only near evidence of its profile."""
    rows = cast("Iterable[tuple[int, int, int, str | None, str, str, str, str]]", _findings(conn, scope, profile_ids))
    for (dialog_id, message_id, sent_at, sender_type), group in groupby(rows, key=lambda row: row[:4]):
        findings = tuple(
            finding
            for finding in (_Finding(*row[4:]) for row in group)
            if finding.kind != MentionKind.POSSIBLE or near.covers(dialog_id, message_id, finding.profile_id)
        )
        if findings:
            yield _Hit(dialog_id, message_id, sent_at, _is_bot(sender_type), findings)


def _hits(
    conn: sqlite3.Connection, scope: _Scope, profile_ids: Sequence[str], limit: int, near: _Proximity
) -> tuple[list[_Hit], bool]:
    """Up to ``limit + 1`` messages, and whether a message of a bot was left out on the way."""
    hits: list[_Hit] = []
    bots_left_out = False
    for hit in _found_messages(conn, scope, profile_ids, near):
        if hit.sender_is_bot and not scope.include_bots:
            bots_left_out = True
        elif not (scope.without_me and near.took_part(hit.dialog_id, hit.message_id)):
            hits.append(hit)
            if len(hits) > limit:
                break
    return hits, bots_left_out


def _read_messages(conn: sqlite3.Connection, hits: Sequence[_Hit], self_id: int | None) -> list[ReadMessage]:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    messages = [
        read_message_from_row(
            cast(
                sqlite3.Row,
                cursor.execute(
                    _MESSAGE_SQL, {"dialog_id": hit.dialog_id, "message_id": hit.message_id, "self_id": self_id}
                ).fetchone(),
            )
        )
        for hit in hits
    ]
    return project_cached_message_facts_by_dialog(conn, messages)


def _profile_entries(findings: Sequence[_Finding]) -> list[dict[str, object]]:
    entries = []
    for profile_id, group in groupby(findings, key=lambda finding: finding.profile_id):
        found = list(group)
        # The findings of one profile in one message are all of one kind.
        signals = [{"name": finding.signal, "term": finding.term} for finding in found]
        entries.append({"id": profile_id, "kind": found[0].kind, "signals": signals})
    return entries


def _items(
    conn: sqlite3.Connection, hits: Sequence[_Hit], self_id: int | None, near: _Proximity
) -> list[dict[str, object]]:
    messages = _read_messages(conn, hits, self_id)
    identities = read_dialog_identities(conn, (hit.dialog_id for hit in hits))
    return [
        {
            "profiles": _profile_entries(hit.findings),
            "dialog_name": identities[hit.dialog_id].display_name,
            "dialog_type": identities[hit.dialog_id].dialog_type,
            "sender_is_bot": hit.sender_is_bot,
            "account_took_part_nearby": near.took_part(hit.dialog_id, hit.message_id),
            "message": dataclasses.asdict(message),
        }
        for hit, message in zip(hits, messages, strict=True)
    ]


def _signal_names(profile: MentionProfile) -> list[str]:
    return [signal.name for signal in profile.signals]


def _unknown_name(what: str, value: str | None, names: Collection[str]) -> dict[str, object] | None:
    if value is None or value in names:
        return None
    message = f"unknown {what}; available: {', '.join(names) or 'none'}"
    return {"ok": False, "error": f"unknown_{what}", "message": message}


def _unknown_filter(scope: _Scope, profiles: Sequence[MentionProfile]) -> dict[str, object] | None:
    names = dict.fromkeys(
        name for profile in profiles if scope.profile in {None, profile.id} for name in _signal_names(profile)
    )
    return _unknown_name("profile", scope.profile, [profile.id for profile in profiles]) or _unknown_name(
        "signal", scope.signal, names
    )


def _coverage(conn: sqlite3.Connection) -> dict[str, object]:
    unchecked = cast(tuple[int], conn.execute("SELECT COUNT(*) FROM mention_checks").fetchone())[0]
    queued_all = conn.execute("SELECT 1 FROM mention_state WHERE fill_dialog_id IS NULL").fetchone() is not None
    coverage: dict[str, object] = {"direct_chats_searched": False}
    if unchecked:
        coverage["unchecked_messages"] = unchecked
    if not queued_all:
        coverage["history_queueing_unfinished"] = True
    return coverage


def query_mentions(
    conn: sqlite3.Connection, request: MentionsRequest, dialog_id: int | None, access: MentionAccess
) -> dict[str, object]:
    try:
        scope = _scope(request, dialog_id, int(time.time()))
    except ValueError as exc:
        return {"ok": False, "error": "invalid_navigation", "message": str(exc)}
    if error := _unknown_filter(scope, access.profiles):
        return error
    ids = [profile.id for profile in access.profiles] if scope.profile is None else [scope.profile]
    near = _Proximity(conn, access)
    hits, bots_left_out = _hits(conn, scope, ids, request.limit, near)
    page = hits[: request.limit]
    navigation = None
    if len(hits) > len(page):
        last = page[-1]
        navigation = encode_mention_navigation(
            MentionNavigationToken(
                scope.kind,
                scope.profile,
                scope.signal,
                scope.include_bots,
                scope.without_me,
                scope.since_utc,
                scope.until_utc,
                scope.dialog_id,
                last.sent_at,
                last.dialog_id,
                last.message_id,
            )
        )
    data: dict[str, object] = {
        "mentions": _items(conn, page, access.self_id, near),
        "profiles": [{"id": p.id, "title": p.title, "signals": _signal_names(p)} for p in access.profiles],
        "next_navigation": navigation,
        "coverage": _coverage(conn),
    }
    if bots_left_out:
        data["bots_left_out"] = True
    return {"ok": True, "data": data}
