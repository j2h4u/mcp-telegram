"""Explicit, bounded acquisition of one dialog's history."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, cast

from .entity_profile.repository import bound_profile_account
from .history_receipts import HistoryReceipt, load_history_receipt, save_history_receipt
from .image_authorization import ScopeToken
from .message_contracts import ReceivedMessage
from .message_expiry import release_messages
from .message_history.contracts import MessageHistoryAccessLostError, MessageHistoryUnavailableError
from .message_history.telegram_adapter import (
    BoundedHistoryQuery,
    HistoryPeerUnknownError,
    count_message_bodies,
    fetch_bounded_history,
)
from .messages.sqlite_bundle import ReceivedMessageScopeChangedError, count_retained_messages, persist_received_messages
from .messages.telegram_adapter import extract_received_messages
from .observation_order import allocate_observation_order
from .reactions.contracts import ReactionAggregateSource, ReactionObservationBoundary
from .reactions.persistence import allocate_observation_boundary
from .sqlite_writer import SQLiteWriter
from .sync_transactions import write_transaction


@dataclass(frozen=True, slots=True)
class HistoryRequest:
    dialog_id: int
    latest_n: int | None
    since_utc: int | None
    until_utc: int | None
    anchor_message_id: int | None
    context_size: int
    before_message_id: int | None
    refresh: bool

    @property
    def key(self) -> str:
        return json.dumps(
            [
                self.latest_n,
                self.since_utc,
                self.until_utc,
                self.anchor_message_id,
                self.context_size,
                self.before_message_id,
            ],
            separators=(",", ":"),
        )


def decode_history_request(req: dict[str, object]) -> HistoryRequest:
    def integer(name: str, minimum: int, maximum: int, default: int | None = None) -> int | None:
        value = req.get(name, default)
        if value is not None and (type(value) is not int or not minimum <= value <= maximum):
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
        return cast(int | None, value)

    dialog = integer("dialog_id", -(2**63), 2**63 - 1)
    latest = integer("latest_n", 1, 100)
    since = integer("since_utc", 0, 253402300799)
    until = integer("until_utc", 1, 253402300799)
    anchor = integer("anchor_message_id", 1, 2**31 - 2)
    context = integer("context_size", 0, 40, 4)
    before = integer("before_message_id", 1, 2**31 - 1)
    refresh = req.get("refresh", False)
    if dialog is None or dialog == 0 or type(refresh) is not bool:
        raise ValueError("dialog_id and boolean refresh are required")
    result = HistoryRequest(dialog, latest, since, until, anchor, cast(int, context), before, refresh)
    _validate_selection(result, "context_size" in req)
    return result


def _validate_selection(request: HistoryRequest, has_context: bool) -> None:
    selections = (
        request.latest_n is not None,
        request.since_utc is not None or request.until_utc is not None,
        request.anchor_message_id is not None,
    )
    if sum(selections) != 1:
        raise ValueError("Select exactly one history shape")
    _validate_bounds(request, has_context)


def _validate_bounds(request: HistoryRequest, has_context: bool) -> None:
    since, until, anchor = request.since_utc, request.until_utc, request.anchor_message_id
    if (since is None) != (until is None) or (since is not None and until is not None and since >= until):
        raise ValueError("since_utc and until_utc must form a nonempty interval")
    if anchor is not None and request.before_message_id is not None:
        raise ValueError("before_message_id cannot be used with anchor_message_id")
    if anchor is None and has_context:
        raise ValueError("context_size requires anchor_message_id")


class HistoryClient(Protocol):
    def capture_image_scope(self) -> ScopeToken | None: ...
    def claim_image_scope(self, token: ScopeToken) -> bool: ...
    async def get_input_entity(self, peer: object) -> object: ...
    async def __call__(self, request: object) -> object: ...


class AnchorUnavailableError(ValueError):
    """The requested anchor was not returned by Telegram."""


def _result(request: HistoryRequest, receipt: HistoryReceipt, status: str) -> dict[str, object]:
    result: dict[str, object] = {"ok": True, "dialog_id": request.dialog_id, "status": status, "count": receipt.count}
    if receipt.next_before_message_id is not None:
        result["next_before_message_id"] = receipt.next_before_message_id
    return result


# First match wins: subclasses of ValueError precede it.
_FAILURES: tuple[tuple[type[Exception], str, str], ...] = (
    (AnchorUnavailableError, "anchor_unavailable", "Anchor is unavailable; choose another message."),
    (ReceivedMessageScopeChangedError, "account_unverified", "Account changed; retry after reconnecting."),
    (
        HistoryPeerUnknownError,
        "dialog_unknown",
        "This dialog is not known to the connected account yet; take dialog_id from list_dialogs.",
    ),
    (
        ValueError,
        "history_unavailable",
        "Telegram returned history that does not match this dialog; nothing was saved.",
    ),
    (MessageHistoryAccessLostError, "access_lost", "Telegram denied access; check dialog access in Telegram."),
    (Exception, "temporarily_unavailable", "Telegram history is temporarily unavailable; retry later."),
)


async def request_history(client: HistoryClient, writer: SQLiteWriter, req: dict[str, object]) -> dict[str, object]:
    try:
        return await _request_history(client, writer, req)
    except (
        ReceivedMessageScopeChangedError,
        ValueError,
        MessageHistoryAccessLostError,
        MessageHistoryUnavailableError,
        TimeoutError,
        OSError,
    ) as exc:
        error, message = next((code, text) for kind, code, text in _FAILURES if isinstance(exc, kind))
        return {"ok": False, "error": error, "message": message}


async def _request_history(client: HistoryClient, writer: SQLiteWriter, req: dict[str, object]) -> dict[str, object]:
    try:
        request = decode_history_request(req)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_input", "message": str(exc)}
    scope = client.capture_image_scope()
    if scope is None:
        return {"ok": False, "error": "account_unverified", "message": "Verified account unavailable"}

    def check(conn: sqlite3.Connection) -> tuple[bool, HistoryReceipt | None]:
        status = cast(
            tuple[str] | None,
            conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (request.dialog_id,)).fetchone(),
        )
        if not client.claim_image_scope(scope) or bound_profile_account(conn) != scope.scope.account_id:
            raise ReceivedMessageScopeChangedError
        valid = status is None or status[0] != "access_lost"
        receipt = (
            load_history_receipt(conn, dialog_id=request.dialog_id, request_key=request.key)
            if valid and not request.refresh
            else None
        )
        return valid, receipt

    valid, cached = await writer.run(check)
    if not valid:
        return {
            "ok": False,
            "error": "access_lost",
            "message": "Dialog access is unavailable; check access in Telegram.",
        }
    if cached is not None:
        return _result(request, cached, "available")

    def prepare(conn: sqlite3.Connection) -> tuple[int, ReactionObservationBoundary, object]:
        with write_transaction(conn):
            row = cast(
                tuple[int | None] | None,
                conn.execute("SELECT last_message_at FROM dialogs WHERE dialog_id=?", (request.dialog_id,)).fetchone(),
            )
            return (
                allocate_observation_order(conn),
                allocate_observation_boundary(conn, ReactionAggregateSource.HISTORY),
                row[0] if row is not None else None,
            )

    order, reactions, last_message_at = await writer.run(prepare)
    received, receipt = await _fetch_history(client, request)
    cursor, depends = receipt.next_before_message_id, receipt.depends_on_last_message

    def publish(conn: sqlite3.Connection) -> HistoryReceipt:
        with write_transaction(conn):
            current = cast(
                tuple[str] | None,
                conn.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (request.dialog_id,)).fetchone(),
            )
            if current is not None and current[0] == "access_lost":
                raise MessageHistoryAccessLostError("Dialog access is unavailable", reason_code="access_lost")
            if received:
                conn.execute(
                    "INSERT OR IGNORE INTO synced_dialogs(dialog_id,status) VALUES (?, 'fragment')",
                    (request.dialog_id,),
                )
                conn.execute(
                    "UPDATE synced_dialogs SET status='fragment' WHERE dialog_id=? AND status='not_synced'",
                    (request.dialog_id,),
                )
            persist_received_messages(
                conn,
                received,
                scope=scope,
                claim_scope=client.claim_image_scope,
                observation_order=order,
                expected_dialog_id=request.dialog_id,
                reaction_boundary=reactions,
                requested_history=True,
            )
            ids = tuple(item.bundle.message.message_id for item in received)
            release_messages(conn, request.dialog_id, ids)
            retained = count_retained_messages(conn, request.dialog_id, ids)
            result = HistoryReceipt(count=retained, next_before_message_id=cursor, depends_on_last_message=depends)
            row = cast(
                tuple[int | None] | None,
                conn.execute("SELECT last_message_at FROM dialogs WHERE dialog_id=?", (request.dialog_id,)).fetchone(),
            )
            if row is not None and retained == len(received) and (not depends or row[0] == last_message_at):
                save_history_receipt(conn, dialog_id=request.dialog_id, request_key=request.key, receipt=receipt)
            return result

    result = await writer.run(publish)
    return _result(
        request, result, "partial" if cursor or result.count < len(received) else ("fetched" if received else "empty")
    )


def _sent_at(item: object) -> int | None:
    date = cast(datetime | None, getattr(item, "date", None))
    return int(date.timestamp()) if date is not None else None


def _select_range(request: HistoryRequest, messages: Sequence[object]) -> list[object]:
    raw = list(messages)

    if request.since_utc is not None:
        raw = [
            item
            for item in raw
            if (timestamp := _sent_at(item)) is not None
            and request.since_utc <= timestamp < cast(int, request.until_utc)
        ]
    return raw


async def _fetch_history(
    client: HistoryClient, request: HistoryRequest
) -> tuple[tuple[ReceivedMessage, ...], HistoryReceipt]:
    limit = request.latest_n or (2 * request.context_size + 1 if request.anchor_message_id else 100)
    until = request.until_utc
    offset_date = (
        datetime.fromtimestamp(until, UTC)
        if until and until <= 2**31 - 1 and request.before_message_id is None
        else None
    )
    query = BoundedHistoryQuery(
        request.dialog_id,
        request.anchor_message_id or request.before_message_id or 0,
        offset_date,
        -(request.context_size + 1) if request.anchor_message_id else 0,
        limit,
    )
    messages = await fetch_bounded_history(client, query)
    return _select_response(request, messages, limit)


def _select_response(
    request: HistoryRequest, messages: tuple[object, ...], limit: int
) -> tuple[tuple[ReceivedMessage, ...], HistoryReceipt]:
    raw = _select_range(request, messages)
    received = extract_received_messages(raw)
    _validate_received(request, raw, received)
    cursor = _next_cursor(request, messages, limit)
    depends = request.before_message_id is None and (
        request.latest_n is not None or (request.until_utc is not None and request.until_utc > time.time())
    )
    receipt = HistoryReceipt(count=len(received), next_before_message_id=cursor, depends_on_last_message=depends)

    return received, receipt


def _validate_received(request: HistoryRequest, raw: list[object], received: tuple[ReceivedMessage, ...]) -> None:
    if len(received) != count_message_bodies(raw) or any(
        item.bundle.message.dialog_id != request.dialog_id for item in received
    ):
        raise ValueError("Telegram returned history for an unexpected dialog")
    if request.anchor_message_id is not None and not any(
        item.bundle.message.message_id == request.anchor_message_id for item in received
    ):
        raise AnchorUnavailableError("Anchor message was not returned by Telegram")


def _next_cursor(request: HistoryRequest, messages: Sequence[object], limit: int) -> int | None:
    if request.anchor_message_id is not None or len(messages) != limit:
        return None
    if request.since_utc is not None and any(
        (timestamp := _sent_at(item)) is not None and timestamp < request.since_utc for item in messages
    ):
        return None
    return min(
        (value for item in messages if isinstance(value := getattr(item, "id", None), int) and value > 0), default=None
    )
