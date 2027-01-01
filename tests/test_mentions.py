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
from unittest.mock import MagicMock

import pytest
from telethon.tl.types import MessageEntityMentionName, MessageEntityTextUrl

from helpers import build_mock_message
from mcp_telegram import mention_index
from mcp_telegram.config import ConfigError, load_config
from mcp_telegram.daemon import _prune_expired_messages, _PruneStall
from mcp_telegram.mention_index import MentionIndexer, match_queued, mention_checks_unfinished, publish_matches
from mcp_telegram.mention_matcher import (
    Mention,
    MentionKind,
    MentionMatcher,
    MentionProfile,
    MentionVocabulary,
)
from mcp_telegram.message_protection import protected_message_ids
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from test_daemon_api_read_state import make_server
from test_event_handlers import make_manager, make_message_edited_event, make_new_message_event
from test_message_retention import _CHAT, _POST_TIME, _SELF, _deliver, _ids, _listed, _message

_OWNER = MentionProfile("owner", "Me", account=True, exact=("zorblax", "Иван Петров"), ambiguous=("Ivan",))
_PRODUCT = MentionProfile("startup", "Rocket", exact=("example.com",), ambiguous=("rocket",))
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


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("ZORBLAX!", "zorblax"),
        ("ｚｏｒｂｌａｘ", "zorblax"),
        ("пишет ИВАН ПЕТРОВ.", "Иван Петров"),
        ("see https://x.test/zorblax/now", "zorblax"),
        ("hi @quuxowner", "QuuxOwner"),
        ("quuxowner, hi", "QuuxOwner"),
        ("zorblaxian", None),
        ("azorblax", None),
        ("quuxowner_bot", None),
    ],
)
def test_matcher_compares_whole_words(text: str, term: str | None) -> None:
    matcher = MentionMatcher(MentionVocabulary((_OWNER,), _SELF, "QuuxOwner"))

    expected = () if term is None else (Mention("owner", MentionKind.EXACT, term),)
    assert matcher.match(text, ()) == expected


def test_matcher_reads_hidden_links_and_account_ids_and_gives_one_finding_per_profile() -> None:
    matcher = MentionMatcher(MentionVocabulary(_PROFILES, _SELF, None))

    assert matcher.match("him", (("mention_name", str(_SELF)),)) == (Mention("owner", MentionKind.EXACT, str(_SELF)),)
    assert matcher.match("here", (("text_url", "https://Example.com/a"),)) == (
        Mention("startup", MentionKind.EXACT, "example.com"),
    )
    assert matcher.match("Ivan, zorblax and the rocket", ()) == (
        Mention("owner", MentionKind.EXACT, "zorblax"),
        Mention("startup", MentionKind.POSSIBLE, "rocket"),
    )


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

    _run_check(db_path, (MentionProfile("owner", exact=("widget",)),))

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
    text = '[[profile]]\nid="owner"\ntitle="Me"\naccount=true\nexact=["zorblax"]\nambiguous=["Ivan"]\n'

    assert load_config(_config(tmp_path, text)).mentions.profiles == (
        MentionProfile("owner", "Me", True, ("zorblax",), ("Ivan",)),
    )
    assert load_config(_config(tmp_path, "")).mentions.profiles == ()


def test_deploy_example_profiles_load(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "deploy" / "mentions.example.toml"

    profiles = load_config(_config(tmp_path, example.read_text(encoding="utf-8"))).mentions.profiles

    assert [profile.id for profile in profiles] == ["owner", "startup"]


@pytest.mark.parametrize(
    ("profiles", "field"),
    [
        ('[[profile]]\nid="Bad zorblax"\nexact=["a"]', "profile #1.id"),
        ('[[profile]]\nid="a"\nexact=["zorblax"]\n[[profile]]\nid="a"\nexact=["b"]', "profile #2.id"),
        ('[[profile]]\nid="a"\naccount=true\n[[profile]]\nid="b"\naccount=true', "profile #2.account"),
        ('[[profile]]\nid="a"\nexact=["zorblax", 1]', "profile #1.exact"),
        ('[[profile]]\nid="a"', "profile #1"),
        ("[[profile]\nzorblax", "Invalid TOML"),
    ],
)
def test_invalid_profiles_name_the_field_and_no_value(tmp_path: Path, profiles: str, field: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_config(_config(tmp_path, profiles))

    assert field in str(error.value)
    assert "mentions.toml" in str(error.value)
    assert "zorblax" not in str(error.value)


def test_missing_profiles_file_is_a_startup_error(tmp_path: Path) -> None:
    path = _config(tmp_path, "[[profile]]")
    (tmp_path / "mentions.toml").unlink()

    with pytest.raises(ConfigError, match=r"mentions\.profiles_file .*mentions\.toml"):
        load_config(path)


def test_list_filters_by_kind_profile_dialog_and_pages(db: sqlite3.Connection, db_path: Path) -> None:
    _say(db, 10, "zorblax on example.com")
    _say(db, 11, "Ivan")
    _say(db, 12, "zorblax")
    _run_check(db_path)

    response = _list(db)
    assert _shown(response) == {12: {"owner": "exact"}, 10: {"owner": "exact", "startup": "exact"}}
    assert response["data"]["profiles"] == [{"id": "owner", "title": "Me"}, {"id": "startup", "title": "Rocket"}]
    assert response["data"]["coverage"] == {"direct_chats_searched": False}
    assert _shown(_list(db, kind="possible")) == {11: {"owner": "possible"}}
    assert set(_shown(_list(db, kind="all"))) == {10, 11, 12}
    assert _shown(_list(db, profile="startup")) == {10: {"startup": "exact"}}
    assert _shown(_list(db, dialog_id=-100999)) == {}
    assert _shown(_list(db, since_utc="2024-01-01T00:00:11Z")).keys() == {12}

    first = _list(db, limit=1)
    assert _shown(first).keys() == {12}
    second = _list(db, limit=1, navigation=first["data"]["next_navigation"])
    assert _shown(second).keys() == {10}
    assert second["data"]["next_navigation"] is None
    changed = _list(db, kind="all", navigation=first["data"]["next_navigation"])
    assert changed["error"] == "invalid_navigation"

    unknown = _list(db, profile="nobody")
    assert (unknown["error"], unknown["message"]) == ("unknown_profile", "unknown profile; available: owner, startup")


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
