"""Focused raw-source and publication tests for the canonical dialog directory."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from telethon.tl import functions, types  # type: ignore[import-untyped]

from mcp_telegram.auth_scope import TelegramAuthScope
from mcp_telegram.dialog_directory import (
    CanonicalDialogDirectory,
    CanonicalDialogDirectoryDemandAdapter,
    _decode_cursor,
    _eligibility_category,
    _encode_input_peer,
    _mute_until,
    _staged_entity_projection,
    _three_valued_unread,
    apply_active_generation_pin_delta,
    apply_realtime_eligibility,
    clear_realtime_mute,
    record_realtime_pin_fence,
    recover_invalid_generation_in_transaction,
    sync_active_generation_pins_from_publication,
)
from mcp_telegram.dialog_directory_tl import (
    DialogCursor,
    RawDialogFact,
    get_dialogs_request,
    normalize_dialogs_response,
    normalize_pinned_dialogs_response,
)
from mcp_telegram.dialog_identity import capture_identity_baseline, publish_dialog_identity
from mcp_telegram.dialog_identity_contracts import IDENTITY_OMITTED, DialogIdentityObservation
from mcp_telegram.dialog_targeted_metadata import capture_dialog_revision, publish_targeted_dialog
from mcp_telegram.entity_profile.repository import _read_profile_admission_state
from mcp_telegram.flood import TelegramRpcThrottled
from mcp_telegram.image_authorization import ScopeCell, ScopeToken
from mcp_telegram.sqlite_writer import SQLiteWriter
from mcp_telegram.sync_db import _open_sync_db, ensure_sync_schema
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import DurableDemandAdapter, RpcAttemptBudget
from mcp_telegram.telegram_demand_progress import SliceOutcomeKind
from mcp_telegram.telegram_rpc_consumers import DemandKind


class _DirectoryWriter:
    """SQL-unit owner double; real ownership is covered by the file-backed smoke."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        conn = _open_sync_db(self.path)
        try:
            return operation(conn)
        finally:
            conn.close()


def _writer(path: Path) -> SQLiteWriter:
    return cast(SQLiteWriter, _DirectoryWriter(path))


@pytest.mark.asyncio
async def test_directory_owner_publishes_and_notifies_on_loop_thread(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    writer = await SQLiteWriter.open(db_path)
    details: list[tuple[str, int]] = []
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(1, 8)])]),
        db_path,
        asyncio.Event(),
        writer=writer,
        startup_detail_setter=lambda detail: details.append((detail, threading.get_ident())),
    )
    try:
        await directory.bind_account_id(100)
        for _ in range(3):
            await directory.run_slice()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
            assert conn.execute("SELECT name,top_message_id FROM dialogs WHERE dialog_id=1").fetchone() == ("User 1", 8)
            admission = _read_profile_admission_state(conn, 100)
            assert admission["pending_directory_generation"] == 1
            assert admission["completed"] is False
        finally:
            conn.close()
        assert details[-1][0] == "canonical dialog directory: complete"
        assert {thread_id for _detail, thread_id in details} == {threading.get_ident()}
    finally:
        await writer.aclose()


def _dialog(peer_id: int, message_id: int) -> types.Dialog:
    return types.Dialog(
        peer=types.PeerUser(peer_id),
        top_message=message_id,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=0,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(),
    )


def _user_id(dialog: types.Dialog) -> int:
    assert isinstance(dialog.peer, types.PeerUser)
    return dialog.peer.user_id


def _message(dialog: types.Dialog, second: int) -> types.TypeMessage:
    return types.Message(
        id=dialog.top_message,
        peer_id=dialog.peer,
        date=datetime(2026, 1, 1, 0, 0, second, tzinfo=UTC),
        message="",
    )


def _state() -> object:
    return types.updates.State(pts=0, qts=0, date=None, seq=0, unread_count=0)


def _response(
    dialogs: Sequence[types.Dialog], *, terminal: bool = True, users: Sequence[types.TypeUser] | None = None
) -> object:
    response_users: list[types.TypeUser] = []
    if users is not None:
        response_users.extend(users)
    else:
        response_users.extend(
            types.User(id=_user_id(dialog), first_name=f"User {_user_id(dialog)}", access_hash=42) for dialog in dialogs
        )
    messages = [_message(dialog, second) for second, dialog in enumerate(dialogs)]
    if terminal:
        return types.messages.Dialogs(dialogs=list(dialogs), messages=messages, chats=[], users=response_users)
    return types.messages.DialogsSlice(
        count=200, dialogs=list(dialogs), messages=messages, chats=[], users=response_users
    )


def _pinned_response(dialogs: Sequence[types.Dialog] = ()) -> types.messages.PeerDialogs:
    users: list[types.TypeUser] = [
        types.User(id=_user_id(dialog), first_name=f"User {_user_id(dialog)}", access_hash=42) for dialog in dialogs
    ]
    return types.messages.PeerDialogs(
        dialogs=list(dialogs),
        messages=[],
        chats=[],
        users=users,
        state=_state(),  # pyright: ignore[reportArgumentType] - Telethon's generated alias resolves to its module
    )


def _unread_receipt(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(
        conn.execute(
            "SELECT key,value FROM daemon_state WHERE key IN "
            "('dialog_unread_sweep_status','dialog_unread_sweep_completed_at',"
            "'dialog_unread_sweep_observed_count','dialog_unread_sweep_last_visible_count')"
        ).fetchall()
    )


def _stored_unread_receipt(db_path: Path) -> dict[str, str]:
    conn = _open_sync_db(db_path)
    try:
        return _unread_receipt(conn)
    finally:
        conn.close()


async def _run_slices(directory: CanonicalDialogDirectory, count: int) -> None:
    for _ in range(count):
        await directory.run_slice()


def test_raw_request_has_only_the_contract_arguments() -> None:
    request = get_dialogs_request(None)

    assert request.limit == 100
    assert request.exclude_pinned is True
    assert request.folder_id is None
    assert request.hash == 0


def test_slice_continues_and_uses_peer_matched_last_message_cursor() -> None:
    page = normalize_dialogs_response(_response([_dialog(1, 8), _dialog(2, 8)], terminal=False), None)

    assert page.kind == "page"
    assert page.cursor is not None
    assert page.cursor.offset_id == 8
    assert isinstance(page.cursor.offset_peer, types.InputPeerUser)
    assert page.cursor.offset_peer.user_id == 2


def test_terminal_missing_optional_facts_completes_but_slice_stalls() -> None:
    dialog = _dialog(1, 8)
    response = types.messages.DialogsSlice(
        count=1,
        dialogs=[dialog],
        messages=[],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42)],
    )
    stalled = normalize_dialogs_response(response, None)
    assert (stalled.kind, stalled.reason) == ("incomplete", "stalled:missing_safe_cursor")

    valid = normalize_dialogs_response(_response([dialog], terminal=False), None)
    assert valid.cursor is not None
    repeated = normalize_dialogs_response(_response([dialog], terminal=False), valid.cursor)
    assert (repeated.kind, repeated.reason) == ("incomplete", "stalled:non_advancing_cursor")

    terminal = types.messages.Dialogs(dialogs=[dialog], messages=[], chats=[], users=[])
    completed = normalize_dialogs_response(terminal, valid.cursor)
    assert completed.kind == "terminal"
    assert completed.cursor is None
    assert len(completed.facts) == 1


def test_missing_entity_markers_duplicates_and_not_modified_are_explicit_outcomes() -> None:
    dialog = _dialog(1, 8)
    missing_entity = types.messages.DialogsSlice(
        count=1,
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=types.PeerUser(1), date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[],
    )
    assert normalize_dialogs_response(missing_entity, None).kind == "incomplete"

    marker = types.DialogFolder(
        folder=types.Folder(id=2, title="marker"),
        peer=types.PeerUser(1),
        top_message=8,
        unread_muted_peers_count=0,
        unread_unmuted_peers_count=0,
        unread_muted_messages_count=0,
        unread_unmuted_messages_count=0,
    )
    marker_page = types.messages.DialogsSlice(count=1, dialogs=[marker], messages=[], chats=[], users=[])
    assert normalize_dialogs_response(marker_page, None).kind == "incomplete"

    assert normalize_dialogs_response(_response([dialog, _dialog(1, 9)], terminal=False), None).kind == "invalid"
    assert normalize_dialogs_response(types.messages.DialogsNotModified(count=1), None).kind == "not_modified"


def test_pinned_requires_real_peer_dialogs_constructor() -> None:
    dialog = _dialog(1, 8)
    pinned = types.messages.PeerDialogs(
        dialogs=[dialog],
        messages=[],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42)],
        state=_state(),  # pyright: ignore[reportArgumentType] - Telethon's generated alias resolves to its module
    )
    assert normalize_pinned_dialogs_response(pinned).kind == "terminal"
    assert normalize_pinned_dialogs_response(_response([dialog])).kind == "invalid"


def test_min_entity_cannot_fabricate_a_cursor() -> None:
    dialog = _dialog(1, 8)
    response = types.messages.DialogsSlice(
        count=1,
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=types.PeerUser(1), date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=1, first_name="One", min=True, access_hash=42)],
    )
    assert normalize_dialogs_response(response, None).kind == "incomplete"


@pytest.mark.asyncio
async def test_imperfect_slice_advances_and_retains_every_identifiable_row(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    missing = _dialog(1, 7)
    usable = _dialog(2, 8)
    imperfect = types.messages.DialogsSlice(
        count=2,
        dialogs=[missing, usable],
        messages=[types.Message(id=8, peer_id=usable.peer, date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=2, first_name="Two", access_hash=42)],
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), imperfect, _response([])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )

    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT offset_id FROM dialog_directory_state").fetchone() == (8,)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (2,)
    finally:
        conn.close()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT dialog_id,type FROM dialogs ORDER BY dialog_id").fetchall() == [
            (1, None),
            (2, "user"),
        ]
    finally:
        conn.close()


def test_ordinary_commit_rejects_same_generation_changed_cursor(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient([])
    assert client._scope.publish(TelegramAuthScope(1, 99, 2, 99))
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    conn = _open_sync_db(db_path)
    try:
        directory._bind_account(conn, 99)
        with write_transaction(conn):
            directory._start_generation(conn, 1)
            conn.execute(
                "UPDATE dialog_directory_state SET pinned_main_status='complete',pinned_archive_status='complete' "
                "WHERE singleton=1"
            )
        captured = directory._load_state(conn)
        assert captured.ordinary_status == "pending"
        conn.execute(
            "UPDATE dialog_directory_state SET offset_date=?,offset_id=99,offset_peer=? WHERE singleton=1",
            (
                datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
                _encode_input_peer(DialogCursor(datetime(2026, 1, 1, tzinfo=UTC), 99, types.InputPeerSelf())),
            ),
        )
        conn.commit()
        page = normalize_dialogs_response(_response([_dialog(777, 7)]), captured.cursor)

        scope = client.capture_image_scope()
        assert scope is not None
        detail, successor = directory._commit_ordinary_response(conn, captured, 99, page, scope)

        assert detail is None and successor is None
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (0,)
        assert conn.execute("SELECT offset_id FROM dialog_directory_state").fetchone() == (99,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_traversal_never_mutates_current_drafts(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO draft_current(account_id,dialog_id,state,text,composition_complete,source_kind,"
            "source_observed_at,observation_started_at,observation_completed_at,projection_revision,normalization_version) "
            "VALUES (100,1,'present','draft body',1,'realtime_present',1,1,1,1,1)"
        )
        conn.commit()
    finally:
        conn.close()
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(1, 8)]), _response([])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(directory, 4)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT state,text,projection_revision FROM draft_current WHERE account_id=100 AND dialog_id=1"
        ).fetchone() == (
            "present",
            "draft body",
            1,
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_wholly_unpageable_slice_stages_then_retries_from_committed_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 1_000)
    unpageable = types.messages.DialogsSlice(
        count=1,
        dialogs=[_dialog(1, 8)],
        messages=[],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42)],
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), unpageable, _response([])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )

    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,ordinary_status,offset_id,retry_at,reason FROM dialog_directory_state"
        ).fetchone() == (
            "incomplete",
            "incomplete",
            0,
            1900,
            "stalled:missing_safe_cursor",
        )
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (1,)
        conn.execute("UPDATE dialog_directory_state SET retry_at=0")
        conn.commit()
    finally:
        conn.close()

    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
        assert conn.execute("SELECT dialog_id,type FROM dialogs").fetchone() == (1, "user")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_pinned_membership_keeps_source_order_when_entities_are_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    pinned = types.messages.PeerDialogs(
        dialogs=[_dialog(2, 8), _dialog(1, 7)],
        messages=[],
        chats=[],
        users=[],
        state=_state(),  # pyright: ignore[reportArgumentType] - Telethon's generated alias resolves to its module
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([pinned, _pinned_response(), _response([])]), db_path, asyncio.Event(), writer=_writer(db_path)
    )

    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
        ).fetchall() == [(2, 0), (1, 1)]
        assert conn.execute("SELECT dialog_id,type FROM dialogs ORDER BY dialog_id").fetchall() == [
            (1, None),
            (2, None),
        ]
    finally:
        conn.close()


def test_cursor_round_trip_keeps_real_self_and_forbidden_peers() -> None:
    cursor = DialogCursor(
        datetime(2026, 1, 1, tzinfo=UTC),
        8,
        types.InputPeerSelf(),
    )
    restored = _decode_cursor(cursor.offset_date.isoformat(), cursor.offset_id, _encode_input_peer(cursor))
    assert restored is not None
    assert isinstance(restored.offset_peer, types.InputPeerSelf)

    dialog = types.Dialog(
        peer=types.PeerChannel(9),
        top_message=8,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=0,
        unread_mentions_count=0,
        unread_reactions_count=0,
        unread_poll_votes_count=0,
        notify_settings=types.PeerNotifySettings(),
    )
    response = types.messages.DialogsSlice(
        count=1,
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=dialog.peer, date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[types.ChannelForbidden(id=9, access_hash=99, title="Forbidden")],
        users=[],
    )
    page = normalize_dialogs_response(response, None)
    assert page.kind == "page"
    assert isinstance(page.cursor.offset_peer if page.cursor else None, types.InputPeerChannel)


class _FakeClient:
    def __init__(self, responses: list[object], *, account_id: int = 100) -> None:
        self.responses = responses
        self.requests: list[object] = []
        self.get_me_calls = 0
        self._scope = ScopeCell()
        assert self._scope.publish(TelegramAuthScope(1, account_id, 2, 99))

    def capture_image_scope(self) -> ScopeToken | None:
        return self._scope.capture()

    def claim_image_scope(self, token: ScopeToken) -> bool:
        return self._scope.claim(token)

    async def __call__(self, request: object) -> object:
        self.requests.append(request)
        return self.responses.pop(0)

    async def get_me(self) -> object:
        self.get_me_calls += 1
        return types.User(id=100, is_self=True)


class _ThrottledClient(_FakeClient):
    async def __call__(self, request: object) -> object:
        del request
        raise TelegramRpcThrottled(30)


class _RealtimePinClient(_FakeClient):
    def __init__(self, responses: list[object], db_path: Path, *, folder_id: int, dialog_id: int) -> None:
        super().__init__(responses)
        self._db_path = db_path
        self._folder_id = folder_id
        self._dialog_id = dialog_id
        self._published = False

    async def __call__(self, request: object) -> object:
        if not self._published and getattr(request, "folder_id", None) == self._folder_id:
            self._published = True
            conn = _open_sync_db(self._db_path)
            try:
                conn.commit()
                with write_transaction(conn):
                    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'user')", (self._dialog_id,))
                    conn.execute(
                        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (?,?,0)",
                        (self._folder_id, self._dialog_id),
                    )
                    sync_active_generation_pins_from_publication(conn, self._folder_id)
                    record_realtime_pin_fence(
                        conn,
                        self._folder_id,
                        {"kind": "rewrite", "dialog_ids": [self._dialog_id]},
                    )
            finally:
                conn.close()
        return await super().__call__(request)


class _RealtimeDeltaPinClient(_FakeClient):
    def __init__(self, responses: list[object], db_path: Path, dialog_id: int) -> None:
        super().__init__(responses)
        self._db_path = db_path
        self._dialog_id = dialog_id
        self._applied = False

    async def __call__(self, request: object) -> object:
        if not self._applied and getattr(request, "folder_id", None) == 0:
            self._applied = True
            conn = _open_sync_db(self._db_path)
            try:
                conn.commit()
                with write_transaction(conn):
                    conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'user')", (self._dialog_id,))
                    apply_active_generation_pin_delta(conn, 0, self._dialog_id, True)
                    record_realtime_pin_fence(
                        conn,
                        0,
                        {"kind": "delta", "dialog_id": self._dialog_id, "pinned": True},
                    )
                    conn.execute(
                        "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (?,?,0)",
                        (0, self._dialog_id),
                    )
            finally:
                conn.close()
        return await super().__call__(request)


@pytest.mark.asyncio
async def test_throttle_reaches_coordinator_policy(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    with pytest.raises(TelegramRpcThrottled):
        await CanonicalDialogDirectory(
            _ThrottledClient([]), db_path, asyncio.Event(), writer=_writer(db_path)
        ).run_slice()


@pytest.mark.asyncio
@pytest.mark.parametrize(("folder_id", "realtime_id"), [(0, 42), (1, 43)])
async def test_realtime_pins_win_over_an_overlapping_pending_pinned_rpc(
    tmp_path: Path, folder_id: int, realtime_id: int
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _RealtimePinClient(
        [_pinned_response([_dialog(1, 8)]), _pinned_response([_dialog(2, 9)]), _response([])],
        db_path,
        folder_id=folder_id,
        dialog_id=realtime_id,
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,retry_at FROM dialog_directory_state").fetchone() == ("complete", None)
        assert conn.execute(
            "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=?",
            (folder_id,),
        ).fetchall() == [(realtime_id, 0)]
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_pins").fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_realtime_pin_delta_replays_onto_fresh_pinned_rpc_result(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    acquired = [_dialog(user_id, 8) for user_id in range(1, 6)]
    client = _RealtimeDeltaPinClient(
        [_pinned_response(acquired), _pinned_response(), _response([])],
        db_path,
        dialog_id=6,
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
        ).fetchall() == [(6, 0), (1, 1), (2, 2), (3, 3), (4, 4), (5, 5)]
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("folder_id", "realtime_id"), [(0, 52), (1, 53)])
async def test_existing_realtime_active_pins_are_replaced_by_unchanged_pinned_rpc(
    tmp_path: Path, folder_id: int, realtime_id: int
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response([_dialog(1, 8)])]), db_path, asyncio.Event(), writer=_writer(db_path)
    )
    await directory.bind_account_id(100)
    conn = _open_sync_db(db_path)
    try:
        conn.commit()
        with write_transaction(conn):
            CanonicalDialogDirectory._start_generation(conn, 1)
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?,'user')", (realtime_id,))
            conn.execute(
                "INSERT INTO dialog_directory_published_pins(folder_id,dialog_id,position) VALUES (?,?,0)",
                (folder_id, realtime_id),
            )
            if folder_id == 1:
                conn.execute("UPDATE dialog_directory_state SET pinned_main_status='complete'")
            sync_active_generation_pins_from_publication(conn, folder_id)
    finally:
        conn.close()

    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT dialog_id,position FROM dialog_directory_pins WHERE generation=1 AND folder_id=?",
            (folder_id,),
        ).fetchall() == [(1, 0)]
    finally:
        conn.close()


def test_realtime_mute_clear_fences_staged_directory_eligibility(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,type,revision) VALUES (1,'user',0)")
        conn.execute("INSERT INTO dialog_directory_facts VALUES (1,'contact',0,1,500,10)")
        conn.execute(
            "INSERT INTO dialog_directory_baseline(generation,dialog_id,baseline_revision,baseline_identity_revision,seen) "
            "VALUES (1,1,0,0,1)"
        )
        conn.execute(
            "INSERT INTO dialog_directory_staging(generation,dialog_id,source,peer_kind,top_message,name,type,archived,pinned,"
            "unread_mentions_count,unread_reactions_count,snapshot_at,identity_complete,identity_source,"
            "eligibility_category,eligibility_archived,eligibility_unread,eligibility_mute_until,eligibility_observed_at) "
            "VALUES (1,1,'ordinary','PeerUser',1,'One','user',0,0,0,0,20,1,'directory','contact',0,1,900,20)"
        )
        conn.commit()
        with write_transaction(conn):
            assert clear_realtime_mute(conn, 1, observed_at=30) == 1
        assert conn.execute("SELECT revision FROM dialogs WHERE dialog_id=1").fetchone() == (1,)
        assert conn.execute(
            "SELECT mute_until,observed_at FROM dialog_directory_facts WHERE dialog_id=1"
        ).fetchone() == (None, 10)
        conn.execute(
            "UPDATE dialog_directory_facts AS current SET mute_until=staged.eligibility_mute_until "
            "FROM dialog_directory_staging AS staged JOIN dialogs AS dialog ON dialog.dialog_id=staged.dialog_id "
            "WHERE staged.generation=1 AND staged.dialog_id=current.dialog_id AND staged.baseline_revision=dialog.revision"
        )
        assert conn.execute("SELECT mute_until FROM dialog_directory_facts WHERE dialog_id=1").fetchone() == (None,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_first_ordinary_page_is_productive_when_every_dialog_was_pinned(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response([_dialog(1, 8)]),
            _pinned_response(),
            _response([_dialog(1, 9)], terminal=False),
            _response([]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,ordinary_status,reason,retry_at,offset_id FROM dialog_directory_state"
        ).fetchone() == (
            "in_progress",
            "pending",
            None,
            None,
            9,
        )
    finally:
        conn.close()
    await directory.run_slice()


@pytest.mark.asyncio
async def test_directory_identity_loses_equal_time_race_but_presence_publishes(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,name,type,created,snapshot_at) VALUES (1,'Realtime','user',123456789,1)"
        )
        conn.commit()
    finally:
        conn.close()

    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        # Equal timestamps still order by identity revision, independently from presence.
        revision = capture_identity_baseline(conn, 1)
        assert publish_dialog_identity(
            conn,
            1,
            DialogIdentityObservation(1, "New realtime fact", "new", "user", True, "realtime", 20),
            revision,
        )
        conn.commit()
    finally:
        conn.close()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT name,created FROM dialogs WHERE dialog_id=1").fetchone() == (
            "New realtime fact",
            123456789,
        )
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_does_not_publish_identity_over_realtime_created_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 20)
    directory = CanonicalDialogDirectory(
        _FakeClient(
            [
                _pinned_response(),
                _pinned_response(),
                _response([_dialog(1, 8)], terminal=False),
                types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[]),
            ]
        ),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        conn.commit()
        with write_transaction(conn):
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (1,'unknown')")
            assert publish_dialog_identity(
                conn,
                1,
                DialogIdentityObservation(1, "Realtime", "live", "user", True, "realtime", 20),
                0,
            )
    finally:
        conn.close()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT name,username,type,identity_revision FROM dialogs WHERE dialog_id=1"
        ).fetchone() == ("Realtime", "live", "user", 1)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_cursor_and_page_commit_together_and_absence_waits_for_eof(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (9,'Existing','user',1)")
        conn.commit()
    finally:
        conn.close()

    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=9").fetchone() is None
        assert conn.execute("SELECT offset_id FROM dialog_directory_state").fetchone() == (8,)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (1,)
        # A realtime presence update after the baseline cannot be hidden at EOF.
        conn.execute("UPDATE dialogs SET last_message_at=2 WHERE dialog_id=9")
        conn.commit()
    finally:
        conn.close()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT last_message_at FROM dialogs WHERE dialog_id=9").fetchone() == (2,)
        assert isinstance(client.requests[0], functions.messages.GetPinnedDialogsRequest)
        assert client.requests[0].folder_id == 0
        assert isinstance(client.requests[1], functions.messages.GetPinnedDialogsRequest)
        assert client.requests[1].folder_id == 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_resume_keeps_pre_rpc_identity_baseline_and_presence_absence_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 20)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (1,'Old','user',1)")
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (9,'Absent','user',1)")
        conn.commit()
    finally:
        conn.close()

    first = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(1, 8)], terminal=False)]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(first, 3)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT baseline_identity_revision FROM dialog_directory_staging WHERE generation=1 AND dialog_id=1"
        ).fetchone() == (0,)
        for dialog_id, name in ((1, "Profile identity"), (9, "Profile only")):
            assert publish_dialog_identity(
                conn,
                dialog_id,
                DialogIdentityObservation(dialog_id, name=name, source="profile", observed_at=30),
                capture_identity_baseline(conn, dialog_id),
            )
        conn.commit()
    finally:
        conn.close()

    resumed = CanonicalDialogDirectory(
        _FakeClient([types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await resumed.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT name,identity_revision FROM dialogs WHERE dialog_id=1").fetchone() == (
            "Profile identity",
            1,
        )
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=9").fetchone() == (
            "not_returned",
        )
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
    finally:
        conn.close()


def _stage_min_user_directory_generation(db_path: Path) -> None:
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id) VALUES (1)")
        assert publish_dialog_identity(
            conn,
            1,
            DialogIdentityObservation(1, "Known Bot", "known_bot", "bot", True, "profile", 1),
            capture_identity_baseline(conn, 1),
        )
        conn.commit()
    finally:
        conn.close()

    directory = CanonicalDialogDirectory(_FakeClient([]), db_path, asyncio.Event(), writer=_writer(db_path))
    conn = _open_sync_db(db_path)
    try:
        directory._bind_account(conn, 99)
        conn.commit()
        with write_transaction(conn):
            directory._start_generation(conn, 1)
            directory._stage_facts(
                conn,
                1,
                (
                    RawDialogFact(
                        1,
                        types.User(id=1, first_name="Partial Name", min=True, access_hash=42),
                        _dialog(1, 8),
                        datetime(2026, 1, 1, tzinfo=UTC),
                    ),
                ),
                folder_id=None,
                account_id=99,
            )
            conn.execute(
                "UPDATE dialog_directory_state SET status='incomplete',ordinary_status='incomplete',"
                "pinned_main_status='complete',pinned_archive_status='complete' WHERE singleton=1"
            )
        assert conn.execute(
            "SELECT identity_fields_observed,name,username,type,identity_complete "
            "FROM dialog_directory_staging WHERE generation=1 AND dialog_id=1"
        ).fetchone() == (1, "Partial Name", None, "unknown", 0)
    finally:
        conn.close()


def test_directory_retains_observed_identity_before_later_clear(tmp_path: Path) -> None:
    from mcp_telegram.daemon_api import DaemonAPIServer, _ResolverEntityCache
    from mcp_telegram.dialog_identity import publish_supplied_identities
    from mcp_telegram.resolver import NotFound, Resolved
    from mcp_telegram.telethon_dialog import observe_referenced_dialog_identities

    path = tmp_path / "identity-evidence.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    directory = CanonicalDialogDirectory(_FakeClient([]), path, asyncio.Event(), writer=_writer(path))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    try:
        directory._bind_account(conn, 99)
        with write_transaction(conn):
            conn.execute(
                "INSERT INTO entities(id,type,name,username,updated_at) VALUES(55,'user','Previous','previous_user',1)"
            )
            conn.execute(
                "INSERT INTO dialogs(dialog_id,name,username,type) VALUES(55,'Previous','previous_user','user')"
            )
            server = object.__new__(DaemonAPIServer)
            server._conn = conn
            assert server._resolve_local_dialog_username("previous_user", "@previous_user") == Resolved(55, "Previous")
            directory._start_generation(conn, 1)
            directory._stage_facts(
                conn,
                1,
                (
                    RawDialogFact(
                        55, types.User(55, first_name="Previous", username="previous_user"), _dialog(55, 8), now
                    ),
                ),
                folder_id=None,
                account_id=99,
                observation_order=10,
                field_observed_at=101,
            )
            directory._stage_facts(
                conn,
                1,
                (RawDialogFact(55, types.User(55, deleted=True), _dialog(55, 8), now),),
                folder_id=None,
                account_id=99,
                observation_order=11,
                field_observed_at=202,
            )
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            directory._stage_facts(
                conn,
                1,
                (RawDialogFact(55, types.User(55, deleted=True), _dialog(55, 8), now),),
                folder_id=None,
                account_id=99,
                observation_order=12,
                field_observed_at=203,
            )
            conn.set_trace_callback(None)
            assert not any("INSERT INTO entity_profile_semantic_snapshots" in sql for sql in statements)
            directory._stage_facts(
                conn,
                1,
                (RawDialogFact(56, types.User(56, deleted=True), _dialog(56, 8), now),),
                folder_id=None,
                account_id=99,
                observation_order=13,
                field_observed_at=204,
            )
            conn.execute(
                "UPDATE dialog_directory_state SET ordinary_status='complete',pinned_main_status='complete',pinned_archive_status='complete'"
            )
            assert directory._publish_if_complete(conn, 1, 99)
            assert _ResolverEntityCache(conn).get_by_username("previous_user") is None
            assert server._resolve_local_dialog_username("previous_user", "@previous_user") == NotFound(
                "@previous_user"
            )
            conn.execute("INSERT INTO dialogs(dialog_id) VALUES (57)")
            replacement = observe_referenced_dialog_identities(
                [types.User(57, first_name="New owner", username="previous_user")],
                {57},
                source="profile",
                observed_at=205,
            )
            publish_supplied_identities(conn, replacement, observation_order=14, owner_account_id=99)
            assert _ResolverEntityCache(conn).get_by_username("previous_user") == (57, "New owner")
            assert server._resolve_local_dialog_username("previous_user", "@previous_user") == Resolved(57, "New owner")
        rows = conn.execute(
            "SELECT field,value,observed_at,source,observation_order FROM retained_peer_identity "
            "WHERE owner_account_id=99 AND entity_id=55 ORDER BY field"
        ).fetchall()
        assert rows == [("name", "Previous", 101, "directory", 10), ("username", "previous_user", 101, "directory", 10)]
        assert conn.execute(
            "SELECT before_json,after_json FROM entity_profile_change_events "
            "WHERE owner_account_id=99 AND entity_id=55 AND change_key='user.deleted'"
        ).fetchall() == [("false", "true")]
        assert conn.execute("SELECT COUNT(*) FROM entity_profile_change_events WHERE entity_id=56").fetchone() == (0,)
        assert conn.execute("SELECT username FROM entities WHERE id=55").fetchone() == (None,)
    finally:
        conn.close()


def _stage_repeated_peer_directory_facts(db_path: Path) -> None:
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id) VALUES (1)")
        assert publish_dialog_identity(
            conn,
            1,
            DialogIdentityObservation(1, "Old Bot", "old_bot", "bot", True, "profile", 1),
            capture_identity_baseline(conn, 1),
        )
        conn.commit()
    finally:
        conn.close()

    directory = CanonicalDialogDirectory(_FakeClient([]), db_path, asyncio.Event(), writer=_writer(db_path))
    conn = _open_sync_db(db_path)
    try:
        directory._bind_account(conn, 99)
    finally:
        conn.close()
    facts = (
        RawDialogFact(
            1,
            types.User(id=1, first_name="First Name", username=None, bot=True),
            _dialog(1, 1),
            datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        ),
        RawDialogFact(
            1,
            types.User(id=1, first_name="Partial Name", min=True),
            _dialog(1, 2),
            datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC),
        ),
        RawDialogFact(
            2,
            types.User(id=2, first_name="New Full", username="new_peer", bot=True),
            _dialog(2, 3),
            datetime(2026, 1, 1, 0, 0, 3, tzinfo=UTC),
        ),
        RawDialogFact(
            2,
            types.User(id=2, first_name="New Partial", min=True),
            _dialog(2, 4),
            datetime(2026, 1, 1, 0, 0, 4, tzinfo=UTC),
        ),
        RawDialogFact(
            3,
            types.User(id=3, first_name="Early Partial", min=True),
            _dialog(3, 5),
            datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC),
        ),
        RawDialogFact(
            3,
            types.User(id=3, first_name="Full Final", username=None, bot=True),
            _dialog(3, 6),
            datetime(2026, 1, 1, 0, 0, 6, tzinfo=UTC),
        ),
    )
    conn = _open_sync_db(db_path)
    try:
        conn.commit()
        with write_transaction(conn):
            directory._start_generation(conn, 1)
            directory._stage_facts(conn, 1, facts, folder_id=None, account_id=99)
            conn.execute(
                "UPDATE dialog_directory_state SET status='incomplete',ordinary_status='incomplete',"
                "pinned_main_status='complete',pinned_archive_status='complete' WHERE singleton=1"
            )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_min_user_identity_mask_survives_directory_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    _stage_min_user_directory_generation(db_path)
    resumed = CanonicalDialogDirectory(
        _FakeClient([types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[])], account_id=99),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await resumed.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT name,username,type,identity_complete FROM dialogs WHERE dialog_id=1"
        ).fetchone() == ("Partial Name", "known_bot", "bot", 0)
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_repeated_peer_stage_merges_partial_and_complete_identity_fieldwise(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    _stage_repeated_peer_directory_facts(db_path)
    resumed = CanonicalDialogDirectory(
        _FakeClient([types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[])], account_id=99),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await resumed.run_slice()

    conn = _open_sync_db(db_path)
    try:
        rows = conn.execute(
            "SELECT name,username,type,identity_complete,last_message_at FROM dialogs WHERE dialog_id IN (1,2,3) "
            "ORDER BY dialog_id"
        ).fetchall()
        assert rows == [
            ("Partial Name", None, "bot", 0, int(datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC).timestamp())),
            ("New Partial", "new_peer", "bot", 0, int(datetime(2026, 1, 1, 0, 0, 4, tzinfo=UTC).timestamp())),
            ("Full Final", None, "bot", 1, int(datetime(2026, 1, 1, 0, 0, 6, tzinfo=UTC).timestamp())),
        ]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_duplicate_page_cools_down_both_aliases_then_resumes_from_its_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    now = 1_000
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: now)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            _response([_dialog(1, 9)], terminal=False),
            _response([_dialog(2, 10)], terminal=False),
            _response([]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 4)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,ordinary_status,offset_id,retry_at,reason FROM dialog_directory_state"
        ).fetchone() == (
            "incomplete",
            "incomplete",
            9,
            1900,
            "pagination_no_new_dialogs",
        )
        assert conn.execute("SELECT top_message FROM dialog_directory_staging WHERE dialog_id=1").fetchone() == (9,)
        status = CanonicalDialogDirectoryDemandAdapter(directory, conn).status(1001.0)
        assert status is not None
        assert status.release_at == 1900.0
    finally:
        conn.close()

    now = 1900
    restarted = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await restarted.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,ordinary_status,offset_id,retry_at FROM dialog_directory_state"
        ).fetchone() == (
            "in_progress",
            "incomplete",
            10,
            None,
        )
        assert isinstance(client.requests[-1], functions.messages.GetDialogsRequest)
        assert client.requests[-1].offset_id == 9
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (2,)
    finally:
        conn.close()

    await restarted.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,retry_at FROM dialog_directory_state").fetchone() == ("complete", None)
        assert client.get_me_calls == 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_terminal_duplicate_completes_without_pagination_cooldown(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            _response([_dialog(1, 9)]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 4)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,reason,retry_at FROM dialog_directory_state").fetchone() == (
            "complete",
            None,
            None,
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_pagination_cooldown_does_not_change_the_prior_publication_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    now = 100
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: now)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)]),
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            _response([_dialog(1, 9)], terminal=False),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 3)
    now = 200
    await _run_slices(directory, 4)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT observation_started_at,observation_completed_at FROM dialog_directory_publication"
        ).fetchone() == (100, 100)
        assert conn.execute("SELECT status,retry_at FROM dialog_directory_state").fetchone() == ("incomplete", 1100)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_duplicate_page_rollback_keeps_prior_cursor_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            _response([_dialog(1, 9)], terminal=False),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 3)

    def fail_cursor(*_args: object) -> None:
        raise RuntimeError("duplicate cursor commit failed")

    monkeypatch.setattr(directory, "_save_cursor", fail_cursor)
    with pytest.raises(RuntimeError, match="duplicate cursor"):
        await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,offset_id,retry_at FROM dialog_directory_state").fetchone() == (
            "in_progress",
            8,
            None,
        )
        assert conn.execute("SELECT top_message FROM dialog_directory_staging WHERE dialog_id=1").fetchone() == (8,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_many_productive_pages_never_cool_down_or_repeat_account_identity(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    pages = [_response([_dialog(index, index)], terminal=False) for index in range(1, 35)]
    client = _FakeClient([_pinned_response(), _pinned_response(), *pages, _response([])])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 37)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,retry_at FROM dialog_directory_state").fetchone() == ("complete", None)
        assert conn.execute("SELECT COUNT(*) FROM dialogs").fetchone() == (34,)
        assert client.get_me_calls == 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_invalid_page_discards_only_that_page_and_retries_saved_cursor(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            types.messages.DialogsNotModified(count=1),
            types.messages.Dialogs(dialogs=[], messages=[], chats=[], users=[]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,offset_id FROM dialog_directory_state").fetchone() == ("incomplete", 8)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (1,)
    finally:
        conn.close()

    await directory.run_slice()
    assert isinstance(client.requests[-1], functions.messages.GetDialogsRequest)
    assert client.requests[-1].offset_id == 8


@pytest.mark.asyncio
async def test_corrupt_persisted_cursor_latches_invalid_without_rpc(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "UPDATE dialog_directory_state SET status='in_progress',ordinary_status='pending',"
            "offset_date='not-a-date',offset_id=1,offset_peer='{}'"
        )
        conn.commit()
    finally:
        conn.close()
    client = _FakeClient([])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,ordinary_status,reason,retry_at FROM dialog_directory_state").fetchone() == (
            "invalid",
            "invalid",
            "ordinary:invalid:corrupt_cursor",
            None,
        )
        assert client.requests == []
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_semantic_invalid_latches_without_rpc_or_automatic_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
            _response([_dialog(1, 9), _dialog(1, 10)], terminal=False),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 4)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,ordinary_status,offset_id,retry_at,reason FROM dialog_directory_state"
        ).fetchone() == (
            "invalid",
            "invalid",
            8,
            None,
            "ordinary:invalid:conflicting_duplicate_dialog",
        )
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (1,)
        assert CanonicalDialogDirectoryDemandAdapter(directory, conn).status(9_999.0) is None
    finally:
        conn.close()

    await directory.run_slice()
    restarted = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await restarted.run_slice()
    assert len(client.requests) == 4
    conn = _open_sync_db(db_path)
    try:
        conn.commit()
        with write_transaction(conn):
            recover_invalid_generation_in_transaction(conn)
    finally:
        conn.close()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT generation,status,retry_at FROM dialog_directory_state").fetchone() == (
            2,
            "in_progress",
            None,
        )
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_pinned_semantic_invalid_latches_its_source_and_logs_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    directory = CanonicalDialogDirectory(
        _FakeClient([_response([])]), db_path, asyncio.Event(), writer=_writer(db_path)
    )
    with caplog.at_level("WARNING", logger="mcp_telegram.dialog_directory"):
        await directory.run_slice()
        conn = _open_sync_db(db_path)
        try:
            scope = directory._client.capture_image_scope()
            assert scope is not None
            directory._latch_semantic_invalid(conn, 1, "pinned_0", "unexpected_pinned_response:Dialogs", 100, scope)
        finally:
            conn.close()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT status,pinned_main_status,retry_at,reason FROM dialog_directory_state"
        ).fetchone() == (
            "invalid",
            "invalid",
            None,
            "pinned_0:invalid:unexpected_pinned_response:Dialogs",
        )
    finally:
        conn.close()
    records = [record for record in caplog.records if "canonical_dialog_directory_semantic_invalid" in record.message]
    assert len(records) == 1
    assert "generation=1" in records[0].message
    assert "source=pinned_0" in records[0].message
    assert "unexpected_pinned_response:Dialogs" in records[0].message


@pytest.mark.asyncio
async def test_not_modified_without_cache_is_honest_incomplete_with_900_second_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 100)
    client = _FakeClient([_pinned_response(), _pinned_response(), types.messages.DialogsNotModified(count=1)])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 3)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status,ordinary_status,reason,retry_at FROM dialog_directory_state").fetchone() == (
            "incomplete",
            "incomplete",
            "ordinary:not_modified_without_cache",
            1_000,
        )
    finally:
        conn.close()
    await directory.run_slice()
    assert len(client.requests) == 3


@pytest.mark.asyncio
async def test_account_fence_and_published_pin_receipt_survive_new_attempt(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    pins = _pinned_response([_dialog(1, 8), _dialog(2, 9)])
    client = _FakeClient([pins, _pinned_response(), _response([])])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT account_id,generation FROM dialog_directory_publication").fetchone() == (100, 1)
        assert conn.execute("SELECT status,observed_count FROM dialog_directory_state").fetchone() == ("complete", 2)
        assert conn.execute(
            "SELECT dialog_id,position FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
        ).fetchall() == [
            (1, 0),
            (2, 1),
        ]
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_published_pins WHERE folder_id=1").fetchone() == (0,)
        assert conn.execute(
            "SELECT value FROM daemon_state WHERE key='dialog_unread_sweep_observed_count'"
        ).fetchone() == ("2",)
        assert conn.execute(
            "SELECT value FROM daemon_state WHERE key='dialog_unread_sweep_last_visible_count'"
        ).fetchone() == ("2",)
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="account identity changed"):
        await directory.bind_account_id(101)


@pytest.mark.asyncio
async def test_unread_observation_metadata_preserves_then_replaces_as_one_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    now = 1_000
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: now)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)]),
            _pinned_response(),
            _pinned_response(),
            _response([]),
            _pinned_response(),
            _pinned_response(),
            _response([]),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 3)
    first = _stored_unread_receipt(db_path)
    assert first == {
        "dialog_unread_sweep_status": "complete",
        "dialog_unread_sweep_completed_at": "1000",
        "dialog_unread_sweep_observed_count": "1",
        "dialog_unread_sweep_last_visible_count": "1",
    }

    now = 2_000
    await _run_slices(directory, 1)
    conn = _open_sync_db(db_path)
    try:
        assert _unread_receipt(conn) == first
        assert conn.execute(
            "SELECT value FROM daemon_state WHERE key='dialog_unread_sweep_attempted_at'"
        ).fetchone() == ("2000",)
    finally:
        conn.close()
    await _run_slices(directory, 2)

    second = _stored_unread_receipt(db_path)
    assert second == {
        "dialog_unread_sweep_status": "complete",
        "dialog_unread_sweep_completed_at": "2000",
        "dialog_unread_sweep_observed_count": "0",
        "dialog_unread_sweep_last_visible_count": "0",
    }

    now = 3_000
    await _run_slices(directory, 2)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "CREATE TRIGGER fail_unread_receipt BEFORE INSERT ON daemon_state "
            "WHEN NEW.key='dialog_unread_sweep_status' BEGIN SELECT RAISE(ABORT, 'metadata failure'); END"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError, match="metadata failure"):
        await directory.run_slice()
    assert _stored_unread_receipt(db_path) == second


@pytest.mark.asyncio
async def test_cross_source_observations_replace_mutable_facts(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    dialog = _dialog(1, 8)
    pinned = types.messages.PeerDialogs(
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=dialog.peer, date=datetime(2026, 1, 2, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42)],
        state=_state(),  # pyright: ignore[reportArgumentType] - Telethon's generated alias resolves to its module
    )
    later_dialog = _dialog(1, 7)
    ordinary = types.messages.Dialogs(
        dialogs=[later_dialog],
        messages=[],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42, bot=True)],
    )
    client = _FakeClient([pinned, _pinned_response(), ordinary])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    await directory.run_slice()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
        assert conn.execute("SELECT type,last_message_at,pinned FROM dialogs WHERE dialog_id=1").fetchone() == (
            "bot",
            None,
            1,
        )
        assert conn.execute("SELECT dialog_id,position FROM dialog_directory_published_pins").fetchone() == (1, 0)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_complete_detail_waits_for_receipt_commit(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    details: list[str] = []
    client = _FakeClient([_pinned_response(), _pinned_response(), _response([])])
    directory = CanonicalDialogDirectory(
        client, db_path, asyncio.Event(), startup_detail_setter=details.append, writer=_writer(db_path)
    )
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "CREATE TRIGGER fail_directory_receipt BEFORE UPDATE ON dialog_directory_publication "
            "BEGIN SELECT RAISE(ABORT, 'receipt failure'); END"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="receipt failure"):
        await directory.run_slice()
    assert "canonical dialog directory: complete" not in details


@pytest.mark.asyncio
async def test_page_failure_rolls_back_staging_and_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            _response([_dialog(1, 8)], terminal=False),
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    await directory.run_slice()

    def fail_after_staging(*_args: object) -> None:
        raise RuntimeError("simulated crash before page commit")

    monkeypatch.setattr(directory, "_save_cursor", fail_after_staging)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT offset_id FROM dialog_directory_state").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_staging").fetchone() == (0,)
    finally:
        conn.close()


def test_sqlite_row_composition_does_not_depend_on_tuple_factory(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("UPDATE dialog_directory_state SET account_id=123 WHERE singleton=1")
        conn.commit()
        directory = CanonicalDialogDirectory(_FakeClient([]), db_path, asyncio.Event(), writer=_writer(db_path))
        status = directory.status(0.0, conn)
        assert status is not None
        assert status.release_at == 0.0
    finally:
        conn.close()


def test_freshness_uses_acquisition_start_not_publication_time(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "UPDATE dialog_directory_state SET account_id=123,status='complete',observation_started_at=100,observation_completed_at=999"
        )
        conn.commit()
        directory = CanonicalDialogDirectory(_FakeClient([]), db_path, asyncio.Event(), writer=_writer(db_path))
        status = directory.status(999.0, conn)
        assert status is not None
        assert status.release_at == 1000.0
        assert not status.is_ready(999.0)
        assert status.is_ready(1000.0)
        assert status.is_ready(1001.0)
        assert status.overdue_seconds(1001.0) == 1.0
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_long_acquisition_and_restart_keep_the_original_freshness_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    now = 100
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: now)
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )

    await directory.run_slice()
    now = 1_001
    await directory.run_slice()
    await directory.run_slice()

    conn = _open_sync_db(db_path)
    try:
        status = directory.status(float(now), conn)
        assert status is not None
        assert status.release_at == 1000.0
        assert status.overdue_seconds(float(now)) == 1.0
        restarted = CanonicalDialogDirectory(_FakeClient([]), db_path, asyncio.Event(), writer=_writer(db_path))
        restarted_status = restarted.status(float(now), conn)
        assert restarted_status == status
    finally:
        conn.close()


def test_identity_and_eligibility_extract_only_authoritative_facts() -> None:
    assert _eligibility_category(types.User(id=1, bot=True, contact=True)) == "bot"
    assert _eligibility_category(types.User(id=2, contact=False)) == "non_contact"
    assert _eligibility_category(types.User(id=3, min=True, contact=True)) is None
    assert _eligibility_category(types.User(id=4)) is None
    assert (
        _eligibility_category(
            types.Chat(id=5, title="group", photo=types.ChatPhotoEmpty(), participants_count=1, date=None, version=1)
        )
        == "group"
    )
    assert (
        _eligibility_category(
            types.Channel(id=6, title="group", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)
        )
        == "group"
    )
    assert (
        _eligibility_category(
            types.Channel(id=7, title="feed", photo=types.ChatPhotoEmpty(), date=None, broadcast=True)
        )
        == "broadcast"
    )
    assert _eligibility_category(types.Channel(id=8, title="unknown", photo=types.ChatPhotoEmpty(), date=None)) is None

    assert (
        _three_valued_unread(
            types.Dialog(
                peer=types.PeerUser(1),
                top_message=1,
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=0,
                unread_mentions_count=0,
                unread_reactions_count=9,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
                unread_mark=False,
            )
        )
        == 0
    )
    assert (
        _three_valued_unread(
            types.Dialog(
                peer=types.PeerUser(1),
                top_message=1,
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=0,
                unread_mentions_count=1,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
        )
        == 1
    )
    assert _mute_until(None) is None
    assert _mute_until(types.PeerNotifySettings(mute_until=datetime(2026, 1, 1, tzinfo=UTC))) == 1_767_225_600
    assert _mute_until(type("Settings", (), {"mute_until": 0})()) == 0


def test_entity_projection_persists_chat_and_channel_creation_dates() -> None:
    chat_date = datetime(2019, 2, 3, 4, 5, 6, tzinfo=UTC)
    channel_date = datetime(2020, 3, 4, 5, 6, 7, tzinfo=UTC)

    assert _staged_entity_projection(
        types.Chat(
            id=5,
            title="group",
            photo=types.ChatPhotoEmpty(),
            participants_count=1,
            date=chat_date,
            version=1,
        ),
        dialog_id=5,
        observed_at=1,
    ).created == int(chat_date.timestamp())
    assert _staged_entity_projection(
        types.Channel(id=6, title="supergroup", photo=types.ChatPhotoEmpty(), date=channel_date, megagroup=True),
        dialog_id=6,
        observed_at=1,
    ).created == int(channel_date.timestamp())


def test_directory_mask_does_not_turn_partial_default_username_into_a_clear() -> None:
    partial = _staged_entity_projection(
        types.User(id=7, first_name="Partial", username=None, min=True), dialog_id=7, observed_at=1
    )
    complete = _staged_entity_projection(
        types.User(id=8, first_name="Complete", username=None), dialog_id=8, observed_at=1
    )

    assert partial.identity_fields_observed == 1
    assert partial.username is None
    assert complete.identity_fields_observed == 7
    assert complete.username is None


def test_identity_owner_keeps_presence_and_identity_fences_independent(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,name,type,username,identity_observed_at,identity_complete,identity_source) "
            "VALUES (1,'Old','user','old',10,1,'directory')"
        )
        identity_revision = capture_identity_baseline(conn, 1)
        conn.commit()
        with write_transaction(conn):
            assert apply_realtime_eligibility(conn, 1, category="contact", archived=0, observed_at=20) == 1
            assert apply_realtime_eligibility(conn, 1, unread=1, observed_at=30) == 1
            assert publish_dialog_identity(
                conn,
                1,
                DialogIdentityObservation(1, "Renamed", None, "user", True, "realtime", 40),
                identity_revision,
            )
        assert conn.execute(
            "SELECT name,username,identity_observed_at,identity_complete,identity_source FROM dialogs WHERE dialog_id=1"
        ).fetchone() == ("Renamed", None, 40, 1, "realtime")
        assert conn.execute(
            "SELECT category,archived,unread,observed_at FROM dialog_directory_facts WHERE dialog_id=1"
        ).fetchone() == ("contact", 0, 1, 20)
    finally:
        conn.close()


def test_partial_identity_omission_preserves_values_and_explicit_clear_clears(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,name,type,username,identity_observed_at,identity_complete,identity_source) "
            "VALUES (1,'Known','user','known',10,1,'directory')"
        )
        revision = capture_identity_baseline(conn, 1)
        conn.commit()
        with write_transaction(conn):
            assert not publish_dialog_identity(
                conn, 1, DialogIdentityObservation(1, source="realtime", observed_at=20), revision
            )
            assert publish_dialog_identity(
                conn,
                1,
                DialogIdentityObservation(
                    1, name=None, username=None, dialog_type=IDENTITY_OMITTED, source="realtime", observed_at=30
                ),
                revision,
            )
        assert conn.execute(
            "SELECT name,username,type,identity_observed_at,identity_source FROM dialogs WHERE dialog_id=1"
        ).fetchone() == (None, None, "user", 10, "mixed")
    finally:
        conn.close()


def test_realtime_identity_does_not_fabricate_listing_witness(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,name,type,identity_complete) VALUES (?,?,?,?)",
            [(1, "Known", "user", 0), (2, "Lost", "user", 0)],
        )
        conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (2,'access_lost')")
        conn.commit()
        with write_transaction(conn):
            for dialog_id in (1, 2):
                revision = capture_identity_baseline(conn, dialog_id)
                assert publish_dialog_identity(
                    conn,
                    dialog_id,
                    DialogIdentityObservation(dialog_id, name="Renamed", source="realtime", observed_at=20),
                    revision,
                )
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=1").fetchone() is None
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=2").fetchone() is None
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_publication_merges_eligibility_for_unchanged_existing_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 20)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (1,'Old','user',1)")
        conn.execute("INSERT INTO dialog_directory_facts VALUES (1,'contact',1,1,500,10)")
        conn.commit()
    finally:
        conn.close()
    dialog = _dialog(1, 8)
    dialog.unread_mark = False
    response = types.messages.Dialogs(
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=dialog.peer, date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42, bot=True)],
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), response]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT category,archived,unread,observed_at FROM dialog_directory_facts WHERE dialog_id=1"
        ).fetchone() == ("bot", 0, 0, 10)
        assert conn.execute("SELECT top_message_id FROM dialogs WHERE dialog_id=1").fetchone() == (8,)
        assert conn.execute("SELECT revision FROM dialogs WHERE dialog_id=1").fetchone()[0] > 0
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_publication_keeps_prior_unread_when_rule_is_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 20)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (1,'Old','user',1)")
        conn.execute("INSERT INTO dialog_directory_facts VALUES (1,'contact',1,1,500,10)")
        conn.commit()
    finally:
        conn.close()
    # Dialog 1 arrives with an unobserved mark (rule 1 is NULL for 0/NULL/0), so
    # the directory keeps its prior unread 1; dialog 2 has unread_count=5 and no
    # facts row, so 1 is written.
    unobserved_mark = _dialog(1, 8)
    unread = _dialog(2, 9)
    unread.unread_count = 5
    response = types.messages.Dialogs(
        dialogs=[unobserved_mark, unread],
        messages=[_message(unobserved_mark, 0), _message(unread, 1)],
        chats=[],
        users=[
            types.User(id=1, first_name="One", access_hash=42, bot=True),
            types.User(id=2, first_name="Two", access_hash=42),
        ],
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), response]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT unread_count,unread_mark FROM dialogs WHERE dialog_id=1").fetchone() == (0, None)
        assert conn.execute("SELECT unread,observed_at FROM dialog_directory_facts WHERE dialog_id=1").fetchone() == (
            1,
            10,
        )
        assert conn.execute("SELECT unread,observed_at FROM dialog_directory_facts WHERE dialog_id=2").fetchone() == (
            1,
            20,
        )
    finally:
        conn.close()


def test_publish_targeted_dialog_writes_rule_result_and_null_overwrites(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,unread_count,unread_mark,unread_mentions_count,unread_reactions_count) "
            "VALUES (11,NULL,NULL,0,0)"
        )
        conn.execute("INSERT INTO dialog_directory_facts VALUES (11,NULL,NULL,1,NULL,1)")
        conn.commit()

        def publish(count: int, mark: bool | None, order: int) -> None:
            dialog = types.Dialog(
                peer=types.PeerUser(11),
                top_message=7,
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=count,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
                unread_mark=mark,
                folder_id=1,
            )
            with write_transaction(conn):
                publish_targeted_dialog(
                    conn,
                    11,
                    dialog,
                    (),
                    observed_at=order,
                    order=order,
                    baseline_revision=capture_dialog_revision(conn, 11),
                )

        # (count, mark, mentions) -> rule 1; the stored row is read back after every publication.
        publish(count=0, mark=None, order=1)
        assert conn.execute("SELECT unread FROM dialog_directory_facts WHERE dialog_id=11").fetchone() == (None,)
        publish(count=3, mark=None, order=2)
        assert conn.execute("SELECT unread FROM dialog_directory_facts WHERE dialog_id=11").fetchone() == (1,)
        publish(count=0, mark=False, order=3)
        assert conn.execute("SELECT unread FROM dialog_directory_facts WHERE dialog_id=11").fetchone() == (0,)
        assert conn.execute("SELECT unread_count,unread_mark FROM dialogs WHERE dialog_id=11").fetchone() == (0, 0)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_reseen_hidden_dialog_regains_eligibility_facts_under_revision_fence(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,name,type,snapshot_at) VALUES (1,'Old','user',1)")
        conn.commit()
    finally:
        conn.close()
    dialog = _dialog(1, 8)
    dialog.unread_mark = False
    response = types.messages.Dialogs(
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=dialog.peer, date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=1, first_name="One", access_hash=42, bot=True)],
    )
    client = _FakeClient(
        [
            _pinned_response(),
            _pinned_response(),
            response,
            _pinned_response(),
            _pinned_response(),
            _response([]),
            _pinned_response(),
            _pinned_response(),
            response,
        ]
    )
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 9)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=1").fetchone() == (
            "returned",
        )
        assert conn.execute(
            "SELECT category,archived,unread FROM dialog_directory_facts WHERE dialog_id=1"
        ).fetchone() == ("bot", 0, 0)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_archive_only_pin_does_not_set_main_dialog_pinned_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient([_pinned_response(), _pinned_response([_dialog(1, 8)]), _response([])])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))

    await _run_slices(directory, 3)

    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT pinned FROM dialogs WHERE dialog_id=1").fetchone() == (0,)
        assert conn.execute("SELECT folder_id,dialog_id FROM dialog_directory_published_pins").fetchone() == (1, 1)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_incomplete_directory_identity_keeps_known_username_and_oldest_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,name,type,username,identity_observed_at,identity_complete,identity_source) "
            "VALUES (1,'Known','user','known',10,1,'directory')"
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 20)
    dialog = _dialog(1, 8)
    response = types.messages.Dialogs(
        dialogs=[dialog],
        messages=[types.Message(id=8, peer_id=types.PeerUser(1), date=datetime(2026, 1, 1, tzinfo=UTC), message="")],
        chats=[],
        users=[types.User(id=1, first_name="Partial", username="partial", min=True)],
    )
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), response]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(directory, 3)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT name,username,identity_observed_at,identity_complete,identity_source FROM dialogs WHERE dialog_id=1"
        ).fetchone() == ("Partial", "partial", 10, 0, "mixed")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_complete_directory_absence_retains_current_eligibility(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    directory = CanonicalDialogDirectory(
        _FakeClient(
            [
                _pinned_response(),
                _pinned_response(),
                _response([_dialog(1, 8)]),
                _pinned_response(),
                _pinned_response(),
                _response([]),
            ]
        ),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(directory, 3)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_facts WHERE dialog_id=1").fetchone() == (1,)
    finally:
        conn.close()
    await _run_slices(directory, 3)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT state FROM dialog_listing_observations WHERE dialog_id=1").fetchone() == (
            "not_returned",
        )
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_facts WHERE dialog_id=1").fetchone() == (1,)
    finally:
        conn.close()
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(1, 8)])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        conn.commit()
        with write_transaction(conn):
            apply_realtime_eligibility(conn, 1, category="bot", unread=1, observed_at=50)
    finally:
        conn.close()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT category,unread,observed_at FROM dialog_directory_facts WHERE dialog_id=1"
        ).fetchone() == (
            "bot",
            1,
            50,
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_authoritative_directory_snapshot_fences_retained_scalar_and_pin_replay(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
    from mcp_telegram.observation_order import allocate_observation_order
    from mcp_telegram.unread_state import apply_unread_facts
    from sqlite_writer_helpers import event_manager

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    old_order = allocate_observation_order(conn)
    conn.close()
    dialog = _dialog(9501, 8)
    dialog.unread_count = 8
    dialog.unread_mark = True
    dialog.notify_settings = types.PeerNotifySettings(mute_until=datetime(2027, 1, 1, tzinfo=UTC))
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response([dialog]), _pinned_response(), _response([dialog])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await _run_slices(directory, 3)
    conn = _open_sync_db(db_path)
    try:
        manager = event_manager(MagicMock(), conn, asyncio.Event())
        with delivered_update_context(DeliveredUpdate(old_order, 100, old_order)):
            with write_transaction(conn):
                apply_unread_facts(conn, 9501, observed_at=100, unread_count=0, unread_mark=False)
                clear_realtime_mute(conn, 9501, observed_at=100)
            manager._update_dialog_pinned(
                conn,
                types.UpdateDialogPinned(
                    peer=types.DialogPeer(peer=types.PeerUser(9501)),
                    pinned=False,
                    folder_id=None,
                ),
                100,
            )
        assert conn.execute("SELECT unread_count,unread_mark,pinned FROM dialogs WHERE dialog_id=9501").fetchone() == (
            8,
            1,
            1,
        )
        assert conn.execute("SELECT mute_until FROM dialog_directory_facts WHERE dialog_id=9501").fetchone() == (
            1798761600,
        )
        assert conn.execute("SELECT dialog_id FROM dialog_directory_published_pins WHERE folder_id=0").fetchall() == [
            (9501,)
        ]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_partial_later_source_keeps_each_supplied_staging_field_order(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    pinned = _dialog(9801, 8)
    pinned.unread_count = 7
    pinned.unread_mark = True
    pinned.notify_settings = types.PeerNotifySettings(mute_until=datetime(2027, 1, 1, tzinfo=UTC))
    ordinary = _dialog(9801, 9)
    ordinary.unread_count = None  # pyright: ignore[reportAttributeAccessIssue] - synthetic partial dialog
    ordinary.unread_mark = None
    directory = CanonicalDialogDirectory(
        _FakeClient(
            [
                _pinned_response([pinned]),
                _pinned_response(),
                _response([ordinary], terminal=False, users=[types.User(id=9801, min=True, username="later")]),
            ]
        ),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        original_order = cast(
            tuple[int],
            conn.execute("SELECT observation_order FROM dialog_directory_staging WHERE dialog_id=9801").fetchone(),
        )[0]
    finally:
        conn.close()
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        row = cast(
            tuple[int, int, int, int, int, int, int, int, int],
            conn.execute(
                "SELECT name_observation_order,username_observation_order,unread_count_observation_order,"
                "unread_mark_observation_order,mute_until_observation_order,observation_order,"
                "unread_count,unread_mark,eligibility_mute_until FROM dialog_directory_staging WHERE dialog_id=9801"
            ).fetchone(),
        )
        assert row[0] == row[2] == row[3] == row[4] == original_order
        assert row[1] == row[5] and row[1] > original_order
        assert row[6:] == (7, 1, 1798761600)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_rejected_original_identity_baseline_does_not_advance_field_orders(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sqlite_writer_helpers import event_manager

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.execute(
            "INSERT INTO dialogs(dialog_id,name,username,type,identity_complete,identity_source,identity_observed_at) "
            "VALUES (10001,'Original','original','user',1,'directory',10)"
        )
        conn.commit()
    finally:
        conn.close()
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(10001, 8)])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.run_slice()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        manager = event_manager(MagicMock(), conn, asyncio.Event())
        manager._update_realtime_username(
            conn,
            cast(
                types.UpdateUserName,
                SimpleNamespace(
                    user_id=10001,
                    usernames=[types.Username("newer_alias", active=True)],
                ),
            ),
            100,
        )
        expected_identity = cast(
            tuple[str | None, str | None, str | None, int, str | None, int | None, int] | None,
            conn.execute(
                "SELECT name,username,type,identity_complete,identity_source,identity_observed_at,identity_revision "
                "FROM dialogs WHERE dialog_id=10001"
            ).fetchone(),
        )
        expected_orders = conn.execute(
            "SELECT field,observation_order FROM dialog_fact_observations WHERE dialog_id=10001 "
            "AND field IN ('name','username') ORDER BY field"
        ).fetchall()
    finally:
        conn.close()
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert (
            conn.execute(
                "SELECT name,username,type,identity_complete,identity_source,identity_observed_at,identity_revision "
                "FROM dialogs WHERE dialog_id=10001"
            ).fetchone()
            == expected_identity
        )
        assert (
            conn.execute(
                "SELECT field,observation_order FROM dialog_fact_observations WHERE dialog_id=10001 "
                "AND field IN ('name','username') ORDER BY field"
            ).fetchall()
            == expected_orders
        )
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_pin", [False, True])
async def test_staged_empty_pin_snapshot_does_not_fence_retained_changes_before_publication(
    tmp_path: Path,
    old_pin: bool,
) -> None:
    from unittest.mock import MagicMock

    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
    from mcp_telegram.observation_order import allocate_observation_order
    from sqlite_writer_helpers import event_manager

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        old_order = allocate_observation_order(conn)
        conn.execute("INSERT INTO dialogs(dialog_id,pinned) VALUES (101,?)", (int(not old_pin),))
        if not old_pin:
            conn.execute("INSERT INTO dialog_directory_published_pins VALUES (0,101,0)")
        conn.commit()
    finally:
        conn.close()
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(101, 8)])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        snapshot_order = cast(
            tuple[int],
            conn.execute("SELECT observation_order FROM dialog_directory_pin_snapshots WHERE folder_id=0").fetchone(),
        )[0]
        assert snapshot_order > old_order
        assert (
            conn.execute("SELECT observation_order FROM dialog_pin_snapshot_observations WHERE folder_id=0").fetchone()
            is None
        )
        manager = event_manager(MagicMock(), conn, asyncio.Event())
        update = types.UpdateDialogPinned(
            peer=types.DialogPeer(peer=types.PeerUser(101)), pinned=old_pin, folder_id=None
        )
        with delivered_update_context(DeliveredUpdate(old_order, 100, old_order)):
            manager._update_dialog_pinned(conn, update, 100)
        assert conn.execute("SELECT pinned FROM dialogs WHERE dialog_id=101").fetchone() == (int(old_pin),)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_published_pins WHERE folder_id=0").fetchone() == (
            int(old_pin),
        )
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_pins WHERE folder_id=0").fetchone() == (0,)
    finally:
        conn.close()
    await _run_slices(directory, 2)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT observation_order FROM dialog_pin_snapshot_observations WHERE folder_id=0"
        ).fetchone() == (snapshot_order,)
        assert conn.execute("SELECT pinned FROM dialogs WHERE dialog_id=101").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM dialog_directory_pin_snapshots").fetchone() == (0,)
        with delivered_update_context(DeliveredUpdate(old_order, 100, old_order)):
            event_manager(MagicMock(), conn, asyncio.Event())._update_dialog_pinned(conn, update, 100)
        assert conn.execute("SELECT pinned FROM dialogs WHERE dialog_id=101").fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite", [False, True])
async def test_complete_pin_publication_preserves_newer_raw_collection_changes(tmp_path: Path, rewrite: bool) -> None:
    from unittest.mock import MagicMock

    from mcp_telegram.delivered_update import DeliveredUpdate, delivered_update_context
    from mcp_telegram.observation_order import allocate_observation_order
    from sqlite_writer_helpers import event_manager

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    conn = _open_sync_db(db_path)
    try:
        conn.executemany("INSERT INTO dialogs(dialog_id,pinned) VALUES (?,?)", [(101, 1), (202, 0)])
        conn.execute("INSERT INTO dialog_directory_published_pins VALUES (0,101,0)")
        conn.commit()
    finally:
        conn.close()
    directory = CanonicalDialogDirectory(
        _FakeClient(
            [_pinned_response([_dialog(101, 8)]), _pinned_response(), _response([_dialog(101, 8), _dialog(202, 9)])]
        ),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        order = allocate_observation_order(conn)
        manager = event_manager(MagicMock(), conn, asyncio.Event())
        with delivered_update_context(DeliveredUpdate(order, 100, order)):
            if rewrite:
                manager._rewrite_pinned_dialogs(
                    conn,
                    types.UpdatePinnedDialogs(
                        order=[types.DialogPeer(peer=types.PeerUser(202))],
                        folder_id=None,
                    ),
                    100,
                )
            else:
                manager._update_dialog_pinned(
                    conn,
                    types.UpdateDialogPinned(
                        peer=types.DialogPeer(peer=types.PeerUser(202)),
                        pinned=True,
                        folder_id=None,
                    ),
                    100,
                )
    finally:
        conn.close()
    await _run_slices(directory, 2)
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute(
            "SELECT dialog_id FROM dialog_directory_published_pins WHERE folder_id=0 ORDER BY position"
        ).fetchall() == ([(202,)] if rewrite else [(202,), (101,)])
        assert conn.execute("SELECT dialog_id,pinned FROM dialogs ORDER BY dialog_id").fetchall() == [
            (101, int(not rewrite)),
            (202, 1),
        ]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_demand_slice_publishes_exact_selected_revision_in_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 1_000)
    shutdown = asyncio.Event()
    client = _FakeClient([_pinned_response()], account_id=123)
    directory = CanonicalDialogDirectory(client, db_path, shutdown, writer=_writer(db_path))
    await directory.bind_account_id(123)
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        status = adapter.status(1_000.0)
        assert status is not None and status.selected is not None
        assert status.selected.key.target == "directory"

        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))

        assert outcome.kind is SliceOutcomeKind.PROGRESSED
        assert outcome.selected == status.selected
        successor = adapter.status(1_000.0)
        assert successor is not None and successor.selected is not None
        assert outcome.committed_revision == successor.selected.revision
        assert conn.execute(
            "SELECT status,pinned_main_status,pinned_archive_status FROM dialog_directory_state"
        ).fetchone() == ("in_progress", "complete", "pending")
        assert len(client.requests) == 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_demand_slice_rejects_a_stale_selected_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 1_000)
    client = _FakeClient([_pinned_response()])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.bind_account_id(123)
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        status = adapter.status(1_000.0)
        assert status is not None and status.selected is not None
        with write_transaction(conn):
            conn.execute("UPDATE dialog_directory_state SET generation=generation+1 WHERE singleton=1")

        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))

        assert outcome.kind is SliceOutcomeKind.STALE
        assert client.requests == []
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_demand_slice_defers_an_exhausted_unbound_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 1_000)
    client = _FakeClient([_pinned_response()])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.bind_account_id(123)
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        status = adapter.status(1_000.0)
        assert status is not None and status.selected is not None

        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, attempts=1, selected=status.selected))

        assert outcome.kind is SliceOutcomeKind.DEFERRED
        assert client.requests == []
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_directory_demand_slice_reports_no_progress_when_owner_is_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: 1_000)
    shutdown = asyncio.Event()
    client = _FakeClient([_pinned_response()])
    directory = CanonicalDialogDirectory(client, db_path, shutdown, writer=_writer(db_path))
    await directory.bind_account_id(123)
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        status = adapter.status(1_000.0)
        assert status is not None and status.selected is not None
        shutdown.set()

        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))

        assert outcome.kind is SliceOutcomeKind.NO_PROGRESS
        assert client.requests == []
    finally:
        conn.close()


def test_scheduled_channel_permissions_distinguish_subscriber_admin_and_min() -> None:
    from mcp_telegram.dialog_directory import _scheduled_permission_signature

    common = {"id": 90, "title": "feed", "photo": types.ChatPhotoEmpty(), "date": None}
    subscriber = _scheduled_permission_signature(types.Channel(**common, broadcast=True))
    creator = _scheduled_permission_signature(types.Channel(**common, broadcast=True, creator=True))
    group = _scheduled_permission_signature(types.Channel(**common, megagroup=True))
    assert subscriber is not None and subscriber.startswith("1:0:0:0:")
    assert creator is not None and creator.startswith("1:1:")
    assert group is not None and group.startswith("0:0:0:0:")
    assert _scheduled_permission_signature(types.Channel(**common, broadcast=True, min=True)) is None


def test_directory_permissions_do_not_overwrite_denial_after_request_started(tmp_path: Path) -> None:
    path = tmp_path / "rights-race.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    directory = CanonicalDialogDirectory(_FakeClient([]), path, asyncio.Event(), writer=_writer(path))
    try:
        conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (-1000000000090,'channel')")
        conn.execute(
            "INSERT INTO scheduled_reconciliation_state(dialog_id,discovery_due_at,updated_at) VALUES (-1000000000090,1,1)"
        )
        conn.commit()
        directory._bind_account(conn, 99)
        with write_transaction(conn):
            directory._start_generation(conn, 1)
        with write_transaction(conn):
            conn.execute(
                "UPDATE scheduled_reconciliation_state SET acquisition_block='admin_required',dirty_generation=dirty_generation+1 "
                "WHERE dialog_id=-1000000000090"
            )
        with write_transaction(conn):
            directory._stage_facts(
                conn,
                1,
                (
                    RawDialogFact(
                        -1000000000090,
                        types.Channel(
                            id=90, title="feed", photo=types.ChatPhotoEmpty(), date=None, broadcast=True, creator=True
                        ),
                        _dialog(90, 8),
                        datetime(2026, 1, 1, tzinfo=UTC),
                    ),
                ),
                folder_id=None,
                account_id=99,
            )
            conn.execute(
                "UPDATE dialog_directory_state SET ordinary_status='complete',pinned_main_status='complete',"
                "pinned_archive_status='complete' WHERE singleton=1"
            )
            assert directory._publish_if_complete(conn, 1, 99)
        assert conn.execute(
            "SELECT acquisition_block FROM scheduled_reconciliation_state WHERE dialog_id=-1000000000090"
        ).fetchone() == ("admin_required",)
    finally:
        conn.close()


def test_directory_publishes_and_preserves_distinct_verified_dates(tmp_path: Path) -> None:
    path = tmp_path / "dates.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    directory = CanonicalDialogDirectory(_FakeClient([]), path, asyncio.Event(), writer=_writer(path))
    date = datetime(2020, 1, 1, tzinfo=UTC)
    channel = types.Channel(id=90, title="feed", photo=types.ChatPhotoEmpty(), date=date, broadcast=True)
    dialog_id = -1000000000090
    try:
        directory._bind_account(conn, 99)
        with write_transaction(conn):
            directory._start_generation(conn, 1)
            fact = RawDialogFact(dialog_id, channel, _dialog(90, 8), date)
            directory._stage_facts(conn, 1, (fact,), folder_id=None, account_id=99)
            channel.left = True
            directory._stage_facts(conn, 1, (fact,), folder_id=None, account_id=99)
            channel.min = True
            directory._stage_facts(conn, 1, (fact,), folder_id=None, account_id=99)
            conn.execute(
                "UPDATE dialog_directory_state SET ordinary_status='complete',pinned_main_status='complete',"
                "pinned_archive_status='complete' WHERE singleton=1"
            )
            assert directory._publish_if_complete(conn, 1, 99)
        assert conn.execute("SELECT joined_at,created_at FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
            int(date.timestamp()),
            int(date.timestamp()),
        )
    finally:
        conn.close()


def test_directory_dates_do_not_overwrite_newer_identity(tmp_path: Path) -> None:
    path = tmp_path / "dates-race.db"
    ensure_sync_schema(path)
    conn = _open_sync_db(path)
    directory = CanonicalDialogDirectory(_FakeClient([]), path, asyncio.Event(), writer=_writer(path))
    date = datetime(2020, 1, 1, tzinfo=UTC)
    channel = types.Channel(id=90, title="feed", photo=types.ChatPhotoEmpty(), date=date, broadcast=True)
    dialog_id = -1000000000090
    try:
        directory._bind_account(conn, 99)
        with write_transaction(conn):
            conn.execute("INSERT INTO dialogs(dialog_id,type) VALUES (?, 'channel')", (dialog_id,))
            directory._start_generation(conn, 1)
            directory._stage_facts(
                conn, 1, (RawDialogFact(dialog_id, channel, _dialog(90, 8), date),), folder_id=None, account_id=99
            )
            assert publish_dialog_identity(
                conn,
                dialog_id,
                DialogIdentityObservation(
                    dialog_id=dialog_id, name="newer", source="profile", observed_at=2, joined_at=1_700_000_000
                ),
                capture_identity_baseline(conn, dialog_id),
            )
            conn.execute(
                "UPDATE dialog_directory_state SET ordinary_status='complete',pinned_main_status='complete',"
                "pinned_archive_status='complete' WHERE singleton=1"
            )
            assert directory._publish_if_complete(conn, 1, 99)
        assert conn.execute("SELECT joined_at FROM dialogs WHERE dialog_id=?", (dialog_id,)).fetchone() == (
            1_700_000_000,
        )
    finally:
        conn.close()


async def test_directory_publication_offers_full_sync_only_after_completion(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient([_pinned_response(), _pinned_response(), _response([_dialog(1, 8)])], account_id=123)
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.bind_account_id(123)
    conn = _open_sync_db(db_path)
    offered: list[DemandKind] = []

    class Sink:
        def offer(self, kind: DemandKind) -> bool:
            assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
            offered.append(kind)
            return True

    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        adapter.bind_demand_sink(Sink())
        for index in range(3):
            status = adapter.status(time.time())
            assert status is not None and status.selected is not None
            await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
            assert offered == ([DemandKind.FULL_SYNC_PAGE] if index == 2 else [])
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_raw_directory_saved_message_retains_outgoing_direction(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    dialog = _dialog(100, 8)
    dialog.notify_settings = types.PeerNotifySettings(mute_until=datetime(2027, 1, 1, tzinfo=UTC))
    directory = CanonicalDialogDirectory(
        _FakeClient([_pinned_response(), _pinned_response(), _response([dialog])]),
        db_path,
        asyncio.Event(),
        writer=_writer(db_path),
    )
    await directory.bind_account_id(100)
    conn = _open_sync_db(db_path)
    try:
        with write_transaction(conn):
            conn.execute("INSERT INTO synced_dialogs(dialog_id,status) VALUES (100,'synced')")
            conn.execute("INSERT INTO full_history_enrollment(dialog_id,enabled,updated_at) VALUES (100,1,0)")
            conn.execute("INSERT INTO messages(dialog_id,message_id,sent_at,out) VALUES (100,8,1,1)")
    finally:
        conn.close()
    for _ in range(3):
        await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        assert conn.execute("SELECT out FROM messages WHERE dialog_id=100 AND message_id=8").fetchone() == (1,)
        order = cast(
            tuple[int] | None,
            conn.execute(
                "SELECT observation_order FROM message_observations WHERE dialog_id=100 AND message_id=8"
            ).fetchone(),
        )
        facts = conn.execute(
            "SELECT field,observation_order FROM dialog_fact_observations WHERE dialog_id=100 "
            "AND field IN ('archived','mute_until') ORDER BY field"
        ).fetchall()
        assert order is not None
        assert facts == [("archived", order[0]), ("mute_until", order[0])]
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["pinned", "ordinary"])
async def test_coordinator_retries_persisted_directory_pause(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from mcp_telegram.telegram_demand_coordinator import TelegramDemandCoordinator
    from tests.test_telegram_demand_coordinator import _adapters

    class FailingClient(_FakeClient):
        async def __call__(self, request: object) -> object:
            self.requests.append(request)
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    now = 1000.0
    monkeypatch.setattr("mcp_telegram.dialog_directory.time.time", lambda: now)
    prior = [_pinned_response(), _pinned_response(), _response([_dialog(1, 8)])]
    prefix = (
        [_pinned_response()]
        if phase == "pinned"
        else [_pinned_response(), _pinned_response(), _response([_dialog(2, 9)], terminal=False)]
    )
    suffix = [_pinned_response(), _response([_dialog(2, 10)])] if phase == "pinned" else [_response([_dialog(3, 10)])]
    client = FailingClient(prior + prefix + [OSError(), OSError()] + suffix)
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await _run_slices(directory, 3)
    now = 2000.0
    await _run_slices(directory, len(prefix))
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        adapters: dict[DemandKind, DurableDemandAdapter] = dict(_adapters())
        adapters[DemandKind.DIALOG_BOOTSTRAP] = adapter
        coordinator = TelegramDemandCoordinator(adapters, clock=lambda: now, monotonic_clock=lambda: now)
        progress: list[bool] = []
        coordinator.bind_canonical_progress(lambda: progress.append(True))
        for retry in range(2):
            coordinator.scan()
            assert DemandKind.DIALOG_BOOTSTRAP in coordinator.ready_kinds
            await coordinator._execute_slice(DemandKind.DIALOG_BOOTSTRAP)
            coordinator._active_kind = None
            assert conn.execute("SELECT observation_completed_at FROM dialog_directory_publication").fetchone() == (
                1000,
            )
            assert progress == []
            count = len(client.requests)
            row = cast(tuple[int | None] | None, conn.execute("SELECT retry_at FROM dialog_directory_state").fetchone())
            assert row is not None and row[0] is not None
            now = float(row[0] - 1)
            coordinator.scan()
            assert DemandKind.DIALOG_BOOTSTRAP not in coordinator.ready_kinds
            assert len(client.requests) == count
            now = float(row[0])
        coordinator.scan()
        assert DemandKind.DIALOG_BOOTSTRAP in coordinator.ready_kinds
        await coordinator._execute_slice(DemandKind.DIALOG_BOOTSTRAP)
        coordinator._active_kind = None
        if phase == "pinned":
            coordinator.scan()
            await coordinator._execute_slice(DemandKind.DIALOG_BOOTSTRAP)
        assert conn.execute("SELECT status FROM dialog_directory_state").fetchone() == ("complete",)
        assert conn.execute("SELECT observation_completed_at FROM dialog_directory_publication").fetchone() == (
            int(now),
        )
        requests = client.requests[len(prior) + len(prefix) :][:3]
        assert (
            len(
                {
                    (type(request), getattr(request, "offset_id", None), getattr(request, "folder_id", None))
                    for request in requests
                }
            )
            == 1
        )
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["pinned", "ordinary"])
async def test_directory_not_modified_reports_saved_retry(tmp_path: Path, phase: str) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    prefix = [] if phase == "pinned" else [_pinned_response(), _pinned_response()]
    client = _FakeClient([*prefix, types.messages.DialogsNotModified(count=1)])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.bind_account_id(100)
    await _run_slices(directory, len(prefix))
    conn = _open_sync_db(db_path)
    try:
        adapter = CanonicalDialogDirectoryDemandAdapter(directory, conn)
        status = adapter.status(time.time())
        assert status is not None and status.selected is not None
        outcome = await adapter.run_slice(RpcAttemptBudget(limit=1, selected=status.selected))
        assert outcome.kind is SliceOutcomeKind.RETRYABLE_FAILURE
        assert conn.execute("SELECT retry_at FROM dialog_directory_state").fetchone()[0] is not None
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_stale_directory_failure_does_not_save_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    ensure_sync_schema(db_path)
    client = _FakeClient([_pinned_response(), _pinned_response()])
    directory = CanonicalDialogDirectory(client, db_path, asyncio.Event(), writer=_writer(db_path))
    await directory.run_slice()
    conn = _open_sync_db(db_path)
    try:
        stale = directory._load_state(conn)
        await directory.run_slice()
        scope = client.capture_image_scope()
        assert scope is not None
        assert not directory._mark_source_incomplete(conn, stale, "stale", 100, scope)
        assert conn.execute("SELECT retry_at, reason FROM dialog_directory_state").fetchone() == (None, None)
    finally:
        conn.close()
