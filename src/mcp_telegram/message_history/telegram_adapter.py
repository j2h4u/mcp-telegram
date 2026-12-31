"""Telethon adapters for persistent backward and bounded forward history."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, cast

from telethon.errors import MsgIdInvalidError, RPCError, TopicDeletedError  # type: ignore[import-untyped]
from telethon.tl import types  # type: ignore[import-untyped]
from telethon.tl.functions.messages import GetHistoryRequest, GetRepliesRequest  # type: ignore[import-untyped]
from telethon.tl.types import TypeInputPeer  # type: ignore[import-untyped]
from telethon.utils import get_peer_id  # type: ignore[import-untyped]

from ..dialog_identity_contracts import DialogIdentityObservation
from ..image_authorization import ScopeToken
from ..messages.telegram_adapter import (
    PeerNameClient,
    extract_message_row,
    extract_received_messages,
    resolve_forward_entity_name_map,
    resolved_peer_name,
)
from ..telegram_access import ACCESS_LOST_ERRORS
from ..telegram_demand import AcquisitionKind, acquisition_context
from ..telethon_dialog import observe_referenced_dialog_identities, observe_response_dialog_identity
from .contracts import (
    MESSAGE_HISTORY_PAGE_SIZE,
    ExtractedMessage,
    ForwardGapPage,
    FullHistoryPage,
    HistoryAccessProbeResult,
    MessageHistoryAccessLostError,
    MessageHistoryUnavailableError,
)
from .ports import ForwardGapPagePort, FullHistoryPagePort

type _ForwardMessagesResponse = types.messages.Messages | types.messages.MessagesSlice | types.messages.ChannelMessages


class HistoryPeerUnknownError(ValueError):
    """Telethon has not yet cached an address for the dialog."""


@dataclass(frozen=True, slots=True)
class BoundedHistoryQuery:
    dialog_id: int
    offset_id: int
    offset_date: datetime | None
    add_offset: int
    limit: int
    topic_id: int | None = None  # read one forum topic instead of the whole dialog


async def fetch_bounded_history(client: object, query: BoundedHistoryQuery) -> tuple[object, ...]:
    """Fetch one bounded page through the caller's classified gateway scope."""
    transport = cast(_TelegramHistoryClient, client)
    with _translate_history_errors(query.dialog_id):
        with acquisition_context(AcquisitionKind.ENTITY_LOOKUP):
            try:
                peer = cast(TypeInputPeer, await transport.get_input_entity(query.dialog_id))
            except ValueError as exc:
                raise HistoryPeerUnknownError(f"no Telegram address for dialog {query.dialog_id}") from exc
        with acquisition_context(AcquisitionKind.MESSAGE_HISTORY_PAGE):
            try:
                response = await transport(_bounded_request(peer, query))
            except MsgIdInvalidError, TopicDeletedError:
                if query.topic_id is None:
                    raise
                return ()  # a deleted topic holds no messages
        page, _, _ = _forward_raw_messages(transport, peer, response)
        return tuple(page.messages)


def _bounded_request(peer: TypeInputPeer, query: BoundedHistoryQuery) -> GetHistoryRequest | GetRepliesRequest:
    if query.topic_id is None:
        return GetHistoryRequest(
            peer=peer,
            offset_id=query.offset_id,
            offset_date=query.offset_date,
            add_offset=query.add_offset,
            limit=query.limit,
            max_id=0,
            min_id=0,
            hash=0,
        )
    return GetRepliesRequest(
        peer=peer,
        msg_id=query.topic_id,
        offset_id=query.offset_id,
        offset_date=query.offset_date,
        add_offset=query.add_offset,
        limit=query.limit,
        max_id=0,
        min_id=0,
        hash=0,
    )


def count_message_bodies(messages: Sequence[object]) -> int:
    return sum(isinstance(item, (types.Message, types.MessageService)) for item in messages)


class _TelegramHistoryClient(Protocol):
    def capture_image_scope(self) -> ScopeToken | None: ...

    def claim_image_scope(self, token: ScopeToken) -> bool: ...
    async def get_messages(self, **kwargs: object) -> object: ...

    async def get_input_entity(self, peer: object) -> object: ...

    async def __call__(self, request: object, **kwargs: object) -> object: ...

    def iter_messages(self, **kwargs: object) -> AsyncIterator[object]: ...

    async def get_entity(self, peer: object) -> object: ...


async def _resolve_history_input(client: _TelegramHistoryClient, dialog_id: int) -> object:
    try:
        return await client.get_input_entity(dialog_id)
    # Telethon raises ValueError until an update or directory page caches the peer.
    except (RPCError, TimeoutError, OSError, ValueError) as exc:
        raise MessageHistoryUnavailableError(f"message history peer unavailable for dialog {dialog_id}") from exc


@contextmanager
def _translate_history_errors(dialog_id: int) -> Iterator[None]:
    try:
        yield
    except ACCESS_LOST_ERRORS as exc:
        raise MessageHistoryAccessLostError(
            f"message history access lost for dialog {dialog_id}", reason_code=type(exc).__name__
        ) from exc
    except (RPCError, TimeoutError, OSError) as exc:
        raise MessageHistoryUnavailableError(f"message history unavailable for dialog {dialog_id}") from exc


class TelethonFullHistoryPageAdapter(FullHistoryPagePort):
    """Translate one exact Telegram backward page into canonical message rows."""

    def __init__(
        self,
        client: object,
        *,
        entity_lookup_context: Callable[[], AbstractContextManager[object]] | None = None,
        resolve_forward_names: bool = True,
    ) -> None:
        self._client = cast(_TelegramHistoryClient, client)
        self._entity_lookup_context = entity_lookup_context or _empty_context
        self._resolve_forward_names = resolve_forward_names

    def capture_scope(self) -> ScopeToken | None:
        return self._client.capture_image_scope()

    def claim_scope(self, token: ScopeToken) -> bool:
        return self._client.claim_image_scope(token)

    async def fetch_page(self, dialog_id: int, *, before_message_id: int) -> FullHistoryPage:
        observed_at = int(time.time())
        input_entity = await _resolve_history_input(self._client, dialog_id)
        with _translate_history_errors(dialog_id):
            response = await _fetch_raw_history_page(self._client, input_entity, before_message_id)
        if isinstance(response, types.messages.MessagesNotModified):
            raise MessageHistoryUnavailableError("Telegram history page was not modified")
        response = _history_response(response)
        raw_messages = tuple(response.messages)
        raw_count = len(raw_messages)
        next_cursor = _history_cursor(raw_messages)
        if self._resolve_forward_names:
            messages = await _normalize_full_history_messages(
                dialog_id, response, self._client, input_entity, self._entity_lookup_context
            )
        else:
            _, raw, entities = _forward_raw_messages(self._client, input_entity, response)
            names = {peer_id: name for peer_id, entity in entities.items() if (name := resolved_peer_name(entity))}
            messages = tuple(extract_message_row(dialog_id, message, entity_name_map=names) for message in raw)
        raw_total = cast(object, getattr(response, "count", getattr(response, "total", None)))
        total_messages = raw_count if raw_total is None else _optional_nonnegative_int(raw_total)
        return FullHistoryPage(
            messages=messages,
            total_messages=total_messages,
            next_before_message_id=next_cursor,
            identity=observe_response_dialog_identity(response, dialog_id, source="profile", observed_at=observed_at),
            referenced_identities=_referenced_senders(response, dialog_id, observed_at),
        )


async def _fetch_raw_history_page(
    client: _TelegramHistoryClient,
    input_entity: object,
    before_message_id: int,
) -> object:
    return await client(
        GetHistoryRequest(
            peer=cast(TypeInputPeer, input_entity),
            offset_id=before_message_id,
            offset_date=None,
            add_offset=0,
            limit=MESSAGE_HISTORY_PAGE_SIZE,
            max_id=0,
            min_id=0,
            hash=0,
        )
    )


def _history_cursor(raw_messages: Sequence[object]) -> int | None:
    raw_ids = [message_id for item in raw_messages if (message_id := _positive_id(item)) is not None]
    cursor = min(raw_ids) if raw_ids else None
    if raw_messages and cursor is None:
        raise MessageHistoryUnavailableError("Telegram history page has no usable message IDs")
    return cursor


async def _normalize_full_history_messages(
    dialog_id: int,
    response: object,
    client: _TelegramHistoryClient,
    input_entity: object,
    entity_lookup_context: Callable[[], AbstractContextManager[object]],
) -> tuple[ExtractedMessage, ...]:
    raw_messages = tuple(cast(Sequence[object], getattr(response, "messages", ()) or ()))
    entities = {
        cast(int, get_peer_id(entity)): entity
        for entity in (
            *cast(Sequence[object], getattr(response, "users", ()) or ()),
            *cast(Sequence[object], getattr(response, "chats", ()) or ()),
        )
    }
    messages = tuple(item for item in raw_messages if not isinstance(item, types.MessageEmpty))
    for message in messages:
        finish_init = getattr(message, "_finish_init", None)
        if callable(finish_init):
            finish_init(client, entities, input_entity)
    with entity_lookup_context():
        entity_name_map = await resolve_forward_entity_name_map(messages, cast(PeerNameClient, client))
    return tuple(extract_message_row(dialog_id, message, entity_name_map=entity_name_map) for message in messages)


def _positive_id(message: object) -> int | None:
    value = getattr(message, "id", None)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _empty_context() -> AbstractContextManager[object]:
    return nullcontext()


class TelethonForwardGapPageAdapter(ForwardGapPagePort):
    """Translate one bounded Telegram forward page into canonical message rows."""

    def __init__(self, client: object) -> None:
        self._client = cast(_TelegramHistoryClient, client)

    def capture_scope(self) -> ScopeToken | None:
        return self._client.capture_image_scope()

    def claim_scope(self, token: ScopeToken) -> bool:
        return self._client.claim_image_scope(token)

    async def fetch_page(
        self,
        dialog_id: int,
        *,
        after_message_id: int,
        should_stop: Callable[[], bool],
    ) -> ForwardGapPage:
        observed_at = int(time.time())
        input_entity = await _resolve_history_input(self._client, dialog_id)
        with _translate_history_errors(dialog_id):
            response = await _fetch_forward_history_response(self._client, input_entity, after_message_id)
        return _build_forward_gap_page(
            self._client, dialog_id, after_message_id, should_stop, (input_entity, response), observed_at
        )


async def _fetch_forward_history_response(
    client: _TelegramHistoryClient, input_entity: object, after_message_id: int
) -> object:
    return await client(
        GetHistoryRequest(
            peer=cast(TypeInputPeer, input_entity),
            offset_id=after_message_id + 1,
            offset_date=None,
            add_offset=-MESSAGE_HISTORY_PAGE_SIZE,
            limit=MESSAGE_HISTORY_PAGE_SIZE,
            max_id=0,
            min_id=0,
            hash=0,
        )
    )


def _build_forward_gap_page(  # noqa: PLR0913, PLR0917 - response and request context
    client: _TelegramHistoryClient,
    dialog_id: int,
    after_message_id: int,
    should_stop: Callable[[], bool],
    fetched: tuple[object, object],
    observed_at: int,
) -> ForwardGapPage:
    input_entity, response = fetched
    response, raw_messages, entities = _forward_raw_messages(client, input_entity, response)
    if response.messages and not raw_messages:
        raise MessageHistoryUnavailableError("Telegram forward history page contains only empty messages")
    messages, stopped = _select_forward_messages(raw_messages, after_message_id, should_stop)
    complete = not stopped and (len(response.messages) < MESSAGE_HISTORY_PAGE_SIZE or not raw_messages)
    if raw_messages and isinstance(response, (types.messages.MessagesSlice, types.messages.ChannelMessages)):
        complete = False
    names = {peer_id: name for peer_id, entity in entities.items() if (name := resolved_peer_name(entity)) is not None}
    normalized = tuple(extract_message_row(dialog_id, message, entity_name_map=names) for message in messages)
    return ForwardGapPage(
        messages=normalized,
        complete=complete,
        identity=observe_response_dialog_identity(response, dialog_id, source="profile", observed_at=observed_at),
        referenced_identities=_referenced_senders(response, dialog_id, observed_at),
    )


def _referenced_senders(response: object, dialog_id: int, observed_at: int) -> tuple[DialogIdentityObservation, ...]:
    messages = cast(Sequence[object], getattr(response, "messages", ()) or ())
    peers = (getattr(message, "from_id", None) for message in messages)
    ids = {
        int(cast(int, get_peer_id(peer)))
        for peer in peers
        if isinstance(peer, (types.PeerUser, types.PeerChat, types.PeerChannel))
    }
    ids.discard(dialog_id)
    entities = (
        *cast(Sequence[object], getattr(response, "users", ()) or ()),
        *cast(Sequence[object], getattr(response, "chats", ()) or ()),
    )
    return observe_referenced_dialog_identities(entities, ids, source="profile", observed_at=observed_at)


def _history_response(response: object) -> _ForwardMessagesResponse:
    if not isinstance(
        response, (types.messages.Messages, types.messages.MessagesSlice, types.messages.ChannelMessages)
    ):
        raise MessageHistoryUnavailableError("Telegram history page has an invalid response")
    return cast(_ForwardMessagesResponse, response)


def _forward_raw_messages(
    client: _TelegramHistoryClient,
    input_entity: object,
    response: object,
) -> tuple[_ForwardMessagesResponse, Sequence[object], dict[int, object]]:
    page = _history_response(response)
    entities: dict[int, object] = {int(cast(int, get_peer_id(entity))): entity for entity in (*page.users, *page.chats)}
    messages = [message for message in page.messages if not isinstance(message, types.MessageEmpty)]
    for message in messages:
        finish_init = getattr(message, "_finish_init", None)
        if callable(finish_init):
            finish_init(client, entities, input_entity)
    return page, messages, entities


def _select_forward_messages(
    raw_messages: Sequence[object], after_message_id: int, should_stop: Callable[[], bool]
) -> tuple[list[object], bool]:
    messages: list[object] = []
    stopped = False
    for message in sorted(raw_messages, key=lambda item: _positive_id(item) or 0):
        if should_stop():
            stopped = True
            break
        if (_positive_id(message) or 0) > after_message_id:
            messages.append(message)
    return messages, stopped


class TelethonHistoryAccessProbe:
    """Keep the single-message access/total probe outside history page ports."""

    def __init__(self, client: object) -> None:
        self._client = cast(_TelegramHistoryClient, client)

    def capture_scope(self) -> ScopeToken | None:
        return self._client.capture_image_scope()

    def claim_scope(self, token: ScopeToken) -> bool:
        return self._client.claim_image_scope(token)

    async def probe_total_messages(self, dialog_id: int) -> HistoryAccessProbeResult:
        input_entity = await _resolve_history_input(self._client, dialog_id)
        with _translate_history_errors(dialog_id):
            response = await self._client.get_messages(entity=input_entity, limit=1)
        if not isinstance(response, Sequence):
            raise MessageHistoryUnavailableError("Telegram history probe response is not a sequence")
        response = cast(Sequence[object], response)
        return HistoryAccessProbeResult(
            _optional_nonnegative_int(getattr(response, "total", None)), extract_received_messages(response)
        )


def _optional_nonnegative_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


__all__ = [
    "TelethonForwardGapPageAdapter",
    "TelethonFullHistoryPageAdapter",
    "TelethonHistoryAccessProbe",
]
