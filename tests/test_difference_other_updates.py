"""PTS-bearing ``other_updates`` suppressed by the vendor box are recovered in server order."""

from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

import pytest
from telethon import types
from telethon._updates import ChannelState, MessageBox, SessionState
from telethon._updates.messagebox import ENTRY_ACCOUNT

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
