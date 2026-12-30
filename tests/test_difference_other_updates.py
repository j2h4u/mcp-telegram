"""PTS-bearing ``other_updates`` suppressed by the vendor box are recovered in server order."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

import pytest
from telethon import types
from telethon._updates import ChannelState, MessageBox, SessionState
from telethon._updates.messagebox import ENTRY_ACCOUNT
from telethon.tl.functions.updates import GetChannelDifferenceRequest

from mcp_telegram.telegram_update_admission import GateMessageBox

DATE = datetime(2026, 12, 20, 16, 42, tzinfo=UTC)
CHANNEL_ID = 123


def _box() -> GateMessageBox:
    import logging

    previous = MessageBox(logging.getLogger("difference-other-updates"))
    previous.load(
        SessionState(99, 0, False, 762851, 0, int(DATE.timestamp()), 111100, None),
        [ChannelState(CHANNEL_ID, 20)],
    )
    return GateMessageBox(previous, lambda _key: None, lambda _request: "method")


class _DifferenceCtor(Protocol):
    def __call__(self, **kwargs: object) -> types.updates.Difference: ...


class _DifferenceSliceCtor(Protocol):
    def __call__(self, **kwargs: object) -> types.updates.DifferenceSlice: ...


_make_difference = cast(_DifferenceCtor, types.updates.Difference)
_make_difference_slice = cast(_DifferenceSliceCtor, types.updates.DifferenceSlice)


def _state(pts: int) -> types.updates.State:
    return types.updates.State(pts, 0, DATE + timedelta(seconds=10), 111109, 0)


def _new_message(message_id: int) -> types.Message:
    return types.Message(
        id=message_id, peer_id=types.PeerUser(55), date=DATE, message="fixture", from_id=types.PeerUser(55)
    )


def _cache() -> object:
    from telethon._updates import EntityCache

    return EntityCache()


@pytest.mark.asyncio
async def test_difference_recovers_account_delete_and_read_updates_in_server_order() -> None:
    box = _box()
    box.try_begin_get_diff(ENTRY_ACCOUNT, "offline fixture")
    deletion = types.UpdateDeleteMessages([349147, 349156, 349160], 762867, 0)
    read = types.UpdateReadHistoryInbox(types.PeerUser(55), 349123, 0, 762867, 0)
    difference = _make_difference(
        new_messages=[_new_message(11)],
        new_encrypted_messages=[],
        other_updates=[deletion, read],
        chats=[],
        users=[],
        state=_state(762867),
    )

    result = box.apply_difference(difference, _cache())

    assert result is not None
    updates = result[0]
    assert updates[0] is deletion
    assert updates[1] is read
    assert isinstance(updates[2], types.UpdateNewMessage)
    assert len(updates) == 3


@pytest.mark.asyncio
async def test_difference_slice_recovers_account_other_updates() -> None:
    box = _box()
    box.try_begin_get_diff(ENTRY_ACCOUNT, "offline fixture")
    deletion = types.UpdateDeleteMessages([349146], 762867, 0)
    difference = _make_difference_slice(
        new_messages=[],
        new_encrypted_messages=[],
        other_updates=[deletion],
        chats=[],
        users=[],
        intermediate_state=_state(762867),
    )

    result = box.apply_difference(difference, _cache())

    assert result is not None
    assert result[0] == [deletion]


@pytest.mark.asyncio
async def test_difference_does_not_duplicate_updates_the_vendor_already_emitted() -> None:
    box = _box()
    box.try_begin_get_diff(ENTRY_ACCOUNT, "offline fixture")
    unrelated = types.UpdateUserStatus(55, types.UserStatusOnline(DATE))
    deletion = types.UpdateDeleteMessages([349146], 762867, 0)
    difference = _make_difference(
        new_messages=[],
        new_encrypted_messages=[],
        other_updates=[unrelated, deletion],
        chats=[],
        users=[],
        state=_state(762867),
    )

    result = box.apply_difference(difference, _cache())

    assert result is not None
    assert result[0] == [unrelated, deletion]


@pytest.mark.asyncio
async def test_channel_difference_recovers_channel_delete_updates() -> None:
    for final in (False, True):
        box = _box()
        box.try_begin_get_diff(CHANNEL_ID, "offline fixture")
        request = box.get_channel_difference(_channel_cache())
        assert request is not None
        deletion = types.UpdateDeleteChannelMessages(CHANNEL_ID, [7, 8], 21, 2)
        difference = types.updates.ChannelDifference(
            pts=21,
            new_messages=[],
            other_updates=[deletion],
            chats=[types.ChannelForbidden(CHANNEL_ID, 456, "fixture")],
            users=[],
            final=final,
        )

        result = box.apply_channel_difference(request, difference, _channel_cache())

        assert result is not None
        assert cast(list[object], result[0]) == [deletion]


def _channel_cache() -> object:
    from telethon._updates import EntityCache

    cache = EntityCache()
    cache.extend([], [types.ChannelForbidden(CHANNEL_ID, 456, "fixture")])
    return cache


def _poll_interval_minutes(box: GateMessageBox) -> int:
    return round((box.map[CHANNEL_ID].deadline - asyncio.get_running_loop().time()) / 60)


def _poll(box: GateMessageBox, diff: object) -> int:
    box.try_begin_get_diff(CHANNEL_ID, "offline fixture")
    box.apply_channel_difference(
        GetChannelDifferenceRequest(types.InputChannel(CHANNEL_ID, 1), types.ChannelMessagesFilterEmpty(), 20, 100),
        diff,
        _cache(),
    )
    return _poll_interval_minutes(box)


def _channel_message(pts: int) -> types.UpdateNewChannelMessage:
    message = types.Message(id=pts, peer_id=types.PeerChannel(CHANNEL_ID), date=DATE, message="fixture")
    return types.UpdateNewChannelMessage(message, pts, 1)


@pytest.mark.asyncio
async def test_silent_channel_is_polled_less_often_until_it_shows_activity() -> None:
    box = _box()
    empty = types.updates.ChannelDifferenceEmpty(pts=20, final=True)

    assert [_poll(box, empty) for _ in range(4)] == [30, 60, 60, 60]

    content = types.updates.ChannelDifference(
        pts=21, new_messages=[_channel_message(21).message], other_updates=[], chats=[], users=[], final=True
    )
    assert _poll(box, content) == 15
    assert _poll(box, types.updates.ChannelDifferenceEmpty(pts=21, final=True)) == 30


@pytest.mark.asyncio
async def test_push_returns_a_silent_channel_to_the_normal_poll_interval() -> None:
    box = _box()
    empty = types.updates.ChannelDifferenceEmpty(pts=20, final=True)
    assert [_poll(box, empty) for _ in range(2)] == [30, 60]

    pushed = types.Updates(updates=[_channel_message(21)], users=[], chats=[], date=DATE, seq=0)
    delivered: list[object] = []
    box.process_updates(pushed, _cache(), delivered)

    assert _poll_interval_minutes(box) == 15
    assert _poll(box, types.updates.ChannelDifferenceEmpty(pts=21, final=True)) == 30


@pytest.mark.asyncio
async def test_server_hint_fetches_a_silent_channel_without_waiting() -> None:
    box = _box()
    empty = types.updates.ChannelDifferenceEmpty(pts=20, final=True)
    assert [_poll(box, empty) for _ in range(2)] == [30, 60]

    hint = types.Updates(updates=[types.UpdateChannelTooLong(CHANNEL_ID, pts=25)], users=[], chats=[], date=DATE, seq=0)
    box.process_updates(hint, _cache(), [])

    assert CHANNEL_ID in box.getting_diff_for


@pytest.mark.asyncio
async def test_dormant_channel_backs_off_to_a_day_until_it_shows_activity() -> None:
    box = _box()
    box.load_channel_activity({CHANNEL_ID: time.time() - 60 * 86400})
    empty = types.updates.ChannelDifferenceEmpty(pts=20, final=True)
    assert [_poll(box, empty) for _ in range(8)] == [30, 60, 120, 240, 480, 960, 1440, 1440]

    content = types.updates.ChannelDifference(
        pts=21, new_messages=[_channel_message(21).message], other_updates=[], chats=[], users=[], final=True
    )
    assert _poll(box, content) == 15
    now_empty = types.updates.ChannelDifferenceEmpty(pts=21, final=True)
    assert [_poll(box, now_empty) for _ in range(3)] == [30, 60, 60]


@pytest.mark.asyncio
async def test_recently_active_channel_keeps_the_hourly_ceiling() -> None:
    box = _box()
    box.load_channel_activity({CHANNEL_ID: time.time() - 86400})
    empty = types.updates.ChannelDifferenceEmpty(pts=20, final=True)
    assert [_poll(box, empty) for _ in range(4)] == [30, 60, 60, 60]
