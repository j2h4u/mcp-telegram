import base64
import binascii
import hashlib
import hmac
import json
import os
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal, cast

# Process-local secret — tokens are HMAC-signed to prevent forgery.
# Not valid across restarts; the LLM must start fresh navigation if the
# daemon restarts (tokens would fail validation with "signature mismatch").
_TOKEN_SECRET: bytes = os.urandom(32)


NavigationKind = Literal["history", "search"]
AccountTraceGroupBy = Literal["timeline", "dialog"]
AccountTraceView = Literal["dialogs", "messages"]
_MAX_SCOPE_DIALOG_IDS = 2
_DIRECTORY_TOKEN_MAX_SIZE = 2048
_DIRECTORY_TOKEN_VERSION = 2
DIRECTORY_ORDERS = (
    "dialog_id_asc",
    "last_message_at_asc",
    "last_message_at_desc",
    "first_message_at_asc",
    "first_message_at_desc",
)
_SHA256_HEX_LENGTH = 64


class HistoryDirection(StrEnum):
    """Internal history page-selection direction; presentation stays chronological."""

    NEWEST = "newest"
    OLDEST = "oldest"


@dataclass(frozen=True)
class NavigationToken:
    """Base64-encoded JSON cursor shared by history and search navigation.

    ``value`` carries a message_id for history navigation or a search offset
    for search navigation — interpret based on ``kind``.
    """

    kind: NavigationKind
    value: int | None
    dialog_id: int
    topic_id: int | None = None
    query: str | None = None
    direction: HistoryDirection | None = None
    sent_at: int | None = None
    message_state: str | None = None
    unread: bool = False
    since_utc: int | None = None
    until_utc: int | None = None
    draft_key: str | None = None
    draft_fingerprint: str | None = None
    scheduled_message_id: int | None = None
    scheduled_sent_at: int | None = None


@dataclass(frozen=True, slots=True)
class MentionNavigationToken:
    """Filters and keyset position of one mentions traversal."""

    mention_kind: str
    profile: str | None
    signal: str | None
    include_bots: bool
    without_me: bool
    since_utc: int
    until_utc: int | None
    dialog_id: int | None
    after_sent_at: int
    after_dialog_id: int
    after_message_id: int


@dataclass(frozen=True, slots=True)
class ScheduledQueueNavigationToken:
    """Account- and filter-bound keyset cursor for the scheduled queue view."""

    account_id: int
    read_scope: Literal["dialog", "all_dialogs"]
    dialog_id: int | None
    direction: HistoryDirection
    filter_fingerprint: str
    time_bucket: int
    scheduled_at: int | None
    anchor_dialog_id: int
    message_id: int


@dataclass(frozen=True)
class AccountTraceNavigationToken:
    """Opaque keyset cursor for Account Trace continuation.

    The cursor is bound to the account, grouping mode, optional dialog/topic
    scope, and time bounds so callers cannot accidentally reuse a page token
    for a different trace.

    ``scope_dialog_ids`` carries the effective dialog-id set for a channel-
    scoped trace that has a linked discussion group (≤2 ids: channel +
    linked chat).  It is encoded in the token and fed back into
    ``build_evidence_query(scope_dialog_ids=…)`` on decode so
    the expanded ``m.dialog_id IN (…)`` scope is preserved across pages
    WITHOUT any live ``GetFullChannelRequest`` re-resolution.

    When absent/None the decoder falls back to the scalar ``exact_dialog_id``
    path with no live call (legacy token or non-channel trace).

    The recompute fork (resolving the channel again on decode) is intentionally
    dropped here: a cache expiry between pages could FloodWait and silently
    collapse the scope back to the scalar channel id, causing page-boundary
    evidence loss (cycle-4 MEDIUM finding from OpenCode).
    """

    target_user_id: int
    sent_at: int
    dialog_id: int
    message_id: int
    group_by: AccountTraceGroupBy
    view: AccountTraceView = "messages"
    exact_dialog_id: int | None = None
    exact_topic_id: int | None = None
    sent_after: str | None = None
    sent_before: str | None = None
    scope_dialog_ids: list[int] | None = None


@dataclass(frozen=True)
class AccountTraceNavigationRequest:
    """Input parameters for encoding an Account Trace continuation cursor."""

    target_user_id: int
    sent_at: int
    dialog_id: int
    message_id: int
    group_by: AccountTraceGroupBy
    view: AccountTraceView = "messages"
    exact_dialog_id: int | None = None
    exact_topic_id: int | None = None
    sent_after: str | None = None
    sent_before: str | None = None
    scope_dialog_ids: list[int] | None = None


@dataclass(frozen=True)
class AccountTraceNavigationContext:
    """Expected context for decoding an Account Trace continuation cursor."""

    expected_target_user_id: int
    expected_group_by: AccountTraceGroupBy
    expected_view: AccountTraceView = "messages"
    expected_exact_dialog_id: int | None = None
    expected_exact_topic_id: int | None = None
    expected_sent_after: str | None = None
    expected_sent_before: str | None = None


def encode_mention_navigation(navigation: MentionNavigationToken) -> str:
    return _encode_payload({"kind": "mentions", **asdict(navigation)})


def decode_mention_navigation(token: str) -> MentionNavigationToken:
    data = _decode_payload(token)
    if data.pop("kind", None) != "mentions":
        raise ValueError("Invalid navigation token: kind must be mentions")
    # The signature proves that this process encoded the field types.
    return MentionNavigationToken(
        mention_kind=cast(str, data["mention_kind"]),
        profile=cast("str | None", data["profile"]),
        signal=cast("str | None", data["signal"]),
        include_bots=cast(bool, data["include_bots"]),
        without_me=cast(bool, data["without_me"]),
        since_utc=cast(int, data["since_utc"]),
        until_utc=cast("int | None", data["until_utc"]),
        dialog_id=cast("int | None", data["dialog_id"]),
        after_sent_at=cast(int, data["after_sent_at"]),
        after_dialog_id=cast(int, data["after_dialog_id"]),
        after_message_id=cast(int, data["after_message_id"]),
    )


def _encode_payload(payload: dict[str, object]) -> str:
    data = json.dumps(payload, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(data).decode()
    mac = hmac.new(_TOKEN_SECRET, data, hashlib.sha256).hexdigest()[:16]
    return f"{encoded}.{mac}"


def _decode_payload(token: str) -> dict[str, object]:
    if "." not in token:
        raise ValueError("Invalid navigation token: missing signature")
    encoded, _, mac = token.rpartition(".")
    try:
        data = base64.urlsafe_b64decode(encoded.encode())
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"Invalid navigation token: {exc}") from exc
    expected_mac = hmac.new(_TOKEN_SECRET, data, hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(mac, expected_mac):
        raise ValueError("Invalid navigation token: signature mismatch")
    try:
        result = cast(dict[str, object], json.loads(data))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid navigation token: {exc}") from exc
    if not isinstance(result, dict):
        raise ValueError("Invalid navigation token: payload must be an object")
    return result


def encode_navigation_token(navigation: NavigationToken) -> str:
    """Encode a NavigationToken as a URL-safe base64 JSON string."""
    _validate_navigation_shape(navigation)
    payload: dict[str, object] = {
        "kind": navigation.kind,
        "dialog_id": navigation.dialog_id,
    }
    if navigation.value is not None:
        payload["value"] = navigation.value
    payload.update(_optional_navigation_fields(navigation))
    return _encode_payload(payload)


def _optional_navigation_fields(navigation: NavigationToken) -> dict[str, object]:
    fields: dict[str, object] = {
        key: value
        for key, value in {
            "topic_id": navigation.topic_id,
            "query": navigation.query,
            "direction": navigation.direction,
            "sent_at": navigation.sent_at,
            "message_state": navigation.message_state,
            "since_utc": navigation.since_utc,
            "until_utc": navigation.until_utc,
            "draft_key": navigation.draft_key,
            "draft_fingerprint": navigation.draft_fingerprint,
            "scheduled_message_id": navigation.scheduled_message_id,
            "scheduled_sent_at": navigation.scheduled_sent_at,
        }.items()
        if value is not None
    }
    if navigation.kind == "history":
        fields["unread"] = navigation.unread
    return fields


def decode_navigation_token(token: str) -> NavigationToken:  # noqa: PLR0914
    """Decode a base64 token into a NavigationToken.

    Raises ``ValueError`` on malformed input, unknown kind, or wrong field types.
    """
    data = _decode_payload(token)

    kind = data.get("kind")
    if kind not in {"history", "search"}:
        raise ValueError("Invalid navigation token: kind must be history or search")

    value = data.get("value")
    if value is not None and not isinstance(value, int):
        raise ValueError("Invalid navigation token: value must be an integer when present")

    dialog_id = data.get("dialog_id")
    if not isinstance(dialog_id, int):
        raise ValueError("Invalid navigation token: dialog_id must be an integer")

    (
        topic_id,
        query,
        direction,
        sent_at,
        message_state,
        since_utc,
        until_utc,
        draft_key,
        draft_fingerprint,
        scheduled_message_id,
        scheduled_sent_at,
    ) = _decode_optional_navigation_fields(data)
    raw_unread = data.get("unread")
    unread = raw_unread if isinstance(raw_unread, bool) else False
    navigation = NavigationToken(
        kind=cast("NavigationKind", kind),
        value=cast(int | None, value),
        dialog_id=dialog_id,
        topic_id=topic_id,
        query=query,
        direction=cast("HistoryDirection | None", direction),
        sent_at=sent_at,
        message_state=cast("str | None", message_state),
        unread=unread,
        since_utc=since_utc,
        until_utc=until_utc,
        draft_key=draft_key,
        draft_fingerprint=draft_fingerprint,
        scheduled_message_id=scheduled_message_id,
        scheduled_sent_at=scheduled_sent_at,
    )
    _validate_navigation_shape(navigation)
    if kind == "history" and not isinstance(raw_unread, bool):
        raise ValueError("Invalid navigation token: history cursor requires boolean unread binding")
    if kind == "search" and "unread" in data:
        raise ValueError("Invalid navigation token: search cursor contains history-only unread binding")
    return navigation


def _validate_navigation_shape(navigation: NavigationToken) -> None:
    """Reject signed cursors that are not fully bound to their request state."""
    _validate_navigation_time_range(navigation)
    _validate_navigation_state(navigation)
    if navigation.kind == "search":
        _validate_search_navigation(navigation)
        return
    _validate_history_navigation(navigation)


def _validate_navigation_time_range(navigation: NavigationToken) -> None:
    if (
        navigation.since_utc is not None
        and navigation.until_utc is not None
        and navigation.since_utc >= navigation.until_utc
    ):
        raise ValueError("Invalid navigation token: since_utc must be earlier than until_utc")


def _validate_navigation_state(navigation: NavigationToken) -> None:
    if navigation.message_state not in {"sent", "scheduled", "draft", "all"}:
        raise ValueError("Invalid navigation token: message_state must be sent, scheduled, draft, or all")
    if not isinstance(navigation.unread, bool):
        raise ValueError("Invalid navigation token: unread must be a boolean")


def _validate_search_navigation(navigation: NavigationToken) -> None:
    if navigation.unread:
        raise ValueError("Invalid navigation token: search cursor cannot bind unread mode")
    if navigation.query is None:
        raise ValueError("Invalid navigation token: search cursor requires query")
    if navigation.value is None:
        raise ValueError("Invalid navigation token: search cursor requires offset")
    history_fields = (
        navigation.topic_id,
        navigation.direction,
        navigation.sent_at,
        navigation.draft_key,
        navigation.draft_fingerprint,
        navigation.scheduled_message_id,
        navigation.scheduled_sent_at,
    )
    if any(value is not None for value in history_fields):
        raise ValueError("Invalid navigation token: search cursor contains history-only state")


def _validate_history_navigation(navigation: NavigationToken) -> None:
    if navigation.query is not None:
        raise ValueError("Invalid navigation token: history cursor contains search-only query state")
    if navigation.message_state == "all":
        _validate_all_history_cursor(navigation)
        return
    if _is_draft_cursor(navigation):
        _validate_draft_cursor(navigation)
    elif navigation.value is None:
        raise ValueError("Invalid navigation token: history cursor requires message id")


def _is_draft_cursor(navigation: NavigationToken) -> bool:
    return navigation.draft_key is not None or navigation.draft_fingerprint is not None


def _validate_draft_cursor(navigation: NavigationToken) -> None:
    if navigation.message_state != "draft":
        raise ValueError("Invalid navigation token: draft cursor requires draft message_state")
    if navigation.draft_key is None or navigation.draft_fingerprint is None or navigation.value is not None:
        raise ValueError("Invalid navigation token: draft cursor requires key and fingerprint without message id")
    if navigation.scheduled_message_id is not None or navigation.scheduled_sent_at is not None:
        raise ValueError("Invalid navigation token: draft cursor contains scheduled state")


def _validate_all_history_cursor(navigation: NavigationToken) -> None:
    """Validate the independent stream positions in an ``all`` continuation."""
    if (navigation.value is None) != (navigation.sent_at is None):
        raise ValueError("Invalid navigation token: all cursor sent position requires id and timestamp")
    _validate_all_scheduled_position(navigation)
    if navigation.draft_key is not None and navigation.draft_fingerprint is None:
        raise ValueError("Invalid navigation token: all cursor draft position requires fingerprint")
    if navigation.value is None and navigation.scheduled_message_id is None and navigation.draft_key is None:
        raise ValueError("Invalid navigation token: all cursor requires at least one stream position")


def _validate_all_scheduled_position(navigation: NavigationToken) -> None:
    if navigation.scheduled_sent_at is not None and navigation.scheduled_message_id is None:
        raise ValueError("Invalid navigation token: all cursor scheduled timestamp requires an id")
    if navigation.scheduled_message_id is not None and navigation.scheduled_message_id <= 0:
        raise ValueError("Invalid navigation token: all cursor scheduled id must be positive")


def _decode_optional_navigation_fields(
    data: dict[str, object],
) -> tuple[
    int | None,
    str | None,
    str | None,
    int | None,
    str | None,
    int | None,
    int | None,
    str | None,
    str | None,
    int | None,
    int | None,
]:
    return (
        *_decode_navigation_identity_fields(data),
        *_decode_navigation_local_fields(data),
    )


def _decode_navigation_identity_fields(
    data: dict[str, object],
) -> tuple[int | None, str | None, str | None, int | None, str | None]:
    return (
        _optional_int(data, "topic_id"),
        _optional_str(data, "query"),
        _optional_direction(data),
        _optional_int(data, "sent_at"),
        _optional_message_state(data),
    )


def _decode_navigation_local_fields(
    data: dict[str, object],
) -> tuple[int | None, int | None, str | None, str | None, int | None, int | None]:
    return (
        _optional_int(data, "since_utc"),
        _optional_int(data, "until_utc"),
        _optional_str(data, "draft_key"),
        _optional_str(data, "draft_fingerprint"),
        _optional_int(data, "scheduled_message_id"),
        _optional_int(data, "scheduled_sent_at"),
    )


def _optional_int(data: dict[str, object], name: str) -> int | None:
    value = data.get(name)
    if value is not None and not isinstance(value, int):
        raise ValueError(f"Invalid navigation token: {name} must be an integer when present")
    return cast(int | None, value)


def _optional_str(data: dict[str, object], name: str) -> str | None:
    value = data.get(name)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Invalid navigation token: {name} must be a string when present")
    return cast(str | None, value)


def _optional_direction(data: dict[str, object]) -> str | None:
    value = _optional_str(data, "direction")
    if value is not None and value not in {"newest", "oldest"}:
        raise ValueError("Invalid navigation token: direction must be newest or oldest when present")
    return value


def _optional_message_state(data: dict[str, object]) -> str | None:
    value = _optional_str(data, "message_state")
    if value is not None and value not in {"sent", "scheduled", "draft", "all"}:
        raise ValueError("Invalid navigation token: message_state must be sent, scheduled, draft, or all when present")
    return value


def encode_history_navigation(  # noqa: PLR0913
    message_id: int | None,
    dialog_id: int,
    *,
    topic_id: int | None = None,
    direction: HistoryDirection = HistoryDirection.NEWEST,
    sent_at: int | None = None,
    message_state: str,
    unread: bool = False,
    since_utc: int | None = None,
    until_utc: int | None = None,
    draft_key: str | None = None,
    draft_fingerprint: str | None = None,
    scheduled_message_id: int | None = None,
    scheduled_sent_at: int | None = None,
) -> str:
    """Encode a history continuation cursor as a base64 token."""
    return encode_navigation_token(
        NavigationToken(
            kind="history",
            value=message_id,
            dialog_id=dialog_id,
            topic_id=topic_id,
            direction=direction,
            sent_at=sent_at,
            message_state=message_state,
            unread=unread,
            since_utc=since_utc,
            until_utc=until_utc,
            draft_key=draft_key,
            draft_fingerprint=draft_fingerprint,
            scheduled_message_id=scheduled_message_id,
            scheduled_sent_at=scheduled_sent_at,
        )
    )


def encode_search_navigation(  # noqa: PLR0913
    offset: int,
    dialog_id: int,
    query: str,
    message_state: str,
    *,
    since_utc: int | None = None,
    until_utc: int | None = None,
) -> str:
    """Encode a search continuation cursor as a base64 token."""
    return encode_navigation_token(
        NavigationToken(
            kind="search",
            value=offset,
            dialog_id=dialog_id,
            query=query,
            message_state=message_state,
            since_utc=since_utc,
            until_utc=until_utc,
        )
    )


def encode_scheduled_queue_navigation(token: ScheduledQueueNavigationToken) -> str:
    """Encode one validated scheduled-queue keyset position."""
    _validate_scheduled_queue_navigation(token)
    payload: dict[str, object] = {
        "kind": "scheduled_queue",
        "account_id": token.account_id,
        "read_scope": token.read_scope,
        "direction": token.direction,
        "filter_fingerprint": token.filter_fingerprint,
        "time_bucket": token.time_bucket,
        "anchor_dialog_id": token.anchor_dialog_id,
        "message_id": token.message_id,
    }
    if token.dialog_id is not None:
        payload["dialog_id"] = token.dialog_id
    if token.scheduled_at is not None:
        payload["scheduled_at"] = token.scheduled_at
    return _encode_payload(payload)


def decode_scheduled_queue_navigation(value: str) -> ScheduledQueueNavigationToken:
    """Decode and validate an account-bound scheduled queue cursor."""
    data = _decode_payload(value)
    if data.get("kind") != "scheduled_queue":
        raise ValueError("Invalid navigation token: kind must be scheduled_queue")
    account_id = _scheduled_int(data, "account_id")
    dialog_id = _scheduled_optional_int(data, "dialog_id")
    direction = data.get("direction")
    read_scope = data.get("read_scope")
    filter_fingerprint = data.get("filter_fingerprint")
    token = ScheduledQueueNavigationToken(
        account_id=account_id,
        read_scope=cast(Literal["dialog", "all_dialogs"], read_scope),
        dialog_id=dialog_id,
        direction=HistoryDirection(cast(str, direction)),
        filter_fingerprint=cast(str, filter_fingerprint),
        time_bucket=_scheduled_int(data, "time_bucket"),
        scheduled_at=_scheduled_optional_int(data, "scheduled_at"),
        anchor_dialog_id=_scheduled_int(data, "anchor_dialog_id"),
        message_id=_scheduled_int(data, "message_id"),
    )
    _validate_scheduled_queue_navigation(token)
    return token


def _scheduled_int(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if type(value) is not int:
        raise ValueError(f"Invalid navigation token: {key} must be an integer")
    return value


def _scheduled_optional_int(data: dict[str, object], key: str) -> int | None:
    value = data.get(key)
    if value is not None and type(value) is not int:
        raise ValueError(f"Invalid navigation token: {key} must be an integer when present")
    return cast(int | None, value)


def _validate_scheduled_queue_navigation(token: ScheduledQueueNavigationToken) -> None:
    if token.account_id <= 0 or token.anchor_dialog_id == 0 or token.message_id <= 0:
        raise ValueError("Invalid navigation token: account, dialog, and message ids must be valid")
    if token.read_scope not in {"dialog", "all_dialogs"}:
        raise ValueError("Invalid navigation token: read_scope must be dialog or all_dialogs")
    if (token.read_scope == "dialog") != (token.dialog_id is not None):
        raise ValueError("Invalid navigation token: dialog id does not match scheduled read scope")
    if token.time_bucket not in {0, 1} or (token.time_bucket == 0) != (token.scheduled_at is None):
        raise ValueError("Invalid navigation token: scheduled time does not match null bucket")
    if token.direction not in {HistoryDirection.NEWEST, HistoryDirection.OLDEST}:
        raise ValueError("Invalid navigation token: invalid scheduled direction")
    if not token.filter_fingerprint:
        raise ValueError("Invalid navigation token: missing scheduled filter fingerprint")


def encode_account_trace_navigation(request: AccountTraceNavigationRequest) -> str:
    """Encode an Account Trace keyset continuation cursor.

    ``scope_dialog_ids`` encodes the effective dialog-id set so the next page
    rebuilds the same ``m.dialog_id IN (…)`` scope from the token alone — no
    live ``GetFullChannelRequest`` re-resolution on decode.  Bounded at ≤2 ids.
    """
    payload: dict[str, object] = {
        "kind": "account_trace",
        "target_user_id": request.target_user_id,
        "sent_at": request.sent_at,
        "dialog_id": request.dialog_id,
        "message_id": request.message_id,
        "group_by": request.group_by,
        "view": request.view,
    }
    if request.exact_dialog_id is not None:
        payload["exact_dialog_id"] = request.exact_dialog_id
    if request.exact_topic_id is not None:
        payload["exact_topic_id"] = request.exact_topic_id
    if request.sent_after is not None:
        payload["sent_after"] = request.sent_after
    if request.sent_before is not None:
        payload["sent_before"] = request.sent_before
    if request.scope_dialog_ids is not None:
        payload["scope_dialog_ids"] = request.scope_dialog_ids
    return _encode_payload(payload)


def _require_navigation_int_field(data: dict[str, object], field_name: str) -> int:
    value = data.get(field_name)
    if not isinstance(value, int):
        raise ValueError(f"Invalid navigation token: {field_name} must be an integer")
    return value


def _require_navigation_optional_int_field(data: dict[str, object], field_name: str) -> int | None:
    value = data.get(field_name)
    if value is not None and not isinstance(value, int):
        raise ValueError(f"Invalid navigation token: {field_name} must be an integer when present")
    return cast("int | None", value)


def _require_navigation_value_matches(actual: object, expected: object, message: str) -> None:
    if actual != expected:
        raise ValueError(message)


def _require_account_trace_group_by(value: object) -> AccountTraceGroupBy:
    if value not in {"timeline", "dialog"}:
        raise ValueError("Invalid navigation token: group_by must be timeline or dialog")
    return cast("AccountTraceGroupBy", value)


def _require_account_trace_view(value: object) -> AccountTraceView:
    if value not in {"dialogs", "messages"}:
        raise ValueError("Invalid navigation token: view must be dialogs or messages")
    return cast("AccountTraceView", value)


def _require_scope_dialog_ids(value: object) -> list[int] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("Invalid navigation token: scope_dialog_ids must be a list when present")
    if len(value) > _MAX_SCOPE_DIALOG_IDS:
        raise ValueError(
            f"Invalid navigation token: scope_dialog_ids must have at most {_MAX_SCOPE_DIALOG_IDS} elements"
        )
    for item in value:
        if not isinstance(item, int):
            raise ValueError("Invalid navigation token: all scope_dialog_ids elements must be integers")
    return [int(item) for item in value]


def decode_account_trace_navigation(
    token: str,
    context: AccountTraceNavigationContext,
) -> AccountTraceNavigationToken:
    """Decode an Account Trace cursor and reject context mismatches."""
    data = _decode_payload(token)
    kind = data.get("kind")
    if kind != "account_trace":
        raise ValueError(f"Navigation token is for {kind}, not account_trace")

    target_user_id = _require_navigation_int_field(data, "target_user_id")
    _require_navigation_value_matches(
        target_user_id,
        context.expected_target_user_id,
        f"Navigation token belongs to account {target_user_id}, not {context.expected_target_user_id}",
    )

    group_by = _require_account_trace_group_by(data.get("group_by"))
    _require_navigation_value_matches(
        group_by,
        context.expected_group_by,
        f"Navigation token belongs to group_by {group_by}, not {context.expected_group_by}",
    )

    view = _require_account_trace_view(data.get("view", "messages"))
    _require_navigation_value_matches(
        view,
        context.expected_view,
        f"Navigation token belongs to view {view}, not {context.expected_view}",
    )

    sent_at = _require_navigation_int_field(data, "sent_at")
    dialog_id = _require_navigation_int_field(data, "dialog_id")
    message_id = _require_navigation_int_field(data, "message_id")

    exact_dialog_id = _require_navigation_optional_int_field(data, "exact_dialog_id")
    _require_navigation_value_matches(
        exact_dialog_id,
        context.expected_exact_dialog_id,
        f"Navigation token belongs to dialog scope {exact_dialog_id}, not {context.expected_exact_dialog_id}",
    )

    exact_topic_id = _require_navigation_optional_int_field(data, "exact_topic_id")
    _require_navigation_value_matches(
        exact_topic_id,
        context.expected_exact_topic_id,
        f"Navigation token belongs to topic scope {exact_topic_id}, not {context.expected_exact_topic_id}",
    )

    sent_after = _optional_str(data, "sent_after")
    _require_navigation_value_matches(
        sent_after,
        context.expected_sent_after,
        f"Navigation token belongs to sent_after {sent_after}, not {context.expected_sent_after}",
    )

    sent_before = _optional_str(data, "sent_before")
    _require_navigation_value_matches(
        sent_before,
        context.expected_sent_before,
        f"Navigation token belongs to sent_before {sent_before}, not {context.expected_sent_before}",
    )

    scope_dialog_ids = _require_scope_dialog_ids(data.get("scope_dialog_ids"))

    return AccountTraceNavigationToken(
        target_user_id=target_user_id,
        sent_at=sent_at,
        dialog_id=dialog_id,
        message_id=message_id,
        group_by=group_by,
        view=view,
        exact_dialog_id=exact_dialog_id,
        exact_topic_id=exact_topic_id,
        sent_after=sent_after,
        sent_before=sent_before,
        scope_dialog_ids=scope_dialog_ids,
    )


@dataclass(frozen=True)
class ProfileNavigationToken:
    """Account-bound local profile selection, separate from Telegram RPC cursors."""

    account: int
    entity: int
    section: str
    source_kind: str
    generation: int = 0
    scan: int = 0
    fingerprint: str = ""
    last_key: str = ""
    watermark: int = 0
    version: int = 1


def encode_profile_navigation(token: ProfileNavigationToken) -> str:
    from dataclasses import asdict

    return _encode_payload({"kind": "profile", **asdict(token)})


def decode_profile_navigation(value: str, *, account: int, entity: int, section: str) -> ProfileNavigationToken:
    payload = _decode_payload(value)
    if payload.pop("kind", None) != "profile" or payload.get("version") != 1:
        raise ValueError("Unsupported profile navigation")
    integers = ("account", "entity", "generation", "scan", "watermark", "version")
    strings = ("section", "source_kind", "fingerprint", "last_key")
    if set(payload) != set(integers + strings):
        raise ValueError("Invalid profile navigation fields")
    if any(type(payload[key]) is not int or cast(int, payload[key]) < 0 for key in integers):
        raise ValueError("Invalid profile navigation number")
    if any(not isinstance(payload[key], str) for key in strings):
        raise ValueError("Invalid profile navigation text")
    if (payload["account"], payload["entity"], payload["section"]) != (account, entity, section):
        raise ValueError("Profile navigation belongs to another account, entity, or section")
    return ProfileNavigationToken(**cast(dict, payload))


@dataclass(frozen=True, slots=True)
class DialogDirectoryNavigationToken:
    """Account and selector bound live directory traversal."""

    account_id: int
    fingerprint: str
    last_dialog_id: int
    upper_dialog_id: int
    order: str = "dialog_id_asc"
    last_message_at: int | None = None


def encode_dialog_directory_navigation(token: DialogDirectoryNavigationToken) -> str:
    _validate_dialog_directory_navigation(token)
    return _encode_payload(
        {
            "kind": "dialog_directory",
            "version": _DIRECTORY_TOKEN_VERSION,
            "order": token.order,
            "last_message_at": token.last_message_at,
            "account_id": token.account_id,
            "fingerprint": token.fingerprint,
            "last_dialog_id": token.last_dialog_id,
            "upper_dialog_id": token.upper_dialog_id,
        }
    )


def decode_dialog_directory_navigation(token: str) -> DialogDirectoryNavigationToken:
    if not isinstance(token, str) or len(token) > _DIRECTORY_TOKEN_MAX_SIZE:
        raise ValueError("Invalid directory navigation token")
    data = _decode_payload(token)
    if set(data) != {
        "kind",
        "version",
        "order",
        "account_id",
        "fingerprint",
        "last_dialog_id",
        "upper_dialog_id",
        "last_message_at",
    }:
        raise ValueError("Invalid directory navigation fields")
    if (
        data["kind"] != "dialog_directory"
        or data["version"] != _DIRECTORY_TOKEN_VERSION
        or type(data["version"]) is not int
        or data["order"] not in DIRECTORY_ORDERS
    ):
        raise ValueError("Invalid directory navigation kind or version")
    result = DialogDirectoryNavigationToken(
        account_id=cast(int, data["account_id"]),
        fingerprint=cast(str, data["fingerprint"]),
        last_dialog_id=cast(int, data["last_dialog_id"]),
        upper_dialog_id=cast(int, data["upper_dialog_id"]),
        order=cast(str, data["order"]),
        last_message_at=cast(int | None, data["last_message_at"]),
    )
    _validate_dialog_directory_navigation(result)
    return result


def _validate_dialog_directory_navigation(token: DialogDirectoryNavigationToken) -> None:
    if token.order not in DIRECTORY_ORDERS or (
        token.last_message_at is not None
        and (type(token.last_message_at) is not int or not -(2**63) <= token.last_message_at < 2**63)
    ):
        raise ValueError("Invalid directory navigation order or time")
    if type(token.account_id) is not int or token.account_id <= 0:
        raise ValueError("Invalid directory navigation account")
    if not _valid_directory_fingerprint(token.fingerprint):
        raise ValueError("Invalid directory navigation fingerprint")
    _validate_directory_anchor(token)


def _validate_directory_anchor(token: DialogDirectoryNavigationToken) -> None:
    if (
        type(token.last_dialog_id) is not int
        or type(token.upper_dialog_id) is not int
        or token.last_dialog_id > token.upper_dialog_id
    ):
        raise ValueError("Invalid directory navigation anchor")
    if not -(2**63) <= token.last_dialog_id < 2**63 or not -(2**63) <= token.upper_dialog_id < 2**63:
        raise ValueError("Invalid directory navigation anchor")


def _valid_directory_fingerprint(value: object) -> bool:
    return isinstance(value, str) and len(value) == _SHA256_HEX_LENGTH and all(c in "0123456789abcdef" for c in value)
