"""Tests for GetEntityInfo / _get_entity_info — User and Bot kinds.

SPEC Reqs covered: 1 (registration smoke via dispatch), 2 (type discriminator
for user/bot), 3 (common envelope), 4 (User/Bot field surface fully preserved),
10 (no file_id / file_reference / download_*).
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import ChannelPrivateError

# HIGH-1 from 47-REVIEWS.md cycle 3 (codex 2026-04-25): User/Bot fixtures
# MUST construct mocks with spec=User so `isinstance(entity, User)` inside
# `_classify_dialog_type()` returns True. Without spec=User, plain
# MagicMock() never satisfies the isinstance check and the User branch is
# silently not exercised. Module-level import keeps the spec= reference
# cheap (no per-test imports).
from telethon.tl.types import Channel, PeerNotifySettings, PeerSettings, Photo, User, UserFull  # type: ignore[import-untyped]

from mcp_telegram.daemon_api import DaemonAPIServer, DaemonClientLike
from mcp_telegram.entity_profile.contracts import (
    ObservationBoundary,
    ProfileCollectionPage,
    TargetKind,
    UserProfileObservation,
    UserReference,
)
from mcp_telegram.entity_profile.full_user_normalization import normalize_full_user_response
from mcp_telegram.entity_profile.ports import UserProfilePort
from mcp_telegram.entity_profile.semantic_normalization import normalize_collection_item
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.tools.entity_info import GetEntityInfo, _entity_structured_content
from tests.daemon_api_policy import make_daemon_api_policy
from tests.helpers import (
    ClientChatAvatarHistoryPort,
    ClientUserAvatarHistoryPort,
    FakeUserProfilePort,
    LoudChannelProfilePort,
    LoudGroupProfilePort,
    LoudUserProfilePort,
    acquire_entity_profile,
    client_profile_collection_page,
    in_memory_sync_db,
)
from tests.sqlite_writer_helpers import inline_writer

_TEST_DBS: list[sqlite3.Connection] = []


def _dict(value: object) -> dict[str, object]:
    return cast(dict[str, object], value)


def _dict_at(value: object, *keys: str) -> dict[str, object]:
    current = _dict(value)
    for key in keys:
        current = _dict(current[key])
    return current


@pytest.fixture(autouse=True)
def _close_test_db():
    yield
    while _TEST_DBS:
        conn = _TEST_DBS.pop()
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - best-effort fixture cleanup, preserve old teardown semantics
            pass


@pytest.fixture(autouse=True)
def _patch_get_peer_id():
    with patch(
        "mcp_telegram.daemon_api.telethon_utils.get_peer_id",
        side_effect=lambda entity: int(getattr(entity, "id", 0)),
    ):
        yield


def _make_db() -> sqlite3.Connection:
    conn = in_memory_sync_db()
    _TEST_DBS.append(conn)
    return conn


def make_server(
    conn: sqlite3.Connection | None = None,
    client: DaemonClientLike | None = None,
    user_profile_port: UserProfilePort | None = None,
) -> DaemonAPIServer:
    if conn is None:
        conn = _make_db()
    if client is None:
        client = MagicMock()
    shutdown_event = asyncio.Event()
    server = DaemonAPIServer(
        conn,
        cast(DaemonClientLike, client),
        lambda _reason: shutdown_event.set(),
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=user_profile_port if user_profile_port is not None else LoudUserProfilePort(),
        user_avatar_history_port=ClientUserAvatarHistoryPort(client),
        chat_avatar_history_port=ClientChatAvatarHistoryPort(client),
        policy=make_daemon_api_policy(),
    )
    server._ready = True
    return server


async def _acquire_local_profile(server: DaemonAPIServer, entity_id: int, kind: str, name: str) -> None:
    await acquire_entity_profile(
        server._get_entity_info_service(), entity_id, {"id": entity_id, "type": kind, "name": name}
    )


def _make_user_mock(**kwargs: object) -> MagicMock:
    # HIGH-1 from 47-REVIEWS.md cycle 3 (codex 2026-04-25): spec=User makes
    # `isinstance(u, User)` return True so `_classify_dialog_type()` actually
    # routes through the User branch. Plain MagicMock() (the cycle-3 bug)
    # silently bypasses the User branch — the same root cause as the
    # cycle-2 HIGH that was fixed for Channel. Note: Telegram bots are also
    # represented by `telethon.tl.types.User` instances with `bot=True` —
    # there is no separate `Bot` class, so `spec=User` is correct for both
    # user and bot fixtures.
    u = MagicMock(spec=User)
    u.id = kwargs.get("id", 12345)
    u.first_name = kwargs.get("first_name", "Alice")
    u.last_name = kwargs.get("last_name", "Smith")
    u.username = kwargs.get("username", "alice")
    u.bot = kwargs.get("bot", False)
    u.contact = kwargs.get("contact", False)
    u.mutual_contact = kwargs.get("mutual_contact", False)
    u.close_friend = kwargs.get("close_friend", False)
    u.verified = u.premium = u.scam = u.fake = u.restricted = False
    u.phone = kwargs.get("phone")
    u.lang_code = kwargs.get("lang_code")
    u.usernames = []
    u.emoji_status = None
    u.restriction_reason = []
    u.send_paid_messages_stars = None
    u.status = None
    return u


def _make_channel_mock(**kwargs: object) -> MagicMock:
    channel = MagicMock(spec=Channel)
    channel.id = kwargs.get("id", 777)
    channel.title = kwargs.get("title", "Personal Lab")
    channel.username = kwargs.get("username", "personal_lab")
    channel.megagroup = False
    channel.broadcast = True
    channel.forum = False
    return channel


class _UserProfileFixturePort(FakeUserProfilePort):
    def __init__(self, observation: UserProfileObservation, client: object) -> None:
        super().__init__(observation)
        self.client = client

    async def fetch_profile_collection_page(
        self, reference: UserReference, section: str, cursor: Mapping[str, object]
    ) -> ProfileCollectionPage:
        del cursor
        page = await client_profile_collection_page(self.client, reference, section)
        if section != "avatar_history":
            return page
        items = []
        for item in page.items:
            date = item.fields.get("date")
            photo = Photo(
                cast(int, item.fields["id"]),
                987654321,
                b"private-ref",
                datetime.fromisoformat(date) if isinstance(date, str) else None,
                [],
                4,
            )
            fields, coverage, diagnostics = normalize_collection_item(photo)
            assert not diagnostics
            items.append(replace(item, fields=fields, coverage=coverage))
        return replace(page, items=tuple(items))


def _user_profile_port(
    user: MagicMock,
    full: MagicMock,
    client: object,
) -> FakeUserProfilePort:
    full_user = cast(object, full.full_user)
    user_id = cast(int, user.id)
    user_is_bot = cast(bool, user.bot)
    response = SimpleNamespace(full_user=full_user, users=[user], chats=getattr(full, "chats", []))
    observation = normalize_full_user_response(
        response,
        target_id=user_id,
        target_kind=TargetKind.BOT if user_is_bot else TargetKind.USER,
        observation=ObservationBoundary(100.0, 100.0),
        owner_account_id=1,
    )
    return _UserProfileFixturePort(observation, client)


@pytest.mark.asyncio
async def test_get_entity_info_user_type() -> None:
    """SPEC Req 2: User entity (bot=False) returns type='user'."""
    user = _make_user_mock(id=1, bot=False)
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 1, "user", "Alice Smith")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 1})
    assert r["ok"] is True, f"got {r}"
    assert _dict(r["data"])["type"] == "user"


@pytest.mark.asyncio
async def test_get_entity_info_user_avatar_history_handles_photos_without_count() -> None:
    """User avatar collection should tolerate Photos-like results without count."""
    user = _make_user_mock(id=11, bot=False)
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    photo = MagicMock(id=77, date=datetime(2026, 6, 23, 12, 0, tzinfo=UTC))
    del photos.count
    photos.photos = [photo]
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 11, "user", "Alice Smith")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 11})
    assert r["ok"] is True, f"got {r}"
    d = _dict(r["data"])
    page = await server._dispatch({"method": "get_entity_info", "entity_id": 11, "section": "avatar_history"})
    selected = _dict_at(page, "data", "page")
    assert _dict_at(d, "collections", "avatar_history")["reported_count"] == 1
    items = cast(list[dict[str, object]], selected["items"])
    assert len(items) == 1 and items[0]["state"] == "retained"
    assert _dict(items[0]["value"])["id"] == 77
    assert _dict(items[0]["value"])["date"] == "2026-06-23T12:00:00+00:00"


@pytest.mark.asyncio
async def test_get_entity_info_bot_type() -> None:
    """SPEC Req 2 + CONTEXT D-08: User entity with bot=True returns type='bot'."""
    bot = _make_user_mock(id=2, bot=True, first_name="MyBot")
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=bot)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, bot.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(bot, full, client))
    await _acquire_local_profile(server, 2, "bot", "MyBot")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 2})
    assert r["ok"] is True
    d = _dict(r["data"])
    assert d["type"] == "bot"
    assert d["bot"] is True


@pytest.mark.asyncio
async def test_bot_profile_acquisition_uses_bot_kind_and_get_does_not_repeat_it() -> None:
    bot = _make_user_mock(id=6, bot=True, first_name="ProfileBot")
    channel = _make_channel_mock(id=777, title="Bot Notes", username="bot_notes")
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=bot)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, bot.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about="bot bio",
        personal_channel_id=777,
        personal_channel_message=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        folder_id=None,
    )
    full.chats = [channel]
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    port = _user_profile_port(bot, full, client)
    server = make_server(client=client, user_profile_port=port)
    await _acquire_local_profile(server, 6, "bot", "ProfileBot")
    acquisition_calls = list(port.calls)

    with patch.object(server, "_ready", True):
        result = await server._dispatch({"method": "get_entity_info", "entity_id": 6})

    assert result["ok"] is True
    assert acquisition_calls == [(6, TargetKind.BOT), (6, TargetKind.BOT)]
    assert port.calls == acquisition_calls
    personal_channel = _dict(_dict(result["data"])["personal_channel"])
    assert personal_channel["metadata_source"] == "user_full_chats"
    assert personal_channel["title"] == "Bot Notes"
    await server.shutdown()


@pytest.mark.asyncio
async def test_get_entity_info_common_envelope_user() -> None:
    """SPEC Req 3: User response carries the common envelope keys."""
    user = _make_user_mock(id=3)
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about="bio text",
        personal_channel_id=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 3, "user", "Alice Smith")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 3})
    assert r["ok"] is True
    d = _dict(r["data"])
    for key in ("id", "type", "name", "username", "about", "my_membership", "collections"):
        assert key in d, f"missing common envelope key: {key}"
    assert d["about"] == "bio text"
    assert isinstance(d["my_membership"], dict)
    assert _dict_at(d, "collections", "avatar_history")["reported_count"] == 0


@pytest.mark.asyncio
async def test_get_entity_info_user_field_surface_preserved() -> None:
    """SPEC Req 4: User payload preserves every field the prior user-info tool carried."""
    user = _make_user_mock(id=4, phone="+12025551234", lang_code="en")
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=999,
        birthday=None,
        blocked=False,
        ttl_period=86400,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 4, "user", "Alice Smith")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 4})
    d = _dict(r["data"])
    # Every field the prior user-info data dict carried — see daemon_api.py history.
    for key in (
        "first_name",
        "last_name",
        "extra_usernames",
        "emoji_status_id",
        "status",
        "phone",
        "lang_code",
        "contact",
        "mutual_contact",
        "close_friend",
        "send_paid_messages_stars",
        "personal_channel_id",
        "verified",
        "premium",
        "bot",
        "scam",
        "fake",
        "restricted",
        "restriction_reason",
        "blocked",
        "ttl_period",
        "note",
        "folder_name",
    ):
        assert key in d, f"User field surface regression: missing {key}"
    assert d["phone"] == "+12025551234"
    assert d["lang_code"] == "en"
    assert d["personal_channel_id"] == 999
    assert d["ttl_period"] == 86400
    acquisition = _dict_at(d, "semantic", "acquisition")
    field_coverage = {row["path"]: row for row in cast(list[dict[str, object]], acquisition["field_coverage"])}
    for field in (
        "birthday",
        "private_forward_name",
        "bot_info",
        "business_location",
        "business_intro",
        "business_work_hours",
        "folder_id",
    ):
        assert field not in d
        fact = field_coverage["full_user." + field]
        assert fact["state"] == "api_not_returned" and fact["authoritative"] is False
        assert fact["reason"] == "endpoint_did_not_return_value"
    assert _dict_at(d, "semantic", "fields")["full_user.about"] is None
    about = field_coverage["full_user.about"]
    assert about["state"] == "cleared" and about["authoritative"] is True
    assert _dict_at(d, "collections", "common_chats")["reported_count"] is None


@pytest.mark.asyncio
async def test_get_entity_info_user_personal_channel_card_from_full_user_chats() -> None:
    user = _make_user_mock(id=44)
    channel = _make_channel_mock(id=777, title="Deep Reality Notes", username="deep_reality")
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    long_text = "0123456789" * 12
    attached_message = MagicMock()
    attached_message.message = long_text
    attached_date = datetime(2026, 6, 23, 12, 0, tzinfo=UTC)
    attached_message.date = attached_date
    get_messages = AsyncMock(return_value=[attached_message])
    client.get_messages = get_messages
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=777,
        personal_channel_message=55,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    full.chats = [channel]
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    conn = _make_db()
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted, is_service) VALUES (?, ?, ?, ?, 0, 0)",
            (-1000000000777, 55, int(attached_date.timestamp()), long_text),
        )
    server = make_server(
        conn=conn,
        client=client,
        user_profile_port=_user_profile_port(user, full, client),
    )
    await _acquire_local_profile(server, 44, "user", "Alice Smith")

    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 44})

    d = _dict(r["data"])
    personal_channel = _dict(d["personal_channel"])
    assert personal_channel == {
        "channel_id": 777,
        "dialog_id": -1000000000777,
        "title": "Deep Reality Notes",
        "username": "deep_reality",
        "url": "https://t.me/deep_reality",
        "metadata_source": "user_full_chats",
        "attached_message_id": 55,
        "latest_or_attached_post": {
            "source": "local_latest_message",
            "message_id": 55,
            "sent_at": 1782216000,
            "text_preview": long_text[:100],
            "char_count": len(long_text),
            "is_truncated": True,
        },
    }
    assert "access_hash" not in repr(r["data"])
    get_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_entity_info_user_partial_personal_channel_skips_local_enrichment() -> None:
    conn = _make_db()
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO entities (id, type, name, username, updated_at) VALUES (?, 'channel', ?, ?, 1700000000)",
            (-1000000000777, "Local Channel", "local_channel"),
        )
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted, is_service) VALUES (?, 10, 100, ?, 0, 0)",
            (-1000000000777, "older local post"),
        )
        conn.execute(
            "INSERT INTO messages (dialog_id, message_id, sent_at, text, is_deleted, is_service) VALUES (?, 11, 200, ?, 0, 0)",
            (-1000000000777, "latest local post"),
        )

    user = _make_user_mock(id=45)
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    get_messages = AsyncMock()
    client.get_messages = get_messages
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=777,
        personal_channel_message=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    full.chats = []
    photos.count = 0
    photos.photos = []
    client.side_effect = [common, photos]
    server = make_server(conn=conn, client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 45, "user", "Alice Smith")

    with patch.object(server, "_ready", True):
        conn.commit()
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 45})

    d = _dict(r["data"])
    assert d["personal_channel_id"] == 777
    assert d["personal_channel"] is None
    assert d["personal_channel_unavailable_reason"] == "channel_metadata_invalid"
    assert get_messages.await_count == 0


@pytest.mark.asyncio
async def test_get_entity_info_no_download_keys_user() -> None:
    """SPEC Req 10: response must contain no file_id / file_reference / download_* keys."""
    user = _make_user_mock(id=5)
    client = AsyncMock()
    client.get_entity = AsyncMock(return_value=user)
    common, full, photos = MagicMock(), MagicMock(), MagicMock()
    common.chats = []
    full.full_user = UserFull(
        id=cast(int, user.id),
        settings=PeerSettings(),
        notify_settings=PeerNotifySettings(),
        common_chats_count=0,
        about=None,
        personal_channel_id=None,
        birthday=None,
        blocked=False,
        ttl_period=None,
        private_forward_name=None,
        bot_info=None,
        business_location=None,
        business_intro=None,
        business_work_hours=None,
        note=None,
        folder_id=None,
    )
    # Photo mock with id+date AND additional bytes-like attrs that must NOT leak.
    photo = MagicMock()
    photo.id = 10001
    photo.date = MagicMock(isoformat=lambda: "2024-01-01T00:00:00")
    photos.count = 1
    photos.photos = [photo]
    client.side_effect = [common, photos]
    server = make_server(client=client, user_profile_port=_user_profile_port(user, full, client))
    await _acquire_local_profile(server, 5, "user", "Alice Smith")
    with patch.object(server, "_ready", True):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": 5})

    def _walk_keys(o: object):
        if isinstance(o, dict):
            for k in o:
                yield k
                yield from _walk_keys(o[k])
        elif isinstance(o, list):
            for it in o:
                yield from _walk_keys(it)

    forbidden = re.compile(r"^(file_id|file_reference|download_)")
    bad = [k for k in _walk_keys(_dict(r["data"])) if forbidden.match(str(k))]
    assert not bad, f"forbidden download-related keys present: {bad}"
    selected = await server._dispatch({"method": "get_entity_info", "entity_id": 5, "section": "avatar_history"})
    assert not [key for key in _walk_keys(_dict(selected["data"])) if forbidden.match(str(key))]
    data = _dict(selected["data"])
    assert _dict_at(data, "collections", "avatar_history")["reported_count"] == 1
    items = cast(list[dict[str, object]], _dict_at(data, "page")["items"])
    assert len(items) == 1 and items[0]["state"] == "retained"
    assert _dict(items[0]["value"])["id"] == 10001
    assert _dict(items[0]["value"])["date"] == "2024-01-01T00:00:00"
    assert "987654321" not in repr(data) and "private-ref" not in repr(data)


@pytest.mark.asyncio
async def test_unobserved_common_chats_stay_unknown_through_mcp_projection() -> None:
    conn = _make_db()
    with write_transaction(conn):
        conn.execute("INSERT INTO entities (id, name, type, updated_at) VALUES (42, 'Alice', 'user', 1)")
    server = make_server(conn)
    response = await server._dispatch({"method": "get_entity_info", "entity_id": 42})
    assert response["ok"] is True
    data = _dict(response["data"])
    assert "common_chats" not in data
    result = _entity_structured_content(
        args=GetEntityInfo(exact_entity_id=42),
        data=data,
        entity_id=42,
        display_name="Alice",
        resolution="exact_entity_id",
    )
    assert "common_chats" not in _dict(result["relationships"])
    assert "common_chats" not in _dict(result["type_specific"])


@pytest.mark.asyncio
async def test_get_entity_info_entity_not_found() -> None:
    """An unknown local identity stays unknown without a Telegram lookup."""
    client = AsyncMock()
    client.get_entity = AsyncMock(side_effect=ValueError("No entity 99999"))
    server = make_server(client=client)
    r = await server._dispatch({"method": "get_entity_info", "entity_id": 99999})
    assert r["ok"] is False
    assert r["error"] == "entity_not_observed"
    assert r["data"] is None
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_get_entity_info_access_lost_is_returned_without_duplicate_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    entity_id = -1000000009101
    channel_name = "Archived Fixture Channel"
    conn = _make_db()
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO dialogs (dialog_id, name, type, archived) VALUES (?, ?, ?, ?)",
            (entity_id, channel_name, "channel", 1),
        )
        conn.execute(
            "INSERT INTO entities (id, type, name, username, updated_at) VALUES (?, 'channel', ?, NULL, 1)",
            (entity_id, channel_name),
        )
    client = AsyncMock()
    client.get_entity = AsyncMock(side_effect=ChannelPrivateError(request=None))
    server = make_server(conn=conn, client=client)
    caplog.clear()  # Exclude ensure_sync_schema INFO emitted while constructing the fixture.

    with caplog.at_level("WARNING", logger="mcp_telegram.daemon_api"):
        r = await server._dispatch({"method": "get_entity_info", "entity_id": entity_id})

    assert r["ok"] is True
    assert _dict(r["data"])["name"] == channel_name
    assert not [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("mcp_telegram")
    ]
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_get_entity_info_dispatcher_route() -> None:
    """SPEC Req 1 (smoke): _dispatch routes 'get_entity_info' to _get_entity_info."""
    client = AsyncMock()
    client.get_entity = AsyncMock(side_effect=ValueError("smoke"))
    server = make_server(client=client, user_profile_port=FakeUserProfilePort())
    await _acquire_local_profile(server, 1, "user", "Route Test")
    r = await server._dispatch({"method": "get_entity_info", "entity_id": 1})
    assert r["ok"] is True, "must route to the durable local read"
    assert _dict(r["data"])["id"] == 1
    cast(AsyncMock, client.get_entity).assert_not_awaited()


@pytest.mark.asyncio
async def test_old_entity_dispatch_route_removed() -> None:
    """CONTEXT D-11: atomic removal — legacy dispatch route must be gone, unknown_method returned."""
    server = make_server()
    old_route = "get_" + "user_info"  # literal avoided; this string must not appear in source
    r = await server._dispatch({"method": old_route, "user_id": 1})
    assert r["ok"] is False
    assert r["error"] == "unknown_method"


def test_dm_peer_ids_excludes_access_lost() -> None:
    """LOW-1 from 47-REVIEWS.md: _dm_peer_ids skips access-lost DM peers.

    Operator no longer 'knows' someone whose chat was deleted or who blocked
    them. The synced_dialogs.status='access_lost' rows must NOT appear in
    the contacts_subscribed denominator.

    HIGH-B fix from 47-REVIEWS.md cycle 2 (2026-04-25): the INSERT
    statements MUST NOT reference a `dialog_type` column — the production
    `synced_dialogs` schema does not have one (verify in
    src/mcp_telegram/sync_db.py), and the `_dm_peer_ids` query does not
    filter on it. Including `dialog_type` in the INSERT raises
    sqlite3.OperationalError: table synced_dialogs has no column named
    dialog_type. The dialog_id sign + status filter alone are
    authoritative: positive ids are DM/User peers (Telethon convention),
    negative ids are groups/channels.
    """
    server = make_server()
    # Insert two DM peers: one synced, one access_lost.
    with write_transaction(server._conn):
        server._conn.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (111,))
        server._conn.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'access_lost')", (222,))
        # Negative dialog_id (group/channel) must also stay excluded.
        server._conn.execute("INSERT INTO synced_dialogs (dialog_id, status) VALUES (?, 'synced')", (-1001,))
    peers = server._profile_owner._deps.dm_peer_ids()
    assert peers == {111}, f"expected only the synced DM peer, got {peers}"
