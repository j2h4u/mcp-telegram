"""Boundary tests for the Telegram message-history adapters."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import cast

import pytest
from telethon.errors import ChannelPrivateError, RPCError  # type: ignore[import-untyped]
from telethon.tl import types  # type: ignore[import-untyped]
from telethon.tl.functions.messages import GetHistoryRequest  # type: ignore[import-untyped]

from helpers import MockTotalList, build_mock_message
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.message_contracts import ExtractedMessage, StoredMessage
from mcp_telegram.message_history.contracts import (
    FullHistoryPage,
    MessageHistoryAccessLostError,
    MessageHistoryUnavailableError,
)
from mcp_telegram.message_history.telegram_adapter import (
    TelethonForwardGapPageAdapter,
    TelethonFullHistoryPageAdapter,
    TelethonHistoryAccessProbe,
)
from mcp_telegram.telegram_demand import (
    RpcAttemptBudget,
    RpcAttemptBudgetExhaustedError,
    demand_context,
)
from mcp_telegram.telegram_rpc_consumers import DemandKind
from mcp_telegram.telegram_rpc_scheduler import TelegramRpcAdmissionDeferred


class _Client:
    def __init__(self) -> None:
        self.get_messages_calls: list[dict[str, object]] = []
        self.iter_messages_calls: list[dict[str, object]] = []
        self.messages: list[object] = [build_mock_message(id=2), build_mock_message(id=1)]
        self.total = 42
        self.error: BaseException | None = None
        self.requests: list[object] = []

    async def get_input_entity(self, peer: object) -> object:
        return peer

    async def __call__(self, request: object) -> object:
        self.requests.append(request)
        raw_request = cast(GetHistoryRequest, request)
        response = await self.get_messages(entity=7, limit=100, offset_id=raw_request.offset_id)
        return types.messages.MessagesSlice(
            count=response.total, messages=list(response), topics=[], users=[], chats=[]
        )

    async def get_messages(self, **kwargs: object) -> MockTotalList:
        self.get_messages_calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return MockTotalList(self.messages, total=self.total)

    def iter_messages(self, **kwargs: object) -> AsyncIterator[object]:
        self.iter_messages_calls.append(kwargs)

        async def _iterate() -> AsyncIterator[object]:
            if self.error is not None:
                raise self.error
            for message in self.messages:
                yield message

        return _iterate()


class _ForwardClient(_Client):
    def __init__(self) -> None:
        super().__init__()
        self._self_id = 999
        self._mb_entity_cache: dict[int, object] = {}
        self.forward_response: object | None = None
        self.remote_peer_lookups = 0

    async def get_input_entity(self, peer: object) -> object:
        self.remote_peer_lookups += 1
        return await super().get_input_entity(peer)

    async def __call__(self, request: object) -> object:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.forward_response is not None:
            return self.forward_response
        return types.messages.Messages(
            messages=cast(list[types.TypeMessage], self.messages), topics=[], chats=[], users=[]
        )


class _ColdCacheForwardClient(_ForwardClient):
    def __init__(self) -> None:
        super().__init__()
        self.cached = False
        self.budget = RpcAttemptBudget(limit=1)

    async def get_input_entity(self, peer: object) -> object:
        if not self.cached:
            self.remote_peer_lookups += 1
            self.budget.debit()
            self.cached = True
        return await super(_ForwardClient, self).get_input_entity(peer)

    async def __call__(self, request: object) -> object:
        self.budget.debit()
        return await super().__call__(request)


@pytest.mark.asyncio
async def test_full_history_maps_one_backward_page_and_reads_total() -> None:
    client = _Client()
    with demand_context(DemandKind.FULL_SYNC_PAGE):
        page = await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=13)

    assert len(client.requests) == 1
    request = cast(GetHistoryRequest, client.requests[0])
    assert request.limit == 100
    assert request.offset_id == 13
    assert [row.message.message_id for row in page.messages] == [2, 1]
    assert page.total_messages == 42
    assert page.next_before_message_id == 1


@pytest.mark.asyncio
async def test_full_history_cursor_includes_message_empty_and_filters_it_from_rows() -> None:
    client = _Client()
    client.messages = [
        build_mock_message(id=900),
        types.MessageEmpty(id=800, peer_id=types.PeerUser(user_id=7)),
        build_mock_message(id=700),
    ]

    page = await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)

    assert [row.message.message_id for row in page.messages] == [900, 700]
    assert page.next_before_message_id == 700


@pytest.mark.asyncio
async def test_all_message_empty_page_advances_cursor_without_rows() -> None:
    client = _Client()
    client.messages = [types.MessageEmpty(id=800, peer_id=types.PeerUser(user_id=7))]

    page = await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=900)

    assert page.messages == ()
    assert page.next_before_message_id == 800


@pytest.mark.asyncio
async def test_nonempty_raw_page_without_positive_ids_is_unavailable() -> None:
    client = _Client()
    client.messages = [object()]

    with pytest.raises(MessageHistoryUnavailableError, match="no usable message IDs"):
        await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)


@pytest.mark.asyncio
async def test_forward_gap_maps_one_bounded_exclusive_page() -> None:
    client = _ForwardClient()
    client.messages = [build_mock_message(id=15), build_mock_message(id=14)]
    page = await TelethonForwardGapPageAdapter(client).fetch_page(
        7,
        after_message_id=13,
        should_stop=lambda: False,
    )

    request = cast(GetHistoryRequest, client.requests[0])
    assert (request.offset_id, request.add_offset, request.limit) == (14, -100, 100)
    assert [row.message.message_id for row in page.messages] == [14, 15]
    assert page.complete is True


@pytest.mark.asyncio
async def test_forward_gap_empty_page_is_complete() -> None:
    client = _ForwardClient()
    client.messages = []

    page = await TelethonForwardGapPageAdapter(client).fetch_page(
        7,
        after_message_id=13,
        should_stop=lambda: False,
    )

    assert page.messages == ()
    assert page.complete is True


@pytest.mark.asyncio
async def test_forward_gap_cold_peer_warms_cache_then_defers_until_next_slice() -> None:
    client = _ColdCacheForwardClient()
    client.messages = [build_mock_message(id=15), build_mock_message(id=14)]
    adapter = TelethonForwardGapPageAdapter(client)

    with pytest.raises(RpcAttemptBudgetExhaustedError):
        await adapter.fetch_page(7, after_message_id=13, should_stop=lambda: False)
    assert client.cached is True
    assert client.remote_peer_lookups == 1
    assert client.requests == []

    client.budget = RpcAttemptBudget(limit=1)
    page = await adapter.fetch_page(7, after_message_id=13, should_stop=lambda: False)

    assert [row.message.message_id for row in page.messages] == [14, 15]
    assert client.remote_peer_lookups == 1
    assert len(client.requests) == 1
    assert client.budget.attempts == 1


@pytest.mark.asyncio
async def test_forward_gap_full_message_empty_page_is_inconclusive() -> None:
    client = _ForwardClient()
    client.messages = [
        types.MessageEmpty(id=message_id, peer_id=types.PeerUser(user_id=7)) for message_id in range(1, 101)
    ]

    with pytest.raises(MessageHistoryUnavailableError, match="only empty messages"):
        await TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=0, should_stop=lambda: False)


@pytest.mark.asyncio
async def test_full_history_not_modified_is_inconclusive() -> None:
    client = _ForwardClient()
    client.forward_response = types.messages.MessagesNotModified(count=4)
    with pytest.raises(MessageHistoryUnavailableError, match="not modified"):
        await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)


@pytest.mark.asyncio
async def test_forward_gap_short_slice_commits_then_confirms_empty_terminal_page() -> None:
    client = _ForwardClient()
    client.forward_response = types.messages.MessagesSlice(
        count=50,
        messages=cast(list[types.TypeMessage], [build_mock_message(id=14)]),
        topics=[],
        chats=[],
        users=[],
    )

    adapter = TelethonForwardGapPageAdapter(client)
    first = await adapter.fetch_page(7, after_message_id=13, should_stop=lambda: False)
    client.forward_response = types.messages.MessagesSlice(count=50, messages=[], topics=[], chats=[], users=[])
    terminal = await adapter.fetch_page(7, after_message_id=14, should_stop=lambda: False)

    assert [row.message.message_id for row in first.messages] == [14]
    assert first.complete is False
    assert terminal.messages == ()
    assert terminal.complete is True
    assert len(client.requests) == 2
    assert [cast(GetHistoryRequest, request).offset_id for request in client.requests] == [14, 15]


@pytest.mark.asyncio
async def test_forward_gap_exactly_full_page_requires_continuation() -> None:
    client = _ForwardClient()
    client.messages = [build_mock_message(id=message_id) for message_id in range(14, 114)]

    page = await TelethonForwardGapPageAdapter(client).fetch_page(
        7,
        after_message_id=13,
        should_stop=lambda: False,
    )

    assert len(page.messages) == 100
    assert page.complete is False


@pytest.mark.asyncio
async def test_forward_gap_marks_interruption_before_normalization() -> None:
    client = _ForwardClient()
    page = await TelethonForwardGapPageAdapter(client).fetch_page(
        7,
        after_message_id=13,
        should_stop=lambda: True,
    )

    assert page.messages == ()
    assert page.complete is False


@pytest.mark.asyncio
async def test_forward_gap_keeps_received_rows_when_interrupted() -> None:
    client = _ForwardClient()
    client.messages = [build_mock_message(id=15), build_mock_message(id=14)]
    checks = 0

    def should_stop() -> bool:
        nonlocal checks
        checks += 1
        return checks > 1

    page = await TelethonForwardGapPageAdapter(client).fetch_page(
        7,
        after_message_id=13,
        should_stop=should_stop,
    )

    assert [row.message.message_id for row in page.messages] == [14]
    assert page.complete is False


@pytest.mark.asyncio
async def test_access_probe_is_separate_and_uses_limit_one() -> None:
    client = _Client()
    result = await TelethonHistoryAccessProbe(client).probe_total_messages(7)

    assert result.total_messages == 42
    assert result.received == ()
    assert client.get_messages_calls == [{"entity": 7, "limit": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_kind", ["full", "forward", "probe"])
async def test_access_loss_is_translated_at_telegram_boundary(adapter_kind: str) -> None:
    client = _ForwardClient() if adapter_kind == "forward" else _Client()
    client.error = ChannelPrivateError(request=None)
    with pytest.raises(MessageHistoryAccessLostError) as caught:
        if adapter_kind == "full":
            await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)
        elif adapter_kind == "forward":
            await TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=0, should_stop=lambda: False)
        else:
            await TelethonHistoryAccessProbe(client).probe_total_messages(7)
    assert caught.value.reason_code == "ChannelPrivateError"


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_kind", ["full", "forward", "probe"])
@pytest.mark.parametrize(
    "error",
    [
        TelegramRpcAdmissionDeferred(retry_after_seconds=3),
        TelegramRpcThrottled(retry_after_seconds=4),
        asyncio.CancelledError(),
    ],
)
async def test_history_passes_scheduler_outcomes_without_translation(adapter_kind: str, error: BaseException) -> None:
    client = _ForwardClient() if adapter_kind == "forward" else _Client()
    client.error = error

    with pytest.raises(type(error)) as caught:
        if adapter_kind == "full":
            await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)
        elif adapter_kind == "forward":
            await TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=0, should_stop=lambda: False)
        else:
            await TelethonHistoryAccessProbe(client).probe_total_messages(7)

    assert caught.value is error


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_kind", ["full", "forward", "probe"])
async def test_ordinary_rpc_failure_is_translated_at_telegram_boundary(adapter_kind: str) -> None:
    client = _ForwardClient() if adapter_kind == "forward" else _Client()
    client.error = RPCError(None, "history failed")
    with pytest.raises(MessageHistoryUnavailableError):
        if adapter_kind == "full":
            await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)
        elif adapter_kind == "forward":
            await TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=0, should_stop=lambda: False)
        else:
            await TelethonHistoryAccessProbe(client).probe_total_messages(7)


def test_full_history_page_rejects_more_than_protocol_limit() -> None:
    message = ExtractedMessage(
        message=StoredMessage(
            dialog_id=1,
            message_id=1,
            sent_at=1,
            text=None,
            sender_id=None,
            sender_first_name=None,
            reply_to_msg_id=None,
            forum_topic_id=None,
            edit_date=None,
            grouped_id=None,
            reply_to_peer_id=None,
            out=0,
            is_service=0,
            post_author=None,
        ),
        reply_count=0,
    )
    with pytest.raises(ValueError, match="at most 100"):
        FullHistoryPage(messages=(message,) * 101, total_messages=None, next_before_message_id=1)
    with pytest.raises(ValueError, match="require a next cursor"):
        FullHistoryPage(messages=(message,), total_messages=1, next_before_message_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ChannelPrivateError(request=None), ValueError("Could not find the input entity")])
async def test_peer_resolution_failure_is_retryable_history_unavailability(error: Exception) -> None:
    class DeniedPeer(_Client):
        async def get_input_entity(self, peer: object) -> object:
            raise error

    client = DeniedPeer()
    for call in (
        lambda: TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0),
        lambda: TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=0, should_stop=lambda: False),
        lambda: TelethonHistoryAccessProbe(client).probe_total_messages(7),
    ):
        with pytest.raises(MessageHistoryUnavailableError):
            await call()
    assert client.requests == [] and client.get_messages_calls == []


@pytest.mark.asyncio
async def test_full_history_empty_page_and_invalid_response() -> None:
    client = _ForwardClient()
    client.forward_response = types.messages.Messages(messages=[], topics=[], chats=[], users=[])
    page = await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)
    assert page.messages == ()
    assert page.next_before_message_id is None
    client.forward_response = object()
    with pytest.raises(MessageHistoryUnavailableError, match="invalid response"):
        await TelethonFullHistoryPageAdapter(client).fetch_page(7, before_message_id=0)


@pytest.mark.asyncio
async def test_forward_gap_uses_names_from_response_without_lookup() -> None:
    client = _ForwardClient()
    message = types.Message(
        id=15,
        peer_id=types.PeerUser(7),
        date=None,
        message="hello",
        fwd_from=types.MessageFwdHeader(date=None, from_id=types.PeerUser(user_id=77)),
    )
    client.forward_response = types.messages.Messages(
        messages=[message], topics=[], chats=[], users=[types.User(id=77, first_name="Ada", last_name="Lovelace")]
    )
    page = await TelethonForwardGapPageAdapter(client).fetch_page(7, after_message_id=13, should_stop=lambda: False)
    assert page.messages[0].forward is not None
    assert page.messages[0].forward.fwd_from_name == "Ada Lovelace"
    assert client.remote_peer_lookups == 1
