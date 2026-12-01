"""Telethon adapter for forum and private-bot topic snapshots."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol, cast

from telethon.errors import RPCError  # type: ignore[import-untyped]
from telethon.tl.functions.messages import (  # type: ignore[import-untyped]
    GetForumTopicsRequest,
)
from telethon.tl.types import (  # type: ignore[import-untyped]
    Channel,
    ChannelForbidden,
    Chat,
    ChatForbidden,
    ForumTopic,
    ForumTopicDeleted,
    TypeInputPeer,
    User,
)

from ..flood import TelegramRpcThrottled
from ..models import FORUM_TOPICS_PAGE_SIZE
from .contracts import TopicCursor, TopicFact, TopicPage, TopicSourceUnavailableError


class TopicClient(Protocol):
    async def __call__(self, request: object) -> object: ...

    async def get_input_entity(self, entity: object) -> object: ...

    async def get_entity(self, entity: object) -> object: ...


class _TopicLike(Protocol):
    id: int
    title: str | None
    icon_emoji_id: int | None
    icon_color: int | None
    date: datetime | None


class _MessageLike(Protocol):
    id: int
    date: datetime | None


class _TopicsResultLike(Protocol):
    messages: list[_MessageLike]
    topics: tuple[_TopicLike, ...] | list[_TopicLike] | None


class TelethonTelegramTopicGateway:
    """Topic adapter that inherits the caller's reconciliation RPC scope."""

    def __init__(self, client: TopicClient) -> None:
        self._client = client
        self._emoji_alt_by_id: dict[int, str] = {}

    async def fetch_entity(self, dialog_id: int) -> object:
        try:
            entity = await self._client.get_entity(dialog_id)
        except TelegramRpcThrottled:
            raise
        except (RPCError, TypeError, ValueError) as exc:
            raise TopicSourceUnavailableError("source_unavailable") from exc
        if isinstance(entity, (ChannelForbidden, ChatForbidden)):
            raise TopicSourceUnavailableError("source_access_unavailable")
        if not isinstance(entity, (Channel, Chat, User)) or bool(getattr(entity, "min", False)):
            raise TopicSourceUnavailableError("capability_not_observed")
        return entity

    async def fetch_page(self, entity: object, cursor: TopicCursor) -> TopicPage:
        """Fetch one bounded page; optional icon hydration is never on this path."""
        try:
            peer = cast(TypeInputPeer, await self._client.get_input_entity(entity))
            result = cast(
                _TopicsResultLike,
                await self._client(
                    GetForumTopicsRequest(
                        peer=peer,
                        offset_date=datetime.fromtimestamp(cursor.offset_date, UTC)
                        if cursor.offset_date is not None
                        else None,
                        offset_id=cursor.offset_id,
                        offset_topic=cursor.offset_topic,
                        limit=FORUM_TOPICS_PAGE_SIZE,
                    )
                ),
            )
        except TelegramRpcThrottled:
            raise
        except (RPCError, TypeError, ValueError) as exc:
            raise TopicSourceUnavailableError("topic_source_unavailable") from exc
        return self._project_page(result, cursor)

    def _project_page(self, result: _TopicsResultLike, cursor: TopicCursor) -> TopicPage:
        count = _optional_int(getattr(result, "count", None))
        if count is None or count < 0 or result.topics is None:
            raise TopicSourceUnavailableError("topic_page_invalid")
        page = result.topics
        if any(not isinstance(topic, (ForumTopic, ForumTopicDeleted)) for topic in page):
            raise TopicSourceUnavailableError("topic_constructor_unknown")
        topics = tuple(_topic_fact(topic, self._emoji_alt_by_id) for topic in page if isinstance(topic, ForumTopic))
        deleted = tuple(int(topic.id) for topic in page if isinstance(topic, ForumTopicDeleted))
        return TopicPage(
            topics,
            count,
            bool(getattr(result, "order_by_create_date", False)),
            _page_cursor(result, cursor, count),
            deleted,
            tuple(result.messages),
        )


def _page_cursor(result: _TopicsResultLike, cursor: TopicCursor, count: int) -> TopicCursor | None:
    page = result.topics or []
    if not page or (cursor.offset_topic == 0 and len(page) == count):
        return None
    if not isinstance(page[-1], ForumTopic):
        return None
    try:
        date, offset_id, offset_topic = _topic_cursor(result, page[-1])
    except TopicSourceUnavailableError:
        return None  # The repository requires a cursor only for a nonterminal page.
    return TopicCursor(_timestamp(date), offset_id, offset_topic)


def _topic_fact(topic: _TopicLike, emoji_by_id: dict[int, str]) -> TopicFact:
    return TopicFact(
        topic_id=int(topic.id),
        title=topic.title or "",
        icon_emoji_id=topic.icon_emoji_id,
        icon_emoji=emoji_by_id.get(topic.icon_emoji_id) if topic.icon_emoji_id is not None else None,
        icon_color=_optional_int(getattr(topic, "icon_color", None)),
        date=_timestamp(topic.date),
        is_general=_is_general(topic),
        hidden=bool(getattr(topic, "hidden", False)),
        pinned=bool(getattr(topic, "pinned", False)),
    )


def _topic_cursor(result: _TopicsResultLike, last: _TopicLike) -> tuple[datetime | None, int, int]:
    offset_id = int(getattr(last, "top_message", 0))
    if getattr(result, "order_by_create_date", False):
        offset_date = last.date
    else:
        last_message = next((message for message in result.messages if message.id == offset_id), None)
        offset_date = last_message.date if last_message is not None else None
    if offset_date is None:
        raise TopicSourceUnavailableError("Telegram topic pagination is missing its date cursor")
    return offset_date, offset_id, int(last.id)


def _is_general(topic: _TopicLike) -> bool:
    return bool(getattr(topic, "is_general", False)) or int(topic.id) == 1


def _timestamp(value: object) -> int | None:
    return int(value.timestamp()) if isinstance(value, datetime) else None


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
