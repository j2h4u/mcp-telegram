"""Mention search profiles: matching, checking stored messages, retention and reading."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, Unpack
from unittest.mock import MagicMock

import pytest
from telethon.tl.types import (
    MessageEntityMentionName,
    MessageEntityTextUrl,
    MessageFwdHeader,
    PeerChannel,
    PeerUser,
)

from helpers import build_mock_message
from mcp_telegram import mention_index
from mcp_telegram.config import ConfigError, load_config
from mcp_telegram.daemon import _prune_expired_messages, _PruneStall
from mcp_telegram.event_handlers import EventHandlerManager
from mcp_telegram.mention_index import MentionIndexer, match_queued, mention_checks_unfinished, publish_matches
from mcp_telegram.mention_matcher import (
    MentionMatcher,
    MentionProfile,
    MentionSignal,
    MentionVocabulary,
)
from mcp_telegram.message_protection import protected_message_ids
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from test_daemon_api_read_state import make_server
from test_event_handlers import make_manager, make_message_edited_event, make_new_message_event
from test_message_retention import _CHAT, _POST_TIME, _SELF, _deliver, _ids, _listed, _message, _status

_OWNER = MentionProfile(
    "owner",
    "Me",
    (
        MentionSignal("github", exact=("github.com/zorblax",)),
        MentionSignal("telegram", account=True),
        MentionSignal("nick", exact=("zorblax", "Иван Петров")),
        MentionSignal("first name", ambiguous=("Ivan",)),
    ),
)
_PRODUCT = MentionProfile(
    "startup", "Rocket", (MentionSignal("site", exact=("example.com",)), MentionSignal("name", ambiguous=("rocket",)))
)
_PROFILES = (_OWNER, _PRODUCT)
_WEEK = {"since_utc": "2024-01-01T00:00:00Z", "until_utc": "2024-01-08T00:00:00Z"}


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    return path


@pytest.fixture()
def db(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = _open_sync_db(db_path)
    conn.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
    conn.execute("INSERT INTO entities(id,type,username,updated_at) VALUES(?,'user','QuuxOwner',0)", (_SELF,))
    _listed(conn, started=200)
    yield conn
    conn.close()


def _run_check(db_path: Path, profiles: tuple[MentionProfile, ...] = _PROFILES) -> None:
    async def check() -> None:
        writer = await SQLiteWriter.open(db_path)
        try:
            await MentionIndexer(writer, db_path, profiles).run(asyncio.Event())
        finally:
            await writer.aclose()

    asyncio.run(check())


def _say(conn: sqlite3.Connection, message_id: int, text: str, *, out: int = 0, reply: int | None = None) -> None:
    _message(conn, message_id, out=out, reply=reply)
    conn.execute("UPDATE messages SET text=? WHERE dialog_id=? AND message_id=?", (text, _CHAT, message_id))
    conn.commit()


def _profile(profile_id: str, *exact: str, exclude: tuple[int, ...] = ()) -> MentionProfile:
    return MentionProfile(profile_id, signals=(MentionSignal("nick", exact=exact),), exclude=exclude)


def _from(conn: sqlite3.Connection, message_id: int, sender_id: int, kind: str | None = None) -> None:
    conn.execute("UPDATE messages SET sender_id=? WHERE dialog_id=? AND message_id=?", (sender_id, _CHAT, message_id))
    if kind is not None:
        conn.execute("INSERT OR REPLACE INTO entities(id,type,updated_at) VALUES(?,?,0)", (sender_id, kind))
    conn.commit()


_NEWS, _AUTHOR = -1009876543210, 4242
_FORWARDS = (
    MentionProfile(
        "owner",
        signals=(
            MentionSignal("reposts", exact=("zorblax",), forwards=(_NEWS,)),
            MentionSignal("quotes", forwards=(_AUTHOR,)),
        ),
    ),
)


class _Delivery(TypedDict, total=False):
    out: bool
    text: str
    edited: bool


def _forwarding(conn: sqlite3.Connection) -> EventHandlerManager:
    """A chat with full history, where delivery also stores the account's own messages."""
    _status(conn, "synced", enrolled=True)
    return make_manager(MagicMock(), conn, asyncio.Event())


def _forward(manager: EventHandlerManager, message_id: int, source: int | None, **facts: Unpack[_Delivery]) -> None:
    """Deliver a message, or its edit with ``edited=True``, forwarded from ``source``."""
    edited = datetime(2024, 1, 2, tzinfo=UTC) if facts.get("edited") else None
    message = build_mock_message(message_id, text=facts.get("text", "word"), edit_date=edited)
    message.out = facts.get("out", False)
    peer = None if source is None else PeerChannel(-source - 10**12) if source < 0 else PeerUser(source)
    message.fwd_from = None if peer is None else MessageFwdHeader(date=datetime(2024, 1, 1, tzinfo=UTC), from_id=peer)
    if edited:
        asyncio.run(manager.on_message_edited(make_message_edited_event(_CHAT, message)))
    else:
        asyncio.run(manager.on_new_message(make_new_message_event(_CHAT, message)))


def _findings_of(conn: sqlite3.Connection) -> set[tuple[int, str, str]]:
    return set(conn.execute("SELECT message_id,signal,term FROM message_mentions").fetchall())


def _found(conn: sqlite3.Connection) -> set[tuple[int, str, str]]:
    return set(conn.execute("SELECT message_id,profile_id,kind FROM message_mentions").fetchall())


def _queued(conn: sqlite3.Connection) -> set[int]:
    return _ids(conn, "mention_checks")


def _list(conn: sqlite3.Connection, profiles: tuple[MentionProfile, ...] = _PROFILES, **request: object) -> dict:
    server = make_server(conn)
    server._policy = dataclasses.replace(server._policy, mention_profiles=profiles, context_messages=1)
    server.self_id = _SELF
    return asyncio.run(server._dispatch({"method": "list_mentions", **_WEEK, **request}))


def _shown(response: dict) -> dict[int, dict[str, str]]:
    return {
        item["message"]["message_id"]: {found["id"]: found["kind"] for found in item["profiles"]}
        for item in response["data"]["mentions"]
    }


def _matched(text: str, entities: tuple[tuple[str, str], ...] = (), username: str | None = "QuuxOwner") -> list:
    matcher = MentionMatcher(MentionVocabulary(_PROFILES, _SELF, username))
    return sorted((found.signal, found.kind.value, found.term) for found in matcher.match(text, entities))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ZORBLAX!", [("nick", "exact", "zorblax")]),
        ("ｚｏｒｂｌａｘ", [("nick", "exact", "zorblax")]),
        ("пишет ИВАН ПЕТРОВ.", [("nick", "exact", "Иван Петров")]),
        ("see https://x.test/zorblax/now", [("nick", "exact", "zorblax")]),
        ("https://github.com/zorblax/x", [("github", "exact", "github.com/zorblax")]),
        ("hi @quuxowner", [("telegram", "exact", "@QuuxOwner")]),
        ("https://t.me/quuxowner/5", [("telegram", "exact", "t.me/QuuxOwner")]),
        ("quuxowner, hi", []),
        ("https://sub.example.com/a", [("site", "exact", "example.com")]),
        ("notexample.com", []),
        ("zorblaxian azorblax @quuxowner_bot", []),
        (
            "zorblax, @quuxowner and github.com/zorblax",
            [
                ("github", "exact", "github.com/zorblax"),
                ("nick", "exact", "zorblax"),
                ("telegram", "exact", "@QuuxOwner"),
            ],
        ),
        ("zorblax zorblax", [("nick", "exact", "zorblax")]),
        ("Ivan and zorblax", [("nick", "exact", "zorblax")]),
        ("Ivan and the rocket", [("first name", "possible", "Ivan"), ("name", "possible", "rocket")]),
    ],
)
def test_matcher_gives_each_place_to_one_signal(text: str, expected: list) -> None:
    assert _matched(text) == expected


def test_matcher_reads_hidden_links_and_the_current_account() -> None:
    assert _matched("him", (("mention_name", str(_SELF)),)) == [("telegram", "exact", str(_SELF))]
    assert _matched("here", (("text_url", "https://Example.com/a"),)) == [("site", "exact", "example.com")]
    assert _matched("@quuxowner", username="newname") == []
    assert _matched("@newname", username="newname") == [("telegram", "exact", "@newname")]
    assert _matched("@quuxowner", username=None) == []


def test_delivered_and_edited_messages_are_checked(db: sqlite3.Connection, db_path: Path) -> None:
    manager = make_manager(MagicMock(), db, asyncio.Event())
    asyncio.run(_deliver(manager, 10, text="zorblax and example.com"))
    asyncio.run(_deliver(manager, 11, text="nothing"))
    asyncio.run(_deliver(manager, 12, text="zorblax", out=True))
    asyncio.run(manager.on_new_message(make_new_message_event(42, build_mock_message(1, text="zorblax"), True)))
    _run_check(db_path)

    assert _found(db) == {(10, "owner", "exact"), (10, "startup", "exact")}
    assert _queued(db) == set()

    def edit(message_id: int, text: str, **entities: object) -> None:
        message = build_mock_message(message_id, text=text, edit_date=datetime(2024, 1, 2, tzinfo=UTC))
        message.out = False
        message.entities = entities.get("entities")
        asyncio.run(manager.on_message_edited(make_message_edited_event(_CHAT, message)))
        _run_check(db_path)

    edit(11, "now zorblax")
    edit(10, "gone")
    assert _found(db) == {(11, "owner", "exact")}
    edit(10, "gone", entities=[MessageEntityMentionName(0, 4, _SELF)])
    assert _found(db) == {(10, "owner", "exact"), (11, "owner", "exact")}
    edit(10, "gone", entities=[MessageEntityTextUrl(0, 4, "https://other.test")])
    assert _found(db) == {(11, "owner", "exact")}


def test_message_changed_during_the_check_stays_queued(db: sqlite3.Connection, db_path: Path) -> None:
    _run_check(db_path)
    _say(db, 10, "zorblax")
    matcher = MentionMatcher(MentionVocabulary(_PROFILES, _SELF, "QuuxOwner"))
    matches = match_queued(db, matcher)
    db.execute("UPDATE messages SET text='other' WHERE message_id=10")
    db.commit()

    assert publish_matches(db, matches, found_at=1) == (0, 0)
    assert _queued(db) == {10}
    assert _found(db) == set()


def test_changed_profiles_check_the_history_again(db: sqlite3.Connection, db_path: Path) -> None:
    _say(db, 10, "zorblax on example.com")
    _say(db, 11, "a widget")
    _run_check(db_path)

    _run_check(db_path, (_profile("owner", "widget"),))

    assert _found(db) == {(11, "owner", "exact")}


def test_history_fill_continues_after_a_restart(
    db: sqlite3.Connection, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for message_id in (10, 11, 12):
        _say(db, message_id, "zorblax")
    db.execute("DELETE FROM mention_checks")
    db.commit()
    monkeypatch.setattr(mention_index, "_FILL_CHUNK", 2)
    vocabulary = MentionVocabulary(_PROFILES, _SELF, "QuuxOwner")
    mention_index.adopt_vocabulary(db, vocabulary)
    assert mention_index.enqueue_history_chunk(db)
    assert mention_checks_unfinished(db, _PROFILES)

    _run_check(db_path)

    assert {message_id for message_id, _, _ in _found(db)} == {10, 11, 12}
    assert not mention_checks_unfinished(db, _PROFILES)


def test_exact_mention_keeps_its_chain_and_neighbours_and_nothing_goes_unchecked(
    db: sqlite3.Connection, db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _say(db, 1, "root")
    for message_id in range(2, 20):
        _say(db, message_id, "word")
    _say(db, 20, "zorblax", reply=1)
    for message_id in range(21, 27):
        _say(db, message_id, "word")
    _say(db, 27, "answer", reply=20)
    _say(db, 40, "rocket")
    for message_id in range(28, 40):
        _say(db, message_id, "word")
    scheduling = load_config(_config(db_path.parent, "")).scheduling
    stall = _PruneStall()
    _listed(db, started=int(time.time()) - 60)  # deletion needs a listing of the last day

    with caplog.at_level(logging.INFO):
        _prune_expired_messages(db, scheduling=scheduling, profiles=_PROFILES, stall=stall)
        assert len(_ids(db)) == 40
        _run_check(db_path)
        _prune_expired_messages(db, scheduling=scheduling, profiles=_PROFILES, stall=stall)

    assert _ids(db) == {1, 2, 3, 4, 5, 6, *range(15, 26)}
    assert _found(db) == {(20, "owner", "exact")}
    assert "zorblax" not in caplog.text


def _config(directory: Path, profiles: str | None) -> Path:
    path = directory / "config.toml"
    mentions = "" if not profiles else '\n[mentions]\nprofiles_file = "mentions.toml"\n'
    path.write_text(
        f'[state]\ndir = "{directory}"\n[telegram_rpc]\ntransport_contract_version = 1\n{mentions}', encoding="utf-8"
    )
    if profiles:
        (directory / "mentions.toml").write_text(profiles, encoding="utf-8")
    return path


def test_profiles_file_is_loaded(tmp_path: Path) -> None:
    text = (
        '[[profile]]\nid="owner"\ntitle="Me"\nexclude=[-1001234567890, 777]\n'
        '[[profile.signal]]\nname="telegram"\naccount=true\n'
        '[[profile.signal]]\nname="nick"\nexact=["zorblax"]\nambiguous=["Ivan"]\n'
    )

    signals = (MentionSignal("telegram", account=True), MentionSignal("nick", False, ("zorblax",), ("Ivan",)))
    assert load_config(_config(tmp_path, text)).mentions.profiles == (
        MentionProfile("owner", "Me", signals, (-1001234567890, 777)),
    )
    assert load_config(_config(tmp_path, "")).mentions.profiles == ()


def test_deploy_example_profiles_load(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "deploy" / "mentions.example.toml"

    profiles = load_config(_config(tmp_path, example.read_text(encoding="utf-8"))).mentions.profiles

    assert [profile.id for profile in profiles] == ["owner", "startup"]


_A = '[[profile]]\nid="a"\n'
_S = '[[profile.signal]]\nname="s"\n'


@pytest.mark.parametrize(
    ("profiles", "field"),
    [
        ('[[profile]]\nid="Bad zorblax"\n' + _S + 'exact=["a"]', "profile #1.id"),
        (_A + _S + 'exact=["zorblax"]\n' + _A + _S + 'exact=["b"]', "profile #2.id"),
        (_A + 'exclude=["zorblax"]\n' + _S + 'exact=["a"]', "profile #1.exclude"),
        (_A + 'exact=["zorblax"]', "profile #1"),
        (_A, "profile #1.signal"),
        (_A + '[[profile.signal]]\nexact=["zorblax"]', "profile #1.signal #1.name"),
        (_A + _S, "profile #1.signal #1"),
        (_A + _S + 'exact=["zorblax", 1]', "profile #1.signal #1.exact"),
        (_A + _S + 'exact=["a"]\n' + _S + 'exact=["b"]', "profile #1.signal #2.name"),
        (_A + _S + 'forwards=["zorblax"]', "profile #1.signal #1.forwards"),
        (_A + _S + "forwards=[7, 7]", "profile #1.signal #1.forwards"),
        (
            _A + _S + 'forwards=[7]\n[[profile.signal]]\nname="t"\nforwards=[7]',
            "profile #1.signal #2.forwards",
        ),
        (
            _A + _S + 'exact=["zorblax"]\n[[profile.signal]]\nname="t"\nambiguous=["ZORBLAX"]',
            "profile #1.signal #2.ambiguous",
        ),
        (
            _A + _S + 'account=true\n[[profile]]\nid="b"\n' + _S + "account=true",
            "profile #2.signal #1.account",
        ),
        ("[[profile]\nzorblax", "Invalid TOML"),
    ],
)
def test_invalid_profiles_name_the_field_and_no_value(tmp_path: Path, profiles: str, field: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_config(_config(tmp_path, profiles))

    assert field in str(error.value)
    assert "mentions.toml" in str(error.value)
    assert "zorblax" not in str(error.value).lower()


def test_missing_profiles_file_is_a_startup_error(tmp_path: Path) -> None:
    path = _config(tmp_path, "[[profile]]")
    (tmp_path / "mentions.toml").unlink()

    with pytest.raises(ConfigError, match=r"mentions\.profiles_file .*mentions\.toml"):
        load_config(path)


def test_list_filters_by_kind_profile_dialog_and_pages(db: sqlite3.Connection, db_path: Path) -> None:
    _say(db, 10, "zorblax and github.com/zorblax on example.com")
    _say(db, 11, "Ivan")
    _say(db, 12, "zorblax")
    _run_check(db_path)

    response = _list(db)
    assert _shown(response) == {
        12: {"owner": "exact"},
        11: {"owner": "possible"},
        10: {"owner": "exact", "startup": "exact"},
    }
    assert response["data"]["mentions"][2]["profiles"] == [
        {
            "id": "owner",
            "kind": "exact",
            "signals": [{"name": "github", "term": "github.com/zorblax"}, {"name": "nick", "term": "zorblax"}],
        },
        {"id": "startup", "kind": "exact", "signals": [{"name": "site", "term": "example.com"}]},
    ]
    assert response["data"]["profiles"] == [
        {"id": "owner", "title": "Me", "signals": ["github", "telegram", "nick", "first name"]},
        {"id": "startup", "title": "Rocket", "signals": ["site", "name"]},
    ]
    assert response["data"]["coverage"] == {"direct_chats_searched": False}
    assert "bots_left_out" not in response["data"]
    assert set(_shown(_list(db, kind="exact"))) == {10, 12}
    assert _shown(_list(db, kind="possible")) == {11: {"owner": "possible"}}
    assert _shown(_list(db, profile="startup")) == {10: {"startup": "exact"}}
    assert _shown(_list(db, signal="github")) == {10: {"owner": "exact"}}
    assert _shown(_list(db, dialog_id=-100999)) == {}
    assert _shown(_list(db, since_utc="2024-01-01T00:00:11Z")).keys() == {11, 12}

    first = _list(db, kind="exact", limit=1)
    assert _shown(first).keys() == {12}
    navigation = first["data"]["next_navigation"]
    second = _list(db, limit=1, navigation=navigation)
    assert _shown(second).keys() == {10}
    assert second["data"]["next_navigation"] is None
    for changed in ({"kind": "all"}, {"signal": "nick"}, {"include_bots": True}, {"without_me": True}):
        assert _list(db, _PROFILES, navigation=navigation, **changed)["error"] == "invalid_navigation"

    unknown = _list(db, profile="nobody")
    assert (unknown["error"], unknown["message"]) == ("unknown_profile", "unknown profile; available: owner, startup")
    unknown = _list(db, profile="startup", signal="nick")
    assert (unknown["error"], unknown["message"]) == ("unknown_signal", "unknown signal; available: site, name")


def test_bots_are_left_out_and_pages_stay_full(db: sqlite3.Connection, db_path: Path) -> None:
    for message_id, sender, kind in ((10, 501, "user"), (11, 502, None), (12, 503, "bot"), (13, 504, "bot")):
        _say(db, message_id, "zorblax")
        _from(db, message_id, sender, kind)
    _run_check(db_path)

    first = _list(db, limit=1)
    assert _shown(first).keys() == {11}
    assert first["data"]["bots_left_out"] is True
    assert first["data"]["mentions"][0]["sender_is_bot"] is None
    assert _shown(_list(db, limit=1, navigation=first["data"]["next_navigation"])).keys() == {10}
    shown = _list(db, include_bots=True)
    assert [item["sender_is_bot"] for item in shown["data"]["mentions"]] == [True, True, None, False]
    assert "bots_left_out" not in shown["data"]


def test_without_me_leaves_out_the_accounts_conversations(db: sqlite3.Connection, db_path: Path) -> None:
    for message_id in (10, 13, 14, 16):
        _say(db, message_id, "zorblax")
    _say(db, 11, "word")
    _say(db, 12, "my own words", out=1)
    _say(db, 15, "word")
    _run_check(db_path)

    took_part = {
        item["message"]["message_id"]: item["account_took_part_nearby"] for item in _list(db)["data"]["mentions"]
    }
    assert took_part == {10: False, 13: True, 14: False, 16: False}
    first = _list(db, without_me=True, limit=2)
    assert _shown(first).keys() == {16, 14}
    second = _list(db, limit=2, navigation=first["data"]["next_navigation"])
    assert _shown(second).keys() == {10}


@pytest.mark.parametrize(("exclude", "excluded"), [((_CHAT,), {10, 11}), ((-1007,), {11}), ((501,), {10})])
def test_excluded_dialog_or_sender_is_no_finding_of_that_profile(
    db: sqlite3.Connection, db_path: Path, exclude: tuple[int, ...], excluded: set[int]
) -> None:
    _say(db, 10, "zorblax on example.com")
    _from(db, 10, 501)
    _say(db, 11, "zorblax on example.com")
    _from(db, 11, -1007)  # a channel post that Telegram copied into its discussion group
    _run_check(db_path)
    every = {(message_id, profile, "exact") for message_id in (10, 11) for profile in ("owner", "startup")}
    assert _found(db) == every

    _run_check(db_path, (dataclasses.replace(_OWNER, exclude=exclude), _PRODUCT))

    assert _found(db) == every - {(message_id, "owner", "exact") for message_id in excluded}


def test_a_sender_that_changes_is_checked_again(db: sqlite3.Connection, db_path: Path) -> None:
    profiles = (_profile("owner", "zorblax", exclude=(501,)),)
    _say(db, 10, "zorblax")
    _run_check(db_path, profiles)

    db.execute(
        "INSERT OR REPLACE INTO messages(dialog_id,message_id,sent_at,text,sender_id) "
        "SELECT dialog_id,message_id,sent_at,text,501 FROM messages WHERE dialog_id=? AND message_id=10",
        (_CHAT,),
    )
    db.commit()
    _run_check(db_path, profiles)

    assert _found(db) == set()


def test_forwards_from_listed_sources_are_found(db: sqlite3.Connection, db_path: Path) -> None:
    manager = _forwarding(db)
    _forward(manager, 10, _NEWS)
    _forward(manager, 11, _AUTHOR, out=True)
    _forward(manager, 12, _NEWS, out=True, text="zorblax")
    _forward(manager, 13, None, out=True, text="zorblax")
    _forward(manager, 14, 555)
    _forward(manager, 15, _NEWS, text="zorblax")
    _forward(manager, 16, _AUTHOR, text="zorblax")
    assert 13 not in _queued(db)
    _run_check(db_path, _FORWARDS)

    assert _findings_of(db) == {
        (10, "reposts", str(_NEWS)),
        (11, "quotes", str(_AUTHOR)),
        (12, "reposts", str(_NEWS)),
        (15, "reposts", "zorblax"),
        (16, "reposts", "zorblax"),
        (16, "quotes", str(_AUTHOR)),
    }
    shown = {item["message"]["message_id"]: item for item in _list(db, _FORWARDS)["data"]["mentions"]}
    assert shown[11]["message"]["out"] and shown[11]["account_took_part_nearby"]
    assert _shown(_list(db, _FORWARDS, signal="quotes")).keys() == {11, 16}
    assert not {11, 12} & _shown(_list(db, _FORWARDS, without_me=True)).keys()


def test_a_channel_copy_and_a_direct_chat_are_no_forward_finding(db: sqlite3.Connection, db_path: Path) -> None:
    manager = _forwarding(db)
    _forward(manager, 10, _NEWS)
    _from(db, 10, _NEWS)  # the automatic copy in the channel's discussion group
    db.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(42,1,1,'word')")
    db.execute("INSERT INTO message_forwards(dialog_id,message_id,fwd_from_peer_id) VALUES(42,1,?)", (_NEWS,))
    db.commit()
    assert _queued(db) == {10}

    _run_check(db_path, (dataclasses.replace(_FORWARDS[0], exclude=(_NEWS,)),))

    assert _found(db) == set()


@pytest.mark.parametrize("out", [False, True])
def test_a_resave_queues_only_a_changed_forward_source(db: sqlite3.Connection, db_path: Path, out: bool) -> None:
    manager = _forwarding(db)
    _forward(manager, 10, None, out=out)
    _run_check(db_path, _FORWARDS)

    for source, expected in ((_NEWS, {(10, "reposts", str(_NEWS))}), (_AUTHOR, {(10, "quotes", str(_AUTHOR))})):
        _forward(manager, 10, source, out=out, edited=True)
        assert _queued(db) == {10}
        _run_check(db_path, _FORWARDS)
        assert _findings_of(db) == expected
        _forward(manager, 10, source, out=out, edited=True)
        assert _queued(db) == set()

    _forward(manager, 10, None, out=out, edited=True)
    assert _queued(db) == {10}
    _run_check(db_path, _FORWARDS)
    assert _found(db) == set()


def test_expiry_of_a_forwarded_message_leaves_no_queue_row(db: sqlite3.Connection, db_path: Path) -> None:
    for message_id in range(10, 14):
        _say(db, message_id, "word")
    db.execute("INSERT INTO message_forwards(dialog_id,message_id,fwd_from_peer_id) VALUES(?,10,555)", (_CHAT,))
    db.commit()
    _run_check(db_path, _FORWARDS)
    _listed(db, started=int(time.time()) - 60)
    scheduling = load_config(_config(db_path.parent, "")).scheduling

    _prune_expired_messages(db, scheduling=scheduling, profiles=_FORWARDS, stall=_PruneStall())

    assert 10 not in _ids(db)
    assert _queued(db) == set()


def test_migration_121_checks_stored_forwards_before_anything_is_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sync.db"
    monkeypatch.setattr("mcp_telegram.sync_db._CURRENT_SCHEMA_VERSION", 120)
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text,\"out\") VALUES(-5,1,1,'word',1)")
        conn.execute("INSERT INTO message_forwards(dialog_id,message_id,fwd_from_peer_id) VALUES(-5,1,?)", (_AUTHOR,))
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text,\"out\") VALUES(-5,2,1,'zorblax',1)")
        conn.execute("DELETE FROM mention_checks")
        conn.execute("INSERT INTO message_mentions VALUES(-5,9,'owner','reposts','exact','zorblax',1)")
        conn.execute("INSERT INTO mention_state VALUES(1,'matcher version 2',NULL,NULL)")
    monkeypatch.undo()
    ensure_sync_schema(path)

    with closing(sqlite3.connect(path)) as conn:
        assert mention_checks_unfinished(conn, _FORWARDS)
    _run_check(path, _FORWARDS)

    with closing(sqlite3.connect(path)) as conn:
        assert (1, "quotes", str(_AUTHOR)) in _findings_of(conn)
        assert 2 not in {message_id for message_id, _, _ in _findings_of(conn)}
        assert not mention_checks_unfinished(conn, _FORWARDS)


def test_unchecked_messages_are_reported(db: sqlite3.Connection, db_path: Path) -> None:
    _run_check(db_path)
    _say(db, 10, "zorblax")

    assert _list(db)["data"]["coverage"] == {"direct_chats_searched": False, "unchecked_messages": 1}


@pytest.mark.parametrize(
    ("ambiguous", "evidence", "visible"),
    [
        ("the rocket", ("example.com", 0), True),
        ("the rocket", ("my own words", 1), False),
        ("the rocket", ("zorblax", 0), False),
        ("Ivan", ("zorblax", 0), True),
        ("Ivan", ("my own words", 1), True),
        ("Ivan", ("example.com", 0), False),
    ],
)
def test_possible_needs_strong_evidence_of_the_same_profile(
    db: sqlite3.Connection, db_path: Path, ambiguous: str, evidence: tuple[str, int], visible: bool
) -> None:
    _say(db, 10, ambiguous)
    _run_check(db_path)
    assert _shown(_list(db, kind="possible")) == {}

    _say(db, 11, evidence[0], out=evidence[1])
    _run_check(db_path)

    shown = _shown(_list(db, kind="possible"))
    assert (10 in shown) is visible
    assert shown.keys() <= protected_message_ids(db, _CHAT, context=1)


def test_possible_ends_where_the_context_ends(db: sqlite3.Connection, db_path: Path) -> None:
    _say(db, 10, "the rocket")
    _say(db, 11, "word")
    _say(db, 12, "the rocket")
    _say(db, 13, "example.com")
    _run_check(db_path)

    assert _shown(_list(db, kind="possible")).keys() == {12}
    assert _list(db, kind="possible")["data"]["mentions"][0]["message"]["sent_at"] == _POST_TIME + 12


def test_migration_119_queues_the_stored_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sync.db"
    monkeypatch.setattr("mcp_telegram.sync_db._CURRENT_SCHEMA_VERSION", 118)
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(-5,1,1,'zorblax')")
    monkeypatch.undo()
    ensure_sync_schema(path)

    _run_check(path)

    with closing(sqlite3.connect(path)) as conn:
        assert _found(conn) == {(1, "owner", "exact")}


def test_migration_120_restores_the_findings_before_anything_is_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sync.db"
    monkeypatch.setattr("mcp_telegram.sync_db._CURRENT_SCHEMA_VERSION", 119)
    ensure_sync_schema(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE dialog_directory_state SET account_id=? WHERE singleton=1", (_SELF,))
        conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,text) VALUES(-5,1,1,'zorblax')")
        conn.execute("DELETE FROM mention_checks")
        conn.execute("INSERT INTO message_mentions VALUES(-5,1,'owner','exact','zorblax',1)")
        fingerprint = MentionVocabulary(_PROFILES, _SELF, None).fingerprint
        conn.execute("INSERT INTO mention_state VALUES(1,?,NULL,NULL)", (fingerprint,))
        assert not mention_checks_unfinished(conn, _PROFILES)
    monkeypatch.undo()
    ensure_sync_schema(path)

    with closing(sqlite3.connect(path)) as conn:
        assert mention_checks_unfinished(conn, _PROFILES)
    _run_check(path)

    with closing(sqlite3.connect(path)) as conn:
        assert _found(conn) == {(1, "owner", "exact")}
        assert conn.execute("SELECT signal FROM message_mentions").fetchall() == [("nick",)]
        assert not mention_checks_unfinished(conn, _PROFILES)
