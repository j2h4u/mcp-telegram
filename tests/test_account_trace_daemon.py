from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jsonschema import validate
from telethon.tl.functions.channels import GetFullChannelRequest  # type: ignore[import-untyped]

from account_trace_fixtures import (
    make_channel_signature_evidence,
    open_trace_db,
    seed_channel_signature_message,
    seed_dialog,
    seed_entity,
    seed_message,
    seed_synced_dialog,
    seed_topic,
    seed_trace_fragment,
)
from mcp_telegram.access_lifecycle import restore_access_after_revalidation, set_access_lost
from mcp_telegram.account_trace_sqlite import (
    TraceMessageQueryRequest,
    build_evidence_query,
    coverage_fragments,
)
from mcp_telegram.daemon_account_trace import (
    DaemonAccountTraceDeps,
    DaemonAccountTraceService,
    _build_trace_coverage,
    _LoggerLike,
    _parse_trace_int,
    _parse_trace_time_bound_from_string,
    _TraceCoverageBuildRequest,
    _TraceCoverageFragmentUpsertRequest,
    _upsert_trace_coverage_fragment,
)
from mcp_telegram.daemon_api import DaemonAPIServer
from mcp_telegram.flood import FloodWaitKillSwitchStatus
from mcp_telegram.linked_chat_fact import invalidate_from_update
from mcp_telegram.models import (
    TraceCoverageGap,
    TraceCoverageSummary,
    TraceEvidenceItem,
    TraceResolvedAccount,
)
from mcp_telegram.pagination import (
    AccountTraceNavigationContext,
    AccountTraceNavigationRequest,
    AccountTraceNavigationToken,
    decode_account_trace_navigation,
    encode_account_trace_navigation,
)
from mcp_telegram.sync_transactions import write_transaction
from mcp_telegram.telegram_demand import AcquisitionKind
from mcp_telegram.telegram_rpc_consumers import DemandKind
from mcp_telegram.telegram_rpc_scheduler import TelegramRpcSource, current_rpc_scope
from mcp_telegram.tools import TOOL_REGISTRY
from mcp_telegram.tools._base import omit_none_mapping_values, structured_result
from mcp_telegram.tools.account_trace import TraceAccountMessages, _trace_structured_content, trace_account_messages
from tests.daemon_api_policy import make_daemon_api_policy
from tests.helpers import (
    LoudChannelProfilePort,
    LoudChatAvatarHistoryPort,
    LoudGroupProfilePort,
    LoudUserAvatarHistoryPort,
    LoudUserProfilePort,
)
from tests.sqlite_writer_helpers import inline_writer


@pytest.fixture()
def trace_server(tmp_path: Path) -> Iterator[tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock]]:
    conn = open_trace_db(tmp_path)
    client = AsyncMock()
    server = DaemonAPIServer(
        conn,
        client,
        lambda _reason: asyncio.Event().set(),
        writer=inline_writer(conn),
        channel_profile_port=LoudChannelProfilePort(),
        group_profile_port=LoudGroupProfilePort(),
        user_profile_port=LoudUserProfilePort(),
        user_avatar_history_port=LoudUserAvatarHistoryPort(),
        chat_avatar_history_port=LoudChatAvatarHistoryPort(),
        policy=make_daemon_api_policy(),
    )
    server.self_id = 101
    try:
        yield server, conn, client
    finally:
        conn.close()


@pytest.fixture()
def trace_service(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
) -> DaemonAccountTraceService:
    server, conn, client = trace_server
    return DaemonAccountTraceService(
        DaemonAccountTraceDeps(
            conn=conn,
            writer=server._writer,
            client=client,
            resolve_dialog_id=server._resolve_dialog_id,
            self_id=server.self_id,
            logger=cast(_LoggerLike, logging.getLogger("test")),
            rid=lambda: "",
        ),
    )


def _dict(value: object) -> dict[str, object]:
    return cast(dict[str, object], value)


def _forbid_trace_acquisition(client: AsyncMock) -> None:
    client.side_effect = AssertionError("Observed trace must not acquire Telegram facts")
    cast(AsyncMock, client.get_entity).side_effect = AssertionError("Observed trace must not resolve peers")
    cast(AsyncMock, client.iter_messages).side_effect = AssertionError("Observed trace must not fetch messages")


@pytest.mark.asyncio
async def test_rich_evidence_budget_continues_after_last_emitted_message(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    rich = {
        "_": "RichMessage",
        "blocks": [
            {"_": "PageBlockParagraph", "text": {"_": "TextPlain", "text": "x" * 140_000}},
            {"_": "PageBlockPhoto", "photo_id": 123},
        ],
    }
    for message_id in (1, 2, 3):
        seed_message(conn, dialog_id=-100123, message_id=message_id, sent_at=message_id, sender_id=101)
        conn.execute(
            "UPDATE messages SET rich_message=? WHERE dialog_id=-100123 AND message_id=?",
            (json.dumps(rich), message_id),
        )
    conn.commit()
    request: dict[str, object] = {"exact_account_id": 101, "exact_dialog_id": -100123, "limit": 3}
    seen = []
    for _ in range(3):
        page = _dict((await trace_service._trace_account_messages(request))["data"])
        evidence = [item for group in cast(list[dict], page["groups"]) for item in group["evidence"]]
        seen.extend(item["message_id"] for item in evidence)
        assert all(item["rich_message"] == rich for item in evidence)
        assert all(item["rich_media_reference_gaps"]["missing_photo_ids"] == [123] for item in evidence)
        if not page["next_navigation"]:
            break
        assert _dict(page["provenance"])["response_budget_truncated"] is True
        rendered = _trace_structured_content(
            copy.deepcopy(page), TraceAccountMessages(exact_account_id=101, exact_dialog_id=-100123, limit=3)
        )
        assert any(warning["kind"] == "response_budget" for warning in cast(list[dict], rendered["warnings"]))
        request["navigation"] = page["next_navigation"]
    assert seen == [3, 2, 1]


@pytest.mark.asyncio
async def test_trace_composition_evidence_preserves_captured_and_unknown_facts(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    for message_id in (1, 2, 3):
        seed_message(conn, dialog_id=-100123, message_id=message_id, sent_at=message_id, sender_id=101)
    conn.execute(
        "UPDATE messages SET rich_message=?, formatting_text=?, formatting_entities=? WHERE message_id=2",
        ('{"_":"RichMessage","blocks":[]}', "😀", '[{"_":"MessageEntityBold","offset":0,"length":2}]'),
    )
    conn.execute("UPDATE messages SET rich_message='null', formatting_entities='[]' WHERE message_id=3")
    conn.commit()
    page = _dict(
        (
            await trace_service._trace_account_messages(
                {"exact_account_id": 101, "exact_dialog_id": -100123, "limit": 3}
            )
        )["data"]
    )
    items = {item["message_id"]: item for group in cast(list[dict], page["groups"]) for item in group["evidence"]}
    assert items[1]["rich_message_status"] == "unknown"
    assert "rich_media_reference_gaps" not in items[1]
    assert items[1]["formatting_entities"] is None
    assert items[2]["rich_message_status"] == "complete"
    assert items[2]["rich_media_reference_gaps"] == {"missing_photo_ids": [], "missing_document_ids": []}
    assert items[2]["formatting_text"] == "😀"
    assert items[2]["formatting_entities"][0]["length"] == 2
    assert items[3]["rich_message_status"] == "absent"
    assert "rich_media_reference_gaps" not in items[3]
    assert items[3]["formatting_entities"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", ["", 0, False, [], {}])
@pytest.mark.parametrize("goal", ["observed", "best_effort_visible"])
async def test_trace_rejects_invalid_navigation_before_resolution(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    navigation: object,
    goal: str,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    before = list(conn.iterdump())
    result = await trace_service._trace_account_messages(
        {"account": "@missing", "navigation": navigation, "coverage_goal": goal}
    )
    assert result["error"] == "invalid_navigation"
    assert result["ok"] is False
    assert list(conn.iterdump()) == before
    assert client.mock_calls == []


@pytest.mark.asyncio
async def test_mcp_trace_rejects_empty_navigation_on_unknown_channel(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice Example")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_channel_signature_message(conn, dialog_id=-100123, message_id=1, sent_at=1, signature="Alice Example")
    conn.commit()

    async def forward(**kwargs: object) -> dict[str, object]:
        return await trace_service._trace_account_messages(kwargs)

    @asynccontextmanager
    async def connection() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(trace_account_messages=forward)

    before = list(conn.iterdump())
    with patch("mcp_telegram.tools.account_trace.daemon_connection", new=connection):
        result = await trace_account_messages(
            TraceAccountMessages(exact_account_id=101, exact_dialog_id=-100123, navigation="")
        )
    assert result.is_error is True
    assert "invalid_navigation" in str(result.content)
    assert list(conn.iterdump()) == before
    assert client.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_evidence", [False, True])
@pytest.mark.parametrize("goal", [None, "observed"])
async def test_known_link_scope_counts_missing_discussion_and_keeps_coverage_on_continuation(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    has_evidence: bool,
    goal: str | None,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice Example")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    conn.execute("UPDATE dialogs SET linked_chat_id=-100456, linked_chat_resolved_at=1 WHERE dialog_id=-100123")
    if has_evidence:
        for message_id in (1, 2):
            seed_channel_signature_message(
                conn, dialog_id=-100123, message_id=message_id, sent_at=message_id, signature="Alice Example"
            )
    conn.commit()
    req: dict[str, object] = {"exact_account_id": 101, "exact_dialog_id": -100123, "limit": 1}
    if goal is not None:
        req["coverage_goal"] = goal
    before = list(conn.iterdump())
    first = _dict((await trace_service._trace_account_messages(req))["data"])
    coverage = _dict(first["coverage"])
    assert coverage["dialogs_considered"] == 2
    assert coverage["dialogs_with_gaps"] == 1
    assert coverage["state"] == ("partial" if has_evidence else "unknown")
    assert {gap["dialog_id"] for gap in cast(list[dict], first["gaps"]) if gap["kind"] == "dialog_not_synced"} == {
        -100456
    }
    assert bool(first["groups"]) == has_evidence
    assert list(conn.iterdump()) == before
    if has_evidence:
        req["navigation"] = first["next_navigation"]
        assert isinstance(req["navigation"], str)
        conn.execute("UPDATE dialogs SET linked_chat_id=-100999, linked_chat_resolved_at=2 WHERE dialog_id=-100123")
        conn.commit()
        before = list(conn.iterdump())
        second = _dict((await trace_service._trace_account_messages(req))["data"])
        assert _dict(second["coverage"])["dialogs_considered"] == 2
        assert _dict(second["coverage"])["state"] == "partial"
        assert {gap["dialog_id"] for gap in cast(list[dict], second["gaps"]) if gap["kind"] == "dialog_not_synced"} == {
            -100456
        }
        assert list(conn.iterdump()) == before
    assert client.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [None, "observed"])
@pytest.mark.parametrize("account", ["@missing", "https://t.me/missing"])
async def test_observed_unknown_username_is_local_unknown(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    goal: str | None,
    account: str,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    before = list(conn.iterdump())
    req: dict[str, object] = {"account": account}
    if goal is not None:
        req["coverage_goal"] = goal
    result = await trace_service._trace_account_messages(req)
    assert result["ok"] is True
    data = _dict(result["data"])
    assert _dict(data["resolved_account"])["resolution_source"] == "username_not_in_local_archive"
    assert _dict(data["coverage"])["state"] == "unknown"
    assert "does not establish Telegram absence" in str(cast(list[dict], data["gaps"])[0]["detail"])
    assert list(conn.iterdump()) == before
    assert client.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [None, "observed"])
@pytest.mark.parametrize("link_state", ["unknown", "known_none", "known_link"])
async def test_observed_channel_scope_reads_retained_facts_without_writes(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    goal: str | None,
    link_state: str,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice Example", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_dialog(conn, dialog_id=-100456, name="Discussion", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_synced_dialog(conn, dialog_id=-100456)
    if link_state != "unknown":
        conn.execute(
            "UPDATE dialogs SET linked_chat_id=?, linked_chat_resolved_at=1 WHERE dialog_id=-100123",
            (-100456 if link_state == "known_link" else None,),
        )
    for message_id in (1, 2):
        seed_channel_signature_message(
            conn, dialog_id=-100123, message_id=message_id, sent_at=message_id, signature="Alice Example"
        )
    seed_message(conn, dialog_id=-100456, message_id=3, sent_at=3, sender_id=101)
    conn.commit()
    req: dict[str, object] = {"exact_account_id": 101, "exact_dialog_id": -100123, "view": "messages", "limit": 1}
    if goal is not None:
        req["coverage_goal"] = goal
    before = list(conn.iterdump())
    first = await trace_service._trace_account_messages(req)
    data = _dict(first["data"])
    evidence = cast(list[dict], cast(list[dict], data["groups"])[0]["evidence"])
    assert evidence[0]["dialog_id"] == (-100456 if link_state == "known_link" else -100123)
    gaps = cast(list[dict], data["gaps"])
    assert any(gap["kind"] == "linked_chat_unknown" for gap in gaps) == (link_state == "unknown")
    assert _dict(data["provenance"])["local_cache_writes"] == 0
    assert list(conn.iterdump()) == before
    projected = _trace_structured_content(dict(data), TraceAccountMessages(exact_account_id=101, view="messages"))
    projected = cast(dict[str, object], omit_none_mapping_values(structured_result(projected).structured_content))
    validate(projected, cast(dict[str, object], TOOL_REGISTRY["trace_account_messages"].output_schema))
    assert any(warning["kind"] == "linked_chat_unknown" for warning in cast(list[dict], projected["warnings"])) == (
        link_state == "unknown"
    )
    navigation = data["next_navigation"]
    assert isinstance(navigation, str)
    # New linkage between pages must not widen or replace the captured scope.
    conn.execute("UPDATE dialogs SET linked_chat_id=-100999, linked_chat_resolved_at=2 WHERE dialog_id=-100123")
    conn.commit()
    before = list(conn.iterdump())
    req["navigation"] = navigation
    second = _dict((await trace_service._trace_account_messages(req))["data"])
    second_evidence = cast(list[dict], cast(list[dict], second["groups"])[0]["evidence"])
    assert second_evidence[0]["dialog_id"] == -100123
    assert second_evidence[0]["message_id"] == (2 if link_state == "known_link" else 1)
    assert any(gap["kind"] == "linked_chat_unknown" for gap in cast(list[dict], second["gaps"])) == (
        link_state == "unknown"
    )
    assert list(conn.iterdump()) == before
    assert client.mock_calls == []


@pytest.mark.asyncio
async def test_retained_account_names_survive_ttl_but_actual_clears_do_not(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=123, name="Alice Example", updated_at=1)
    conn.commit()
    result = await trace_service._resolve_trace_account({"account": "Alice Example"})
    assert result["account_id"] == 123
    conn.execute("UPDATE entities SET name=NULL, name_normalized=NULL, username=NULL WHERE id=123")
    conn.commit()
    result = await trace_service._resolve_trace_account({"account": "Alice Example"})
    assert result["confidence"] == "unresolved"
    assert client.mock_calls == []


@pytest.mark.asyncio
async def test_account_trace_entrypoint_sets_rpc_source(
    trace_service: DaemonAccountTraceService,
) -> None:
    observed: list[tuple[TelegramRpcSource, DemandKind, AcquisitionKind | None]] = []

    async def implementation(_req: dict) -> dict[str, object]:
        scope = current_rpc_scope()
        assert scope.demand_kind is not None
        observed.append((scope.source, scope.demand_kind, scope.acquisition_kind))
        return {"ok": True}

    trace_service._trace_account_messages_impl = implementation  # type: ignore[method-assign]
    assert await trace_service._trace_account_messages({}) == {"ok": True}
    assert observed == [(TelegramRpcSource.ACCOUNT_TRACE, DemandKind.ACCOUNT_TRACE_PAGE, None)]


def test_trace_typed_dict_contracts_are_importable() -> None:
    resolved: TraceResolvedAccount = {
        "confidence": "resolved",
        "account_id": 101,
        "display_name": "Alice Example",
        "username": "alice",
        "candidate_ids": [],
        "display_aliases": ["Alice Example", "alice"],
        "resolution_source": "entities",
    }
    evidence = cast(TraceEvidenceItem, make_channel_signature_evidence())
    coverage: TraceCoverageSummary = {
        "state": "partial",
        "observed_message_count": 1,
        "dialogs_considered": 1,
        "dialogs_considered_basis": "evidence_related",
        "dialogs_with_hits": 1,
        "dialogs_with_gaps": 0,
        "as_of": 1_700_000_000,
    }
    gap: TraceCoverageGap = {
        "kind": "observed_zero",
        "severity": "info",
        "detail": "No authored-message evidence in considered coverage.",
    }

    assert resolved["confidence"] == "resolved"
    assert evidence["evidence_kind"] == "authored_message"
    assert evidence["authorship_basis"] == "post_author_signature"
    assert evidence["author_signature"] == "Alice Example"
    assert coverage["state"] == "partial"
    assert gap["severity"] == "info"


def test_account_trace_navigation_roundtrip() -> None:
    token = encode_account_trace_navigation(
        AccountTraceNavigationRequest(
            target_user_id=101,
            sent_at=1_700_000_001,
            dialog_id=-100123,
            message_id=55,
            group_by="timeline",
            exact_dialog_id=-100123,
            exact_topic_id=7,
            sent_after="2024-01-01T00:00:00Z",
            sent_before="2024-02-01T00:00:00Z",
        )
    )
    decoded = decode_account_trace_navigation(
        token,
        AccountTraceNavigationContext(
            expected_target_user_id=101,
            expected_group_by="timeline",
            expected_exact_dialog_id=-100123,
            expected_exact_topic_id=7,
            expected_sent_after="2024-01-01T00:00:00Z",
            expected_sent_before="2024-02-01T00:00:00Z",
        ),
    )

    assert decoded == AccountTraceNavigationToken(
        target_user_id=101,
        sent_at=1_700_000_001,
        dialog_id=-100123,
        message_id=55,
        group_by="timeline",
        exact_dialog_id=-100123,
        exact_topic_id=7,
        sent_after="2024-01-01T00:00:00Z",
        sent_before="2024-02-01T00:00:00Z",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" 1700000000 ", 1_700_000_000),
        ("2023-11-14T22:13:20Z", 1_700_000_000),
        ("2023-11-14T22:13:20", 1_700_000_000),
        ("", None),
        ("   ", None),
        ("not-a-time", None),
    ],
)
def test_parse_trace_time_bound_from_string(value: str, expected: int | None) -> None:
    assert _parse_trace_time_bound_from_string(value) == expected


def test_account_trace_navigation_rejects_target_mismatch() -> None:
    token = encode_account_trace_navigation(
        AccountTraceNavigationRequest(
            target_user_id=101,
            sent_at=1,
            dialog_id=2,
            message_id=3,
            group_by="dialog",
        )
    )

    with pytest.raises(ValueError, match="account 101, not 202"):
        decode_account_trace_navigation(
            token,
            AccountTraceNavigationContext(
                expected_target_user_id=202,
                expected_group_by="dialog",
            ),
        )


def test_account_trace_navigation_rejects_topic_scope_mismatch() -> None:
    token = encode_account_trace_navigation(
        AccountTraceNavigationRequest(
            target_user_id=101,
            sent_at=1,
            dialog_id=2,
            message_id=3,
            group_by="timeline",
            exact_topic_id=8,
        )
    )

    with pytest.raises(ValueError, match="topic scope 8, not 9"):
        decode_account_trace_navigation(
            token,
            AccountTraceNavigationContext(
                expected_target_user_id=101,
                expected_group_by="timeline",
                expected_exact_topic_id=9,
            ),
        )


@pytest.mark.parametrize("exact_dialog_id", [True, False, 0])
async def test_trace_raw_selector_rejects_boolean_and_zero_ids(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    exact_dialog_id: object,
) -> None:
    server, _conn, _client = trace_server

    result = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "exact_dialog_id": exact_dialog_id,
        }
    )

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"


@pytest.mark.parametrize("dialog", ["0", "+0", "-0"])
async def test_trace_raw_selector_rejects_zero_strings(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    dialog: str,
) -> None:
    server, _conn, _client = trace_server

    result = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "dialog": dialog,
        }
    )

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"


async def test_trace_raw_conflicting_selector_does_not_prefer_exact_id(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=222, name="Exact Scope")
    seed_message(conn, dialog_id=222, message_id=1, sent_at=1, sender_id=101)
    conn.commit()

    result = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "exact_dialog_id": 222,
            "dialog": "Contradictory Scope",
        }
    )

    assert result["ok"] is False
    assert result["error"] == "invalid_dialog_selector"
    assert "data" not in result


async def test_trace_ambiguous_dialog_fails_before_evidence_query(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
) -> None:
    server, conn, client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=303, name="Twin Trace")
    seed_dialog(conn, dialog_id=404, name="Twin Trace")
    seed_message(conn, dialog_id=303, message_id=1, sent_at=1, sender_id=101)
    conn.commit()
    client.get_entity = AsyncMock(side_effect=ValueError("not found"))

    async def empty_dialogs():
        if False:
            yield None

    client.iter_dialogs = MagicMock(return_value=empty_dialogs())

    result = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "dialog": "Twin Trace",
        }
    )

    assert result["ok"] is False
    assert result["error"] == "ambiguous_dialog"
    candidates = cast(list[dict[str, object]], result["candidates"])
    assert {303, 404} <= {candidate["entity_id"] for candidate in candidates}
    assert "data" not in result


async def test_trace_numeric_dialog_navigation_scope_remains_stable(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=505, name="Numeric Scope")
    seed_synced_dialog(conn, dialog_id=505)
    seed_message(conn, dialog_id=505, message_id=1, sent_at=1, sender_id=101)
    seed_message(conn, dialog_id=505, message_id=2, sent_at=2, sender_id=101)
    conn.commit()

    first = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "dialog": "505",
            "limit": 1,
        }
    )
    assert first["ok"] is True
    first_data = _dict(first["data"])
    navigation = first_data["next_navigation"]
    assert isinstance(navigation, str)

    second = await server._dispatch(
        {
            "method": "trace_account_messages",
            "exact_account_id": 101,
            "dialog": "505",
            "limit": 1,
            "navigation": navigation,
        }
    )

    assert second["ok"] is True
    bounds = _dict(_dict(second["data"])["provenance"])["coverage_bounds"]
    assert _dict(bounds)["exact_dialog_id"] == 505


def test_account_trace_navigation_rejects_time_bound_mismatch() -> None:
    token = encode_account_trace_navigation(
        AccountTraceNavigationRequest(
            target_user_id=101,
            sent_at=1,
            dialog_id=2,
            message_id=3,
            group_by="timeline",
            sent_after="2024-01-01T00:00:00Z",
        )
    )

    with pytest.raises(ValueError, match="sent_after"):
        decode_account_trace_navigation(
            token,
            AccountTraceNavigationContext(
                expected_target_user_id=101,
                expected_group_by="timeline",
                expected_sent_after="2024-01-02T00:00:00Z",
            ),
        )


def test_trace_fragment_fixture_uses_dialog_level_topic_sentinel(tmp_path: Path) -> None:
    conn = open_trace_db(tmp_path)
    try:
        seed_topic(conn, dialog_id=-100123, topic_id=1, title="General")
        seed_trace_fragment(
            conn,
            target_user_id=101,
            dialog_id=-100123,
            topic_id=0,
            status="pending",
        )
        conn.commit()

        topic_rows = cast(
            list[tuple[int]], conn.execute("SELECT topic_id FROM topic_metadata WHERE dialog_id = -100123").fetchall()
        )
        real_topic_ids = [row[0] for row in topic_rows]
        fragment = cast(
            tuple[int, str, int, int] | None,
            conn.execute(
                """
            SELECT topic_id, status, created_at, updated_at
            FROM trace_coverage_fragments
            WHERE target_user_id = 101 AND dialog_id = -100123
            """
            ).fetchone(),
        )

        assert real_topic_ids == [1]
        assert 0 not in real_topic_ids
        assert fragment == (0, "pending", 1_700_000_000, 1_700_000_000)
    finally:
        conn.close()


def test_trace_coverage_counts_access_lost_as_gap(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    conn.commit()

    coverage = _build_trace_coverage(
        _TraceCoverageBuildRequest(conn=conn, target_user_id=101, rows=[], coverage_goal="best_effort_visible")
    )

    assert coverage["state"] == "partial"
    assert coverage["dialogs_considered"] == 1
    assert coverage["dialogs_considered_basis"] == "evidence_or_fragments_or_access_lost"
    assert coverage["dialogs_with_gaps"] == 1


def test_trace_observed_coverage_ignores_unrelated_historical_failures(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    seed_synced_dialog(conn, dialog_id=-100124, status="synced")
    conn.commit()
    with write_transaction(conn):
        _upsert_trace_coverage_fragment(
            _TraceCoverageFragmentUpsertRequest(
                conn=conn,
                target_user_id=101,
                dialog_id=-100125,
                status="flood_wait",
                next_retry_at=1_700_000_120,
            )
        )
    conn.commit()

    coverage = _build_trace_coverage(
        _TraceCoverageBuildRequest(
            conn=conn,
            target_user_id=101,
            rows=[{"dialog_id": -100124}],
            coverage_goal="observed",
        )
    )

    assert coverage == {
        "state": "complete",
        "observed_message_count": 1,
        "dialogs_considered": 1,
        "dialogs_considered_basis": "returned_evidence_dialogs",
        "dialogs_with_hits": 1,
        "dialogs_with_gaps": 0,
        "as_of": coverage["as_of"],
    }


def test_trace_coverage_marks_fragment_and_own_only_partial(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_synced_dialog(conn, dialog_id=-100123, status="fragment")
    seed_synced_dialog(conn, dialog_id=-100124, status="own_only")
    conn.commit()

    fragment_coverage = _build_trace_coverage(
        _TraceCoverageBuildRequest(conn=conn, target_user_id=101, rows=[], exact_dialog_id=-100123)
    )
    own_only_coverage = _build_trace_coverage(
        _TraceCoverageBuildRequest(conn=conn, target_user_id=101, rows=[], exact_dialog_id=-100124)
    )

    assert fragment_coverage["state"] == "partial"
    assert fragment_coverage["dialogs_considered"] == 1
    assert own_only_coverage["state"] == "partial"
    assert own_only_coverage["dialogs_considered"] == 1


def test_trace_coverage_exact_dialog_scope_counts_only_that_dialog(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_synced_dialog(conn, dialog_id=-100123, status="synced")
    seed_synced_dialog(conn, dialog_id=-100124, status="synced")
    conn.commit()

    coverage = _build_trace_coverage(
        _TraceCoverageBuildRequest(conn=conn, target_user_id=101, rows=[], exact_dialog_id=-100123)
    )

    assert coverage["state"] == "complete"
    assert coverage["dialogs_considered"] == 1
    assert coverage["dialogs_considered_basis"] == "exact_dialog_scope"


def test_trace_coverage_unscoped_zero_hit_does_not_count_every_synced_dialog(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_synced_dialog(conn, dialog_id=-100123, status="synced")
    seed_synced_dialog(conn, dialog_id=-100124, status="synced")
    conn.commit()

    coverage = _build_trace_coverage(_TraceCoverageBuildRequest(conn=conn, target_user_id=101, rows=[]))

    assert coverage["state"] == "unknown"
    assert coverage["dialogs_considered"] == 0
    assert coverage["dialogs_considered_basis"] == "none"


def test_trace_fragment_helpers_preserve_created_at_and_store_retry(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server

    conn.commit()
    with write_transaction(conn):
        _upsert_trace_coverage_fragment(
            _TraceCoverageFragmentUpsertRequest(
                conn=conn,
                target_user_id=101,
                dialog_id=-100123,
                status="flood_wait",
                next_retry_at=1_700_000_120,
                last_error="TelegramRpcThrottled:120",
                now=1_700_000_000,
            )
        )
    conn.commit()
    with write_transaction(conn):
        _upsert_trace_coverage_fragment(
            _TraceCoverageFragmentUpsertRequest(
                conn=conn,
                target_user_id=101,
                dialog_id=-100123,
                status="complete",
                now=1_700_000_060,
            )
        )
    conn.commit()

    fragments = coverage_fragments(conn, target_user_id=101)

    assert len(fragments) == 1
    assert fragments[0]["topic_id"] == 0
    assert fragments[0]["status"] == "complete"
    assert fragments[0]["created_at"] == 1_700_000_000
    assert fragments[0]["updated_at"] == 1_700_000_060


def test_mark_dialog_for_sync_tool_exists_for_trace_gap_action() -> None:
    assert "mark_dialog_for_sync" in TOOL_REGISTRY


@pytest.mark.asyncio
async def test_resolve_trace_exact_account_id_from_entities(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=123, name="Alice Example", username="alice")
    conn.commit()

    result = await trace_service._resolve_trace_account({"exact_account_id": 123})

    assert result["confidence"] == "resolved"
    assert result["account_id"] == 123
    assert result["username"] == "alice"
    assert result["resolution_source"] == "entities_exact_id"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False, 0, -1, 9_223_372_036_854_775_808, "123"])
async def test_trace_rejects_invalid_exact_account_id_before_resolution(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    value: object,
) -> None:
    _server, _conn, client = trace_server

    result = await trace_service._trace_account_messages({"exact_account_id": value})

    assert result["ok"] is False
    assert result["error"] == "invalid_exact_account_id"
    assert "Action:" in str(result["message"])
    client.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_trace_unknown_numeric_does_not_call_client(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, _conn, client = trace_server

    result = await trace_service._resolve_trace_account({"account": "123"})

    assert result["confidence"] == "unresolved"
    assert result["resolution_source"] == "unresolved_numeric_id"
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("account", ["alice", "@ALICE", "https://t.me/alice"])
async def test_resolve_trace_username_local_entity_path(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    account: str,
) -> None:
    server, conn, client = trace_server
    seed_entity(conn, entity_id=123, name="Alice Example", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Group", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_message(conn, dialog_id=-100123, message_id=42, sent_at=10, sender_id=123)
    conn.commit()

    response = await trace_service._trace_account_messages(
        {"account": account, "exact_dialog_id": -100123, "view": "messages"}
    )
    data = _dict(response["data"])
    result = _dict(data["resolved_account"])

    assert result["confidence"] == "resolved"
    assert result["account_id"] == 123
    assert result["resolution_source"] == "entities_username"
    evidence = [item for group in cast(list[dict], data["groups"]) for item in group["evidence"]]
    assert [item["message_id"] for item in evidence] == [42]
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("account", ["alice", "@ALICE", "https://t.me/alice"])
async def test_trace_username_collision_does_not_acquire_or_return_evidence(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    account: str,
) -> None:
    _server, conn, client = trace_server
    seed_entity(conn, entity_id=123, name="Alice One", username="alice")
    seed_entity(conn, entity_id=124, name="Alice Two", username="ALICE")
    conn.commit()

    response = await trace_service._trace_account_messages(
        {"account": account, "coverage_goal": "best_effort_visible", "view": "messages"}
    )
    data = _dict(response["data"])
    resolved = _dict(data["resolved_account"])
    assert resolved["confidence"] == "ambiguous"
    assert resolved["candidate_ids"] == [123, 124]
    assert resolved["resolution_source"] == "entities_username_candidates"
    assert cast(list[dict], data["gaps"])[0]["kind"] == "account_ambiguous"
    assert not data["groups"]
    client.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_trace_username_lookup_upserts_user(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, client = trace_server
    client.return_value = SimpleNamespace(
        users=[
            SimpleNamespace(
                id=123,
                first_name="Alice",
                last_name="Example",
                username="alice",
                bot=False,
            )
        ]
    )

    response = await trace_service._trace_account_messages(
        {"account": "@alice", "coverage_goal": "best_effort_visible"}
    )
    assert response["ok"] is True
    result = _dict(_dict(response["data"])["resolved_account"])

    assert result["confidence"] == "resolved"
    assert result["account_id"] == 123
    assert result["resolution_source"] == "telegram_username_lookup"
    assert client.await_count == 1
    row = cast(
        tuple[int, str, str] | None, conn.execute("SELECT id, name, username FROM entities WHERE id = 123").fetchone()
    )
    assert row is not None
    assert tuple(row) == (123, "Alice Example", "alice")


@pytest.mark.asyncio
async def test_resolve_trace_username_lookup_failure_is_structured(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, _conn, client = trace_server
    client.side_effect = RuntimeError("not visible")

    result = await trace_service._resolve_trace_account(
        {"account": "https://t.me/alice"}, coverage_goal="best_effort_visible"
    )

    assert result["confidence"] == "unresolved"
    assert result["resolution_source"] == "telegram_username_lookup_failed"
    assert client.await_count == 1


@pytest.mark.asyncio
async def test_resolve_trace_fuzzy_ambiguous_returns_candidate_ids(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    now = int(time.time())
    seed_entity(conn, entity_id=123, name="Alex One", username="alex1", updated_at=now)
    seed_entity(conn, entity_id=124, name="Alex Two", username="alex2", updated_at=now)
    conn.commit()

    result = await trace_service._resolve_trace_account({"account": "Alex"})

    assert result["confidence"] == "ambiguous"
    assert result["resolution_source"] == "entities_fuzzy_candidates"
    assert set(result["candidate_ids"]) == {123, 124}


@pytest.mark.asyncio
async def test_trace_unresolved_account_returns_structured_gap(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, _conn, _client = trace_server

    result = _dict(await trace_service._trace_account_messages({"account": "123"}))
    data = _dict(result["data"])

    assert result["ok"] is True
    assert cast(list[dict[str, object]], data["gaps"])[0]["kind"] == "account_unresolved"
    assert _dict(data["provenance"])["query_basis"] == "effective_sender_id_or_post_author_signature"


@pytest.mark.asyncio
async def test_trace_ambiguous_account_gap_has_candidate_ids(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    now = int(time.time())
    seed_entity(conn, entity_id=123, name="Alex One", username="alex1", updated_at=now)
    seed_entity(conn, entity_id=124, name="Alex Two", username="alex2", updated_at=now)
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"account": "Alex"}))
    data = _dict(result["data"])

    gap = cast(dict[str, object], cast(list[dict[str, object]], data["gaps"])[0])
    assert gap["kind"] == "account_ambiguous"
    next_action = cast(dict[str, object], gap["next_action"])
    assert next_action["argument"] == "exact_account_id"
    assert set(cast(list[int], next_action["candidate_ids"])) == {123, 124}


def test_trace_query_uses_effective_sender_topic_and_signature_params() -> None:
    sql, params = build_evidence_query(
        TraceMessageQueryRequest(
            target_user_id=101,
            self_id=101,
            limit=51,
            post_author_aliases=["Alice Example", "alice"],
            exact_dialog_id=-100123,
            exact_topic_id=5,
            sent_after_ts=1_700_000_000,
            sent_before_ts=1_700_100_000,
        )
    )

    assert "CASE WHEN m.is_service = 1 THEN NULL" in sql
    assert "sender_id = :target_user_id" in sql
    assert "sender_id IS NULL" in sql
    assert "m.forum_topic_id = :exact_topic_id" in sql
    assert "m.post_author AS author_signature" in sql
    assert "post_author IN (:post_author_alias_0, :post_author_alias_1)" in sql
    assert "ORDER BY m.sent_at DESC, m.dialog_id DESC, m.message_id DESC" in sql
    assert params["self_id"] == 101
    assert params["target_user_id"] == 101
    assert params["limit"] == 51
    assert params["exact_dialog_id"] == -100123
    assert params["exact_topic_id"] == 5
    assert params["sent_after"] == 1_700_000_000
    assert params["sent_before"] == 1_700_100_000


@pytest.mark.asyncio
async def test_dispatch_routes_trace_account_messages(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    conn.commit()

    result = _dict(await server._dispatch({"method": "trace_account_messages", "exact_account_id": 101}))
    data = _dict(result["data"])

    assert result["ok"] is True
    assert _dict(data["resolved_account"])["account_id"] == 101


@pytest.mark.asyncio
async def test_trace_includes_outgoing_dm_effective_sender(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=222, name="Alice", dialog_type="User")
    seed_synced_dialog(conn, dialog_id=222)
    seed_message(
        conn,
        dialog_id=222,
        message_id=10,
        sent_at=1_700_000_010,
        text="outgoing dm",
        sender_id=None,
        out=1,
    )
    conn.commit()

    server._ready = True
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    result, _, _ = await server._handle_client_line(
        b'{"method":"trace_account_messages","exact_account_id":101,"limit":10}', "", None
    )
    result = _dict(result)
    data = _dict(result["data"])

    evidence = cast(list[dict[str, object]], cast(list[dict[str, object]], data["groups"])[0]["evidence"])
    assert evidence[0]["message_id"] == 10
    assert evidence[0]["effective_sender_id"] == 101
    assert evidence[0]["authorship_basis"] == "effective_sender_id"


@pytest.mark.asyncio
async def test_trace_time_bounds_preserve_fractional_and_offset_semantics(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Group", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123)
    for second in range(3):
        seed_message(
            conn, dialog_id=-100123, message_id=second + 1, sent_at=1704067200 + second, sender_id=101, text=str(second)
        )
    conn.commit()
    request = {
        "exact_account_id": 101,
        "sent_after": "2024-01-01T01:00:00.1+01:00",
        "sent_before": "2024-01-01T00:00:02Z",
    }
    result = _dict(await trace_service._trace_account_messages(request))
    groups = cast(list[dict[str, object]], _dict(result["data"])["groups"])
    evidence = cast(list[dict[str, object]], groups[0]["evidence"])
    assert {item["message_id"] for item in evidence} == {2, 3}
    reversed_result = _dict(
        await trace_service._trace_account_messages({**request, "sent_before": "2024-01-01T00:00:00Z"})
    )
    assert reversed_result["error"] == "invalid_time_bound"


@pytest.mark.asyncio
async def test_unscoped_trace_omits_target_direct_chat_but_explicit_scope_keeps_it(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=101, name="Alice", dialog_type="User")
    seed_dialog(conn, dialog_id=-100123, name="Group", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=101)
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_message(conn, dialog_id=101, message_id=1, sent_at=20, sender_id=101, text="direct")
    seed_message(conn, dialog_id=-100123, message_id=2, sent_at=10, sender_id=101, text="group")
    conn.commit()

    unscoped = _dict(await trace_service._trace_account_messages({"exact_account_id": 101}))
    scoped = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "exact_dialog_id": 101}))

    unscoped_data = _dict(unscoped["data"])
    unscoped_evidence = cast(
        list[dict[str, object]], cast(list[dict[str, object]], unscoped_data["groups"])[0]["evidence"]
    )
    scoped_data = _dict(scoped["data"])
    scoped_evidence = cast(list[dict[str, object]], cast(list[dict[str, object]], scoped_data["groups"])[0]["evidence"])
    assert [(item["dialog_id"], item["text"]) for item in unscoped_evidence] == [(-100123, "group")]
    assert _dict(unscoped_data["provenance"])["direct_chat_excluded"] is True
    assert [(item["dialog_id"], item["text"]) for item in scoped_evidence] == [(101, "direct")]
    assert _dict(scoped_data["provenance"])["direct_chat_excluded"] is False


@pytest.mark.asyncio
async def test_unscoped_trace_paginates_across_excluded_direct_chat(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=101, name="Alice", dialog_type="User")
    seed_dialog(conn, dialog_id=-100123, name="New Group", dialog_type="supergroup")
    seed_dialog(conn, dialog_id=-100124, name="Old Group", dialog_type="supergroup")
    seed_message(conn, dialog_id=-100123, message_id=1, sent_at=30, sender_id=101, text="new group")
    seed_message(conn, dialog_id=101, message_id=2, sent_at=20, sender_id=101, text="direct")
    seed_message(conn, dialog_id=-100124, message_id=3, sent_at=10, sender_id=101, text="old group")
    conn.commit()

    first = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "limit": 1}))
    first_data = _dict(first["data"])
    first_evidence = cast(
        list[dict[str, object]],
        cast(list[dict[str, object]], first_data["groups"])[0]["evidence"],
    )
    navigation = first_data["next_navigation"]

    assert [(item["dialog_id"], item["message_id"]) for item in first_evidence] == [(-100123, 1)]
    assert isinstance(navigation, str)

    second = _dict(
        await trace_service._trace_account_messages({"exact_account_id": 101, "limit": 1, "navigation": navigation})
    )
    second_data = _dict(second["data"])
    second_evidence = cast(
        list[dict[str, object]],
        cast(list[dict[str, object]], second_data["groups"])[0]["evidence"],
    )

    assert [(item["dialog_id"], item["message_id"]) for item in second_evidence] == [(-100124, 3)]
    assert second_data["next_navigation"] is None


@pytest.mark.asyncio
async def test_dialog_view_returns_content_free_summaries_and_paginates_by_dialog(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="New Group", dialog_type="supergroup")
    seed_dialog(conn, dialog_id=-100124, name="Old Group", dialog_type="supergroup")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_synced_dialog(conn, dialog_id=-100124)
    seed_message(conn, dialog_id=-100123, message_id=1, sent_at=30, sender_id=101, text="newest")
    seed_message(conn, dialog_id=-100123, message_id=2, sent_at=20, sender_id=101, text="also new")
    seed_message(conn, dialog_id=-100124, message_id=3, sent_at=10, sender_id=101, text="old")
    conn.commit()

    first = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "view": "dialogs", "limit": 1}))
    first_data = _dict(first["data"])
    first_dialogs = cast(list[dict[str, object]], first_data["dialogs"])
    navigation = first_data["next_navigation"]

    assert first_data["view"] == "dialogs"
    assert first_data["groups"] == []
    assert first_dialogs == [
        {
            "dialog_id": -100123,
            "dialog_title": "New Group",
            "dialog_type": "supergroup",
            "message_count": 2,
            "first_message_at": 20,
            "last_message_at": 30,
        }
    ]
    assert _dict(first_data["coverage"])["observed_message_count"] == 2
    assert isinstance(navigation, str)

    second = _dict(
        await trace_service._trace_account_messages(
            {"exact_account_id": 101, "view": "dialogs", "limit": 1, "navigation": navigation}
        )
    )
    second_data = _dict(second["data"])
    second_dialogs = cast(list[dict[str, object]], second_data["dialogs"])
    assert [item["dialog_id"] for item in second_dialogs] == [-100124]
    assert second_data["next_navigation"] is None


@pytest.mark.asyncio
async def test_observed_trace_reports_only_current_evidence_dialog_problems(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Current", dialog_type="Supergroup")
    seed_dialog(conn, dialog_id=-100124, name="Historical Hidden", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    seed_synced_dialog(conn, dialog_id=-100124, status="access_lost")
    seed_synced_dialog(conn, dialog_id=-100125, status="own_only")
    seed_trace_fragment(conn, target_user_id=101, dialog_id=-100126, status="flood_wait")
    seed_trace_fragment(conn, target_user_id=101, dialog_id=-100127, status="budget_exceeded")
    seed_message(conn, dialog_id=-100123, message_id=1, sent_at=10, sender_id=101, text="current")
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101}))
    data = _dict(result["data"])
    gaps = cast(list[dict[str, object]], data["gaps"])

    assert _dict(data["coverage"])["dialogs_considered"] == 1
    assert {gap["kind"] for gap in gaps} == {"access_lost"}
    assert {gap.get("dialog_id") for gap in gaps} == {-100123}


@pytest.mark.asyncio
async def test_trace_partial_local_evidence_survives_active_protection(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
) -> None:
    server, conn, client = trace_server
    server._ready = True
    server._health_status = lambda: FloodWaitKillSwitchStatus(
        open=True, reason="test", opened_at=1, events_in_window=1, wait_s_in_window=1, window_seconds=1, source="test"
    )
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Historical", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    seed_message(conn, dialog_id=-100123, message_id=1, sent_at=10, sender_id=101, text="cached")
    seed_trace_fragment(conn, target_user_id=101, dialog_id=-100123, status="budget_exceeded")
    conn.commit()

    result, _, _ = await server._handle_client_line(
        b'{"method":"trace_account_messages","exact_account_id":101,"coverage_goal":"best_effort_visible"}',
        "",
        None,
    )
    data = _dict(result["data"])
    coverage = _dict(data["coverage"])

    assert result["ok"] is True
    assert coverage["state"] == "partial"
    assert coverage["observed_message_count"] == 1
    client.assert_not_called()


@pytest.mark.asyncio
async def test_best_effort_keeps_broad_warnings_but_excludes_direct_chat(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=101, name="Alice", dialog_type="User")
    seed_dialog(conn, dialog_id=-100123, name="Lost Group", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=101, status="synced")
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    seed_synced_dialog(conn, dialog_id=-100124, status="synced")
    seed_trace_fragment(conn, target_user_id=101, dialog_id=101, status="flood_wait")
    seed_trace_fragment(conn, target_user_id=101, dialog_id=-100124, status="budget_exceeded")
    conn.commit()

    enrich = AsyncMock(
        return_value={
            "dialogs_attempted": 0,
            "dialogs_skipped": 0,
            "messages_seen": 0,
            "messages_persisted": 0,
            "duplicates_skipped": 0,
            "deadline_ms": 15_000,
            "concurrency": 2,
            "coverage_bounds": {"max_dialogs": 10, "max_per_dialog": 100, "deadline_ms": 15_000},
            "fragment_status_counts": {},
        }
    )
    monkeypatch.setattr(DaemonAccountTraceService, "_trace_enrich_visible_dialogs", enrich)

    result = _dict(
        await trace_service._trace_account_messages({"exact_account_id": 101, "coverage_goal": "best_effort_visible"})
    )
    data = _dict(result["data"])
    gaps = cast(list[dict[str, object]], data["gaps"])
    await_args = enrich.await_args
    assert await_args is not None
    candidates = cast(list[dict[str, object]], await_args.args[1])

    assert all(candidate["dialog_id"] != 101 for candidate in candidates)
    assert {gap["kind"] for gap in gaps} == {"access_lost", "budget_exceeded"}
    assert {gap.get("dialog_id") for gap in gaps} == {-100123, -100124}


@pytest.mark.asyncio
async def test_trace_includes_channel_signature_without_numeric_identity_claim(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Alice Example", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_channel_signature_message(
        conn,
        dialog_id=-100123,
        message_id=42,
        sent_at=1_700_000_020,
        signature="Alice Example",
    )
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "limit": 10}))
    data = _dict(result["data"])

    evidence = cast(list[dict[str, object]], cast(list[dict[str, object]], data["groups"])[0]["evidence"])
    assert evidence[0]["message_id"] == 42
    assert evidence[0]["authorship_basis"] == "post_author_signature"
    assert evidence[0]["effective_sender_id"] == -100123
    assert evidence[0]["author_signature"] == "Alice Example"
    assert any(gap["kind"] == "channel_signature_ambiguous" for gap in cast(list[dict[str, object]], data["gaps"]))


@pytest.mark.asyncio
async def test_trace_access_lost_dialog_gap_has_no_sync_action(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_synced_dialog(conn, dialog_id=-100123, status="access_lost")
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "exact_dialog_id": -100123}))
    data = _dict(result["data"])

    gaps = cast(list[dict[str, object]], data["gaps"])
    access_lost = next(gap for gap in gaps if gap["kind"] == "access_lost")
    assert access_lost["severity"] == "warning"
    assert "action" not in access_lost


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_id", [None, -100456])
async def test_trace_reports_suspended_retained_discussion_link(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock], linked_id: int | None
) -> None:
    server, conn, client = trace_server
    server._ready = True
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=101, name="Alice", username="alice")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="Channel")
    seed_dialog(conn, dialog_id=-100456, name="Discussion", dialog_type="Supergroup")
    seed_synced_dialog(conn, dialog_id=-100123)
    seed_synced_dialog(conn, dialog_id=-100456)
    conn.execute(
        "UPDATE dialogs SET linked_chat_id=?, linked_chat_resolved_at=100 WHERE dialog_id=-100123", (linked_id,)
    )
    if linked_id is not None:
        seed_message(conn, dialog_id=linked_id, message_id=5, sent_at=5, sender_id=101)
    invalidate_from_update(conn, -100123, 110)
    conn.commit()
    assert set_access_lost(conn, -100123, 120, reason="test").changed
    request = b'{"method":"trace_account_messages","exact_account_id":101,"exact_dialog_id":-100123,"view":"messages"}'
    result, _, _ = await server._handle_client_line(request, "", None)
    assert result["ok"] is True
    data = _dict(result["data"])
    gap = next(g for g in cast(list[dict], data["gaps"]) if "linkage refresh is pending" in g["detail"])
    assert gap["kind"] == "history_incomplete" and "suspended" in gap["detail"] and "100" in gap["detail"]
    if linked_id is not None:
        assert str(linked_id) in gap["detail"]
        evidence = cast(list[dict], cast(list[dict], data["groups"])[0]["evidence"])
        assert evidence[0]["dialog_id"] == linked_id
    else:
        assert "No linked dialog" in gap["detail"]
    projected = _trace_structured_content(dict(data), TraceAccountMessages(exact_account_id=101, view="messages"))
    projected = cast(dict[str, object], omit_none_mapping_values(structured_result(projected).structured_content))
    validate(projected, cast(dict[str, object], TOOL_REGISTRY["trace_account_messages"].output_schema))
    assert any("linkage refresh is pending" in g["detail"] for g in cast(list[dict], projected["gaps"]))
    assert restore_access_after_revalidation(conn, -100123, 130)
    resumed, _, _ = await server._handle_client_line(request, "", None)
    assert all(
        "linkage refresh is pending" not in g["detail"] for g in cast(list[dict], _dict(resumed["data"])["gaps"])
    )
    assert client.mock_calls == []


@pytest.mark.asyncio
async def test_trace_not_synced_dialog_gap_includes_sync_action(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "exact_dialog_id": -100123}))
    data = _dict(result["data"])
    gap = next(item for item in cast(list[dict[str, object]], data["gaps"]) if item["kind"] == "dialog_not_synced")
    assert gap["severity"] == "action_required"
    action = cast(dict[str, object], gap["action"])
    assert action["tool"] == "mark_dialog_for_sync"
    assert action["arguments"] == {"dialog_id": -100123}


@pytest.mark.asyncio
async def test_trace_zero_hit_resolved_account_returns_observed_zero_gap(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101}))
    data = _dict(result["data"])
    coverage = _dict(data["coverage"])

    assert result["ok"] is True
    assert coverage["state"] == "unknown"
    assert coverage["observed_message_count"] == 0
    gaps = cast(list[dict[str, object]], data["gaps"])
    assert gaps[0]["kind"] == "observed_zero"
    assert gaps[0]["severity"] == "info"


@pytest.mark.asyncio
async def test_observed_zero_authored_hits_exposes_retained_candidates_without_rpc(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    from telethon.tl import types

    from tests.test_profile_read_integration import _publish

    _server, conn, client = trace_server
    _forbid_trace_acquisition(client)
    seed_entity(conn, entity_id=42, name="Target")
    conn.execute(
        "INSERT INTO entity_details(entity_id,detail_json,fetched_at,profile_owner_account_id) VALUES(42,?,1,101)",
        ('{"common_chats":[{"id":-999}]}',),
    )
    conn.commit()
    _publish(
        conn,
        "common_chats",
        [types.ChatEmpty(7), types.ChannelForbidden(7, 1, "Channel"), types.ChatEmpty(8)],
        owner=101,
    )
    conn.execute(
        "UPDATE entity_profile_collection_facts SET fields_json=json_set(fields_json, '$.username', NULL, '$.title', NULL) WHERE item_key='1'"
    )
    conn.execute(
        "UPDATE entity_profile_collection_facts SET fields_json=? WHERE item_key='2'", ('{"constructor":"Unknown"}',)
    )
    conn.commit()
    before = conn.total_changes
    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 42, "coverage_goal": "observed"}))
    coverage = _dict(_dict(result["data"])["coverage"])
    page = _dict(coverage["known_common_chats"])
    assert coverage["dialogs_considered"] == 0 and coverage["observed_message_count"] == 0
    assert [item["dialog_id"] for item in cast(list[dict], page["items"])] == [-7, -1000000000007, None]
    assert page["returned_count"] == 3 and not page["has_more"]
    assert all(item["local_state"]["status"] == "not_synced" for item in cast(list[dict], page["items"])[:2])
    assert cast(list[dict], page["items"])[2]["state"] == "unsupported"
    assert conn.total_changes == before and client.mock_calls == []
    schema = TOOL_REGISTRY["trace_account_messages"].output_schema
    assert schema is not None
    from jsonschema import Draft202012Validator

    from mcp_telegram import server

    wire = server._project_tool_result(
        "trace_account_messages",
        structured_result(_trace_structured_content(_dict(result["data"]), TraceAccountMessages(exact_account_id=42))),
        server._CallTelemetry(),
    )
    Draft202012Validator(schema).validate(cast(object, wire.structured_content))
    wire_data = _dict(cast(object, wire.structured_content))
    wire_page = _dict(_dict(wire_data["coverage"])["known_common_chats"])
    wire_items = cast(list[dict], wire_page["items"])
    assert "title" not in wire_items[1]["value"] and "username" not in wire_items[1]["value"]
    assert wire_items[2]["state"] == "unsupported" and "value" not in wire_items[2]
    assert wire_page["returned_count"] == 3 and wire_page["source"] == page["source"]


@pytest.mark.asyncio
async def test_explicit_trace_defers_unknown_channel_scope_before_pagination(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    _server, conn, client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=-100123, name="Channel", dialog_type="channel")
    seed_synced_dialog(conn, dialog_id=-100123)
    conn.commit()

    result = _dict(
        await trace_service._trace_account_messages(
            {"exact_account_id": 101, "exact_dialog_id": -100123, "limit": 10, "coverage_goal": "best_effort_visible"}
        )
    )
    assert result["error"] == "linked_chat_pending"
    assert result["retry_at"] is not None
    assert not [call for call in client.mock_calls if call[0] == "iter_messages"]
    assert (
        conn.execute("SELECT pending_generation FROM linked_chat_fact_state WHERE channel_id=-100123").fetchone()[0]
        is not None
    )


@pytest.mark.asyncio
async def test_trace_provenance_includes_basis_counts_and_coverage_bounds(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=222, name="Alice", dialog_type="User")
    seed_synced_dialog(conn, dialog_id=222)
    seed_message(conn, dialog_id=222, message_id=1, sent_at=1, sender_id=101)
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "exact_dialog_id": 222}))
    data = _dict(result["data"])
    provenance = _dict(data["provenance"])
    assert provenance["query_basis"] == "effective_sender_id_or_post_author_signature"
    assert provenance["authorship_basis_counts"] == {"effective_sender_id": 1}
    assert provenance["dialogs_considered_basis"] == "exact_dialog_scope"
    assert provenance["local_cache_writes"] == 0
    assert _dict(provenance["coverage_bounds"])["exact_dialog_id"] == 222


@pytest.mark.asyncio
async def test_trace_exact_topic_scope_filters_rows(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=-100222, name="Forum", dialog_type="Forum")
    seed_synced_dialog(conn, dialog_id=-100222)
    seed_topic(conn, dialog_id=-100222, topic_id=5, title="Five")
    seed_topic(conn, dialog_id=-100222, topic_id=7, title="Seven")
    seed_message(
        conn,
        dialog_id=-100222,
        message_id=50,
        sent_at=1_700_000_050,
        sender_id=101,
        forum_topic_id=5,
    )
    seed_message(
        conn,
        dialog_id=-100222,
        message_id=70,
        sent_at=1_700_000_070,
        sender_id=101,
        forum_topic_id=7,
    )
    conn.commit()

    result = _dict(
        await trace_service._trace_account_messages(
            {"exact_account_id": 101, "exact_dialog_id": -100222, "exact_topic_id": 5}
        )
    )
    data = _dict(result["data"])
    evidence = cast(list[dict[str, object]], cast(list[dict[str, object]], data["groups"])[0]["evidence"])
    assert [item["message_id"] for item in evidence] == [50]
    assert evidence[0]["topic_id"] == 5
    assert evidence[0]["topic_title"] == "Five"


@pytest.mark.asyncio
async def test_trace_linked_topic_pagination_reuses_canonical_scope_without_rpc(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    class CountingRpcClient:
        def __init__(self) -> None:
            self.requests: list[object] = []

        async def __call__(self, request: object) -> object:
            self.requests.append(request)
            return SimpleNamespace()

    conn = trace_server[1]
    rpc_client = CountingRpcClient()
    service = DaemonAccountTraceService(dataclasses.replace(trace_service._deps, client=rpc_client))

    channel_id = -100123
    linked_chat_id = -100456
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=channel_id, name="Channel", dialog_type="Channel")
    seed_dialog(conn, dialog_id=linked_chat_id, name="Discussion", dialog_type="Forum")
    conn.execute(
        "UPDATE dialogs SET linked_chat_id=?, linked_chat_resolved_at=? WHERE dialog_id=?",
        (linked_chat_id, 1_700_000_000, channel_id),
    )
    seed_synced_dialog(conn, dialog_id=channel_id)
    seed_synced_dialog(conn, dialog_id=linked_chat_id)
    seed_topic(conn, dialog_id=linked_chat_id, topic_id=7, title="Reports")
    seed_message(
        conn,
        dialog_id=linked_chat_id,
        message_id=2,
        sent_at=1_700_000_002,
        sender_id=101,
        forum_topic_id=7,
    )
    seed_message(
        conn,
        dialog_id=linked_chat_id,
        message_id=1,
        sent_at=1_700_000_001,
        sender_id=101,
        forum_topic_id=7,
    )
    conn.commit()

    first = _dict(
        await service._trace_account_messages(
            {
                "exact_account_id": 101,
                "exact_dialog_id": channel_id,
                "exact_topic_id": 7,
                "limit": 1,
            }
        )
    )
    first_data = _dict(first["data"])
    first_evidence = cast(
        list[dict[str, object]],
        cast(list[dict[str, object]], first_data["groups"])[0]["evidence"],
    )
    navigation = first_data["next_navigation"]
    assert [item["message_id"] for item in first_evidence] == [2]
    assert first_evidence[0]["dialog_id"] == linked_chat_id
    assert first_evidence[0]["topic_id"] == 7
    assert isinstance(navigation, str)
    decoded = decode_account_trace_navigation(
        navigation,
        AccountTraceNavigationContext(
            expected_target_user_id=101,
            expected_group_by="timeline",
            expected_view="messages",
            expected_exact_dialog_id=channel_id,
            expected_exact_topic_id=7,
        ),
    )
    assert decoded.scope_dialog_ids == [channel_id, linked_chat_id]

    second = _dict(
        await service._trace_account_messages(
            {
                "exact_account_id": 101,
                "exact_dialog_id": channel_id,
                "exact_topic_id": 7,
                "limit": 1,
                "navigation": navigation,
            }
        )
    )
    second_data = _dict(second["data"])
    second_evidence = cast(
        list[dict[str, object]],
        cast(list[dict[str, object]], second_data["groups"])[0]["evidence"],
    )
    assert [item["message_id"] for item in second_evidence] == [1]
    assert second_evidence[0]["dialog_id"] == linked_chat_id
    assert second_evidence[0]["topic_id"] == 7
    assert second_data["next_navigation"] is None
    assert [request for request in rpc_client.requests if isinstance(request, GetFullChannelRequest)] == []


@pytest.mark.asyncio
async def test_trace_excludes_service_rows(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=222, name="Alice", dialog_type="User")
    seed_message(conn, dialog_id=222, message_id=1, sent_at=1, sender_id=101, is_service=1)
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101}))
    data = _dict(result["data"])

    assert data["groups"] == []
    assert data["next_navigation"] is None


@pytest.mark.asyncio
async def test_trace_dialog_grouping_uses_current_page_and_topic_key(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_dialog(conn, dialog_id=-100222, name="Forum", dialog_type="Forum")
    seed_topic(conn, dialog_id=-100222, topic_id=5, title="Five")
    seed_message(conn, dialog_id=-100222, message_id=1, sent_at=1, sender_id=101, forum_topic_id=5)
    seed_message(conn, dialog_id=-100222, message_id=2, sent_at=2, sender_id=101, forum_topic_id=5)
    conn.commit()

    result = _dict(
        await trace_service._trace_account_messages({"exact_account_id": 101, "group_by": "dialog", "limit": 1})
    )
    data = _dict(result["data"])
    groups = cast(list[dict[str, object]], data["groups"])
    assert len(groups) == 1
    assert groups[0]["group_key"] == "dialog:-100222:topic:5"
    evidence = cast(list[dict[str, object]], groups[0]["evidence"])
    assert [item["message_id"] for item in evidence] == [2]
    assert data["next_navigation"] is not None


@pytest.mark.asyncio
async def test_trace_exact_limit_without_extra_row_has_no_next_navigation(
    trace_server: tuple[DaemonAPIServer, sqlite3.Connection, AsyncMock],
    trace_service: DaemonAccountTraceService,
) -> None:
    server, conn, _client = trace_server
    seed_entity(conn, entity_id=101, name="Me", username="me")
    seed_message(conn, dialog_id=222, message_id=1, sent_at=1, sender_id=101)
    conn.commit()

    result = _dict(await trace_service._trace_account_messages({"exact_account_id": 101, "limit": 1}))
    data = _dict(result["data"])
    coverage = _dict(data["coverage"])

    assert coverage["observed_message_count"] == 1
    assert data["next_navigation"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (123, 123),
        ("  +123 ", 123),
        (" -42 ", -42),
        ("+", None),
        ("  ", None),
        (1.5, None),
    ],
)
def test_trace_numeric_selector_preserves_input_rules(value: object, expected: int | None) -> None:
    assert _parse_trace_int(value) == expected


def test_trace_numeric_selector_preserves_invalid_digit_error() -> None:
    with pytest.raises(ValueError):
        _parse_trace_int("²")


def test_trace_numeric_selector_preserves_oversized_integer_error() -> None:
    with pytest.raises(ValueError):
        _parse_trace_int("9" * 5000)
