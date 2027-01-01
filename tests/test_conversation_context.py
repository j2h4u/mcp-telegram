"""Background download of the messages around the account's conversations."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict, Unpack, cast

import pytest
from telethon._updates.entitycache import EntityCache
from telethon.errors import ChannelPrivateError
from telethon.tl import types
from telethon.tl.functions.messages import GetHistoryRequest, GetRepliesRequest

from history_enrollment_helpers import seed_full_history_enrollment
from mcp_telegram.auth_scope import AUTH_SCOPE_VERSION, TelegramAuthScope
from mcp_telegram.conversation_context import ConversationContextDemandAdapter
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.image_authorization import ScopeCell, ScopeToken
from mcp_telegram.message_expiry import mark_message
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind

_SELF = 123
_CHANNEL = 123
_CHAT = -1000000000123
_DAY = 24 * 60 * 60


class _Facts(TypedDict, total=False):
    reply: int | None
    topic: int | None
    out: bool
    channel: int
    age: int


def _message(message_id: int, **facts: Unpack[_Facts]) -> types.Message:
    reply, topic = facts.get("reply"), facts.get("topic")
    header = None
    if topic is not None:
        header = types.MessageReplyHeader(
            forum_topic=True,
            reply_to_msg_id=reply or topic,
            reply_to_top_id=topic if reply not in (None, topic) else None,
        )
    elif reply is not None:
        header = types.MessageReplyHeader(reply_to_msg_id=reply)
    return types.Message(
        id=message_id,
        peer_id=types.PeerChannel(facts.get("channel", _CHANNEL)),
        date=datetime.fromtimestamp(time.time() - facts.get("age", 10 * _DAY), UTC),
        message="x",
        out=facts.get("out", False),
        reply_to=header,
    )


def _service(message_id: int) -> types.MessageService:
    return types.MessageService(
        id=message_id,
        peer_id=types.PeerChannel(_CHANNEL),
        date=datetime.fromtimestamp(time.time() - 10 * _DAY, UTC),
        action=types.MessageActionPinMessage(),
    )


class History:
    """Telegram's offset_id/add_offset window over one remote history per channel."""

    def __init__(self, *messages: types.Message | types.MessageService) -> None:
        self.cell = ScopeCell()
        assert self.cell.publish(TelegramAuthScope(AUTH_SCOPE_VERSION, _SELF, 2, 99))
        self.requests: list[GetHistoryRequest | GetRepliesRequest] = []
        self._self_id = _SELF
        self._mb_entity_cache = EntityCache()
        self.remote = {(_message_channel(item), item.id): item for item in messages}
        self.failures: dict[int, Exception] = {}
        self.page_caps: list[int] = []  # Telegram may return fewer messages than asked for

    def capture_image_scope(self) -> ScopeToken | None:
        return self.cell.capture()

    def claim_image_scope(self, token: ScopeToken) -> bool:
        return self.cell.claim(token)

    async def __call__(self, request: object) -> object:
        if not isinstance(request, GetHistoryRequest | GetRepliesRequest):
            raise TypeError(type(request).__name__)
        self.requests.append(request)
        channel = cast(types.InputPeerChannel, request.peer).channel_id
        if failure := self.failures.get(channel):
            raise failure
        rows = sorted((item for (owner, _), item in self.remote.items() if owner == channel), key=lambda i: -i.id)
        if isinstance(request, GetRepliesRequest):
            rows = [item for item in rows if _topic_of(item) == request.msg_id]
        position = sum(item.id >= request.offset_id for item in rows)
        start = position + request.add_offset
        window = rows[max(0, start) : max(0, start + request.limit)]
        if self.page_caps:
            window = window[: self.page_caps.pop(0)]
        return types.messages.Messages(messages=cast(list[types.TypeMessage], window), topics=[], chats=[], users=[])

    async def get_input_entity(self, peer: object) -> object:
        return types.InputPeerChannel(-cast(int, peer) - 1_000_000_000_000, 1)


def _message_channel(item: types.Message | types.MessageService) -> int:
    return cast(types.PeerChannel, item.peer_id).channel_id


def _topic_of(item: types.Message | types.MessageService) -> int | None:
    header = cast(types.MessageReplyHeader | None, item.reply_to)
    if header is None or not header.forum_topic:
        return None
    return cast(int | None, header.reply_to_top_id or header.reply_to_msg_id)


class Harness:
    def __init__(self, path: Path, client: History, writer: SQLiteWriter) -> None:
        self.path = path
        self.client = client
        self.db = _open_sync_db(path)
        self.writer = writer
        with self.db:
            self.db.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
        self.adapter = self.new_adapter()

    def new_adapter(self) -> ConversationContextDemandAdapter:
        return ConversationContextDemandAdapter(
            self.client,
            self.db,
            db_path=self.path,
            writer=self.writer,
            account_id=_SELF,
            context=2,
            inaccessible_retry=timedelta(days=3),
        )

    def chat(self, dialog_id: int = _CHAT, *, status: str = "own_only") -> None:
        with self.db:
            self.db.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES(?,?)", (dialog_id, status))

    def stored(self, message_id: int, *, dialog_id: int = _CHAT, **facts: Unpack[_Facts]) -> None:
        reply, topic = facts.get("reply"), facts.get("topic")
        out, age = facts.get("out", True), facts.get("age", 10 * _DAY)
        # Telegram holds the same facts as the stored copy.
        key = (-dialog_id - 1_000_000_000_000, message_id)
        if key in self.client.remote:
            self.client.remote[key] = _message(message_id, reply=reply, topic=topic, out=out, channel=key[0], age=age)
        with self.db:
            self.db.execute(
                'INSERT INTO messages(dialog_id,message_id,sent_at,text,"out",reply_to_msg_id,forum_topic_id) '
                "VALUES(?,?,?,'x',?,?,?)",
                (dialog_id, message_id, int(time.time()) - age, out, reply, topic),
            )

    def forum(self, *topic_ids: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO dialogs(dialog_id,name,type) VALUES(?,'f','forum')", (_CHAT,))
            self.db.executemany(
                "INSERT INTO topic_metadata(dialog_id,topic_id,title,is_general,is_deleted,updated_at) "
                "VALUES(?,?,'t',?,0,0)",
                ((_CHAT, topic_id, topic_id == 1) for topic_id in topic_ids),
            )

    async def slice(self) -> SliceOutcomeKind | None:
        """Run the next released slice; None when nothing is released."""
        status = self.adapter.status(time.time())
        if status is None or status.release_at > time.time():
            return None
        outcome = await self.adapter.run_slice(RpcAttemptBudget(2, selected=status.selected))
        return outcome.kind

    async def drain(self) -> None:
        for _ in range(40):
            if await self.slice() is None:
                return
        raise AssertionError("conversation context work does not end")

    def ids(self, table: str = "messages", dialog_id: int = _CHAT) -> set[int]:
        rows = self.db.execute(f"SELECT message_id FROM {table} WHERE dialog_id=?", (dialog_id,)).fetchall()
        return {message_id for (message_id,) in cast(list[tuple[int]], rows)}

    def settled(self) -> set[int]:
        return self.ids("conversation_context_settled")

    def recheck(self) -> None:
        with self.db:
            self.db.execute("UPDATE conversation_context_state SET next_check_at=0")


type _Make = Callable[..., Harness]


@pytest.fixture()
async def make(tmp_path: Path) -> AsyncIterator[_Make]:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    writer = await SQLiteWriter.open(path)
    made: list[Harness] = []

    def factory(*messages: types.Message | types.MessageService) -> Harness:
        harness = Harness(path, History(*messages), writer)
        made.append(harness)
        return harness

    yield factory
    for harness in made:
        harness.db.close()
    await writer.aclose()


def _plain(*ids: int) -> list[types.Message]:
    return [_message(message_id) for message_id in ids]


@pytest.mark.asyncio
async def test_missing_parent_then_grandparent_are_fetched(make: _Make) -> None:
    harness = make(*_plain(10, 11), _message(300, reply=10), *_plain(*range(600, 603)))
    harness.chat()
    harness.stored(700, reply=300)

    await harness.drain()

    assert {10, 300, 700} <= harness.ids()
    assert {10, 300, 700} <= harness.settled()


@pytest.mark.asyncio
async def test_one_request_covers_a_cluster_and_keeps_only_conversations(make: _Make) -> None:
    remote = [_message(i) for i in range(1, 41)]
    remote[9] = _message(10, out=True)
    remote[13] = _message(14, out=True)
    remote[29] = _message(30, reply=10)
    harness = make(*remote)
    harness.chat()
    harness.stored(10)
    harness.stored(14)

    assert await harness.slice() is SliceOutcomeKind.PROGRESSED

    assert len(harness.client.requests) == 1
    assert harness.ids() == {8, 9, 10, 11, 12, 13, 14, 15, 16, 30}
    assert harness.settled() == {10, 14}
    await harness.drain()
    assert {28, 29, 31, 32} <= harness.ids()
    assert harness.settled() == {10, 14, 30}
    assert len(harness.client.requests) == 2


@pytest.mark.asyncio
async def test_deleted_parent_is_settled_and_never_requested_again(make: _Make) -> None:
    harness = make(*_plain(*range(1, 10)))
    harness.chat()
    harness.stored(9, reply=5)
    del harness.client.remote[(_CHANNEL, 5)]

    await harness.drain()
    calls = len(harness.client.requests)
    harness.recheck()
    await harness.drain()

    assert 5 in harness.settled()
    assert len(harness.client.requests) == calls


@pytest.mark.asyncio
async def test_young_anchor_waits_and_late_reply_reopens_work(make: _Make) -> None:
    harness = make(*_plain(*range(1, 10)))
    harness.chat()
    harness.stored(5, age=60)

    await harness.drain()
    assert harness.client.requests == []

    with harness.db:
        harness.db.execute("UPDATE messages SET sent_at=0")
    harness.client.remote[(_CHANNEL, 5)] = _message(5, out=True)
    harness.recheck()
    await harness.drain()
    assert harness.settled() == {5}

    harness.stored(9, reply=5, out=False)
    harness.recheck()
    await harness.drain()
    assert harness.settled() == {5, 9}


@pytest.mark.asyncio
async def test_service_messages_do_not_count_and_pages_are_bounded(make: _Make) -> None:
    harness = make(*_plain(1, 2), *(_service(i) for i in range(3, 400)), *_plain(400))
    harness.chat()
    harness.stored(400)

    await harness.drain()

    assert len(harness.client.requests) == 3  # around the anchor, then one page for each unproven side
    assert harness.settled() == {400}


@pytest.mark.asyncio
async def test_forum_neighbours_come_from_the_same_topic(make: _Make) -> None:
    remote = [_message(i, topic=1000 if i % 2 else 2000) for i in range(10, 31)]
    harness = make(*remote)
    harness.chat()
    harness.forum(1000, 2000)
    harness.stored(21, topic=1000)

    await harness.drain()

    assert isinstance(harness.client.requests[0], GetRepliesRequest)
    assert harness.ids() == {17, 19, 21, 23, 25}


@pytest.mark.asyncio
async def test_general_reply_thread_is_not_a_topic(make: _Make) -> None:
    # 20 starts a thread of General; 18 and 22 belong to other threads, 25 to a real topic.
    remote = [_message(i) for i in range(16, 25)]
    remote[2] = _message(18, reply=3, topic=3)
    remote[6] = _message(22, reply=4, topic=4)
    harness = make(*remote, _message(25, topic=1000), _message(40, reply=20, topic=20))
    harness.chat()
    harness.forum(1, 1000)
    harness.stored(21, reply=20, topic=20)

    await harness.drain()

    assert all(isinstance(request, GetHistoryRequest) for request in harness.client.requests)
    assert {18, 19, 20, 21, 22, 23} <= harness.ids()
    assert 25 not in harness.ids()
    assert 21 in harness.settled()


@pytest.mark.asyncio
async def test_reply_to_own_thread_start_in_general_is_kept(make: _Make) -> None:
    harness = make(*_plain(*range(1, 13)), _message(40, reply=5, topic=5), *_plain(*range(41, 45)))
    harness.chat()
    harness.forum(1)
    harness.stored(5)

    await harness.drain()

    assert 40 in harness.ids()


@pytest.mark.asyncio
async def test_inaccessible_dialog_backs_off_and_others_continue(make: _Make) -> None:
    other = -1000000000456
    harness = make(*_plain(1, 2), _message(2, channel=456))
    harness.client.failures[_CHANNEL] = ChannelPrivateError(request=None)
    for dialog_id in (_CHAT, other):
        harness.chat(dialog_id)
        harness.stored(2, dialog_id=dialog_id)

    await harness.drain()

    (next_check_at,) = cast(
        tuple[int],
        harness.db.execute(
            "SELECT next_check_at FROM conversation_context_state WHERE dialog_id=?", (_CHAT,)
        ).fetchone(),
    )
    assert next_check_at - time.time() > 2 * _DAY
    assert harness.settled() == set()
    assert harness.ids("conversation_context_settled", other) == {2}
    assert harness.db.execute("SELECT status FROM synced_dialogs WHERE dialog_id=?", (_CHAT,)).fetchone() == (
        "own_only",
    )


@pytest.mark.asyncio
async def test_flood_wait_keeps_progress_and_a_restart_resumes(make: _Make) -> None:
    harness = make(*_plain(*range(1, 600)))
    harness.chat()
    harness.stored(5)
    harness.stored(505)
    await harness.slice()
    harness.client.failures[_CHANNEL] = TelegramRpcThrottled(retry_after_seconds=30)

    with pytest.raises(TelegramRpcThrottled):
        await harness.slice()
    assert harness.settled() == {5}

    harness.client.failures.clear()
    harness.adapter = harness.new_adapter()
    await harness.drain()
    assert harness.settled() == {5, 505}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["full_history", "access_lost", "direct"])
async def test_dialogs_out_of_scope_are_skipped(make: _Make, case: str) -> None:
    harness = make(*_plain(1, 2))
    dialog_id = 42 if case == "direct" else _CHAT
    harness.chat(dialog_id, status="access_lost" if case == "access_lost" else "own_only")
    if case == "full_history":
        with harness.db:
            seed_full_history_enrollment(harness.db, dialog_id, enabled=True)
    harness.stored(2, dialog_id=dialog_id)

    assert harness.adapter.status(time.time()) is None


@pytest.mark.asyncio
async def test_marked_row_kept_as_context_becomes_permanent(make: _Make) -> None:
    harness = make(*_plain(*range(1, 10)))
    harness.chat()
    harness.stored(5)
    harness.stored(4, out=False)
    with write_transaction(harness.db):
        mark_message(harness.db, _CHAT, 4, policy="non_member", marked_at=1)

    await harness.drain()

    assert harness.ids("message_expiry_marks") == set()
    assert harness.db.execute("SELECT status FROM synced_dialogs").fetchone() == ("own_only",)


@pytest.mark.asyncio
async def test_changed_account_scope_publishes_nothing(make: _Make) -> None:
    harness = make(*_plain(*range(1, 10)))
    harness.chat()
    harness.stored(5)
    harness.client.claim_image_scope = lambda token: False

    assert await harness.slice() is SliceOutcomeKind.STALE
    assert harness.ids() == {5}
    assert harness.settled() == set()


@pytest.mark.asyncio
async def test_transient_error_is_left_to_the_shared_retry(make: _Make) -> None:
    harness = make(*_plain(*range(1, 10)))
    harness.chat()
    harness.stored(5)
    harness.client.failures[_CHANNEL] = TimeoutError()

    assert await harness.slice() is SliceOutcomeKind.RETRYABLE_FAILURE
    assert harness.settled() == set()


async def test_short_page_does_not_prove_the_end_of_history(make: _Make) -> None:
    harness = make(*_plain(*range(1, 61)))
    harness.chat()
    harness.stored(30)
    harness.client.page_caps = [31]  # 60..30: every older message is cut off

    await harness.drain()

    assert harness.ids() == {28, 29, 30, 31, 32}


async def test_empty_page_does_not_settle_the_other_missing_parents(make: _Make) -> None:
    harness = make(*_plain(*range(1, 61)))
    harness.chat()
    harness.stored(20, reply=10)
    harness.stored(50, reply=40)
    harness.client.page_caps = [0]

    await harness.drain()

    assert {10, 20, 40, 50} <= harness.ids()


async def test_replies_of_others_to_an_ancestor_are_not_stored(make: _Make) -> None:
    remote = _plain(*range(1, 61))
    remote[29] = _message(30, reply=10)  # another comment under the same post
    remote[49] = _message(50, reply=20)  # a late reply to the account
    harness = make(*remote)
    harness.chat()
    harness.stored(20, reply=10)

    await harness.drain()

    assert harness.ids() == {8, 9, 10, 11, 12, 18, 19, 20, 21, 22, 48, 49, 50, 51, 52}
