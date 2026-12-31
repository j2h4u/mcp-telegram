import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from pydantic import Field, StrictInt, model_validator

from ..dialog_selector import (
    EXACT_DIALOG_ID_DESCRIPTION,
    NATURAL_DIALOG_SELECTOR_DESCRIPTION,
    DialogSelectorError,
    required_dialog_selector,
)
from ..sync_read_model import (
    CoverageState,
    HistoryDepthState,
    HistoryScope,
    HistorySyncState,
    SyncReadModel,
    SyncReadModelContractError,
    decode_sync_read_model,
)
from ..temporal import parse_utc_boundary
from ._base import (
    DaemonConnection,
    DaemonNotRunningError,
    ToolAnnotations,
    ToolArgs,
    ToolResult,
    _check_daemon_response,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    structured_result,
)
from .dialog_resolution import project_dialog_resolution_error
from .structured import (
    DIALOG_AVAILABILITY_OUTPUT_SCHEMA,
    FOLDER_SNAPSHOT_OUTPUT_SCHEMA,
    TELEGRAM_CONTENT_OUTPUT_SCHEMA,
    WARNINGS_OUTPUT_SCHEMA,
    StructuredWarning,
    structured_warning,
    telegram_content,
)

logger = logging.getLogger(__name__)

_DIRECTORY_ORDERS = (
    "dialog_id_asc",
    "last_message_at_asc",
    "last_message_at_desc",
    "first_message_at_asc",
    "first_message_at_desc",
)

LIST_DIALOGS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "view": {"type": "string", "enum": ["dialogs", "folders"]},
        "account_id": {"type": "integer"},
        "catalog_version": {"type": ["string", "null"]},
        "dialogs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": ["string", "null"]},
                    "display_name_source": {
                        "type": ["string", "null"],
                        "enum": ["name", "username", "numeric", None],
                    },
                    "type": {"type": ["string", "null"]},
                    "topic_capability": {"type": "string", "enum": ["supported", "unsupported", "unknown"]},
                    "is_self": {"type": "boolean"},
                    "last_message_at": {"type": ["integer", "string", "null"]},
                    "first_message_at": {
                        "type": ["integer", "string", "null"],
                        "description": "Time of the earliest retained published message; equals the chat start only when history_depth_state shows complete history. Null when no message is retained.",
                    },
                    "last_message_direction": {
                        "enum": ["incoming", "outgoing"],
                        "description": "Who wrote the latest message: incoming (the other side) or outgoing (you). Omitted when retained history does not reach the latest known message.",
                    },
                    "has_draft": {
                        "type": "boolean",
                        "description": "True when an active draft is retained for this dialog. False only when draft_coverage.state is complete and no draft is retained. Omitted otherwise.",
                    },
                    "draft_count": {
                        "type": "integer",
                        "description": "Number of retained active drafts in this dialog; can exceed 1 in forum topics. Present exactly when has_draft is present.",
                    },
                    "draft_updated_at": {
                        "type": ["integer", "string"],
                        "description": "ISO-8601 time in the response timezone (see time_context) when Telegram first showed the content still retained for the newest draft of this dialog. Later updates that confirm unchanged content leave it in place. Present only with has_draft=true.",
                    },
                    "unread_count": {
                        "type": ["integer", "null"],
                        "description": "Telegram's own unread counter. It includes service messages (joins, pins), which get_inbox does not count.",
                    },
                    "sync_coverage_pct": {"type": ["integer", "null"]},
                    "saved_message_count": {"type": "integer"},
                    "history_scope": {"type": "string", "enum": [item.value for item in HistoryScope]},
                    "history_depth_state": {
                        "type": "string",
                        "enum": [item.value for item in HistoryDepthState],
                    },
                    "history_sync_state": {
                        "type": "string",
                        "enum": [item.value for item in HistorySyncState],
                    },
                    "history_complete_at": {"type": ["integer", "null"]},
                    "last_delta_checked_at": {"type": ["integer", "null"]},
                    "coverage_state": {"type": "string", "enum": [item.value for item in CoverageState]},
                    "local_knowledge_at": {"type": ["integer", "null"]},
                    "local_knowledge_age_seconds": {"type": ["integer", "null"]},
                    "access_lost_at": {"type": ["integer", "null"]},
                    "members": {"type": ["integer", "null"]},
                    "joined_at": {
                        "type": "integer",
                        "description": "Telegram-provided time the account joined; omitted when unknown.",
                    },
                    "created_at": {
                        "type": "integer",
                        "description": "Telegram-provided dialog creation time; omitted when unknown.",
                    },
                    "unread_in": {"type": ["integer", "null"]},
                    "unread_out": {"type": ["integer", "null"]},
                    "unread_mentions_count": {"type": ["integer", "null"]},
                    "unread_reactions_count": {"type": ["integer", "null"]},
                    "scheduled_count": {
                        "type": "integer",
                        "description": "Count of future scheduled messages in this dialog.",
                    },
                    "next_scheduled_at": {
                        "type": ["integer", "null"],
                        "description": "Earliest pending scheduled publication timestamp, if any.",
                    },
                    "unresolved_scheduled_count": {
                        "type": "integer",
                        "description": "Due or timestamp-unknown pending queue records retained in this dialog.",
                    },
                    "scheduled_coverage": {"type": ["object", "null"]},
                    "inclusion_basis": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Stable own-only classifier basis when this row is in own scope.",
                    },
                    "availability": DIALOG_AVAILABILITY_OUTPUT_SCHEMA,
                    "folder_ids": {"type": "array", "items": {"type": "integer"}},
                    "folders": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "title": TELEGRAM_CONTENT_OUTPUT_SCHEMA,
                            },
                            "required": ["id", "title"],
                            "additionalProperties": False,
                        },
                    },
                    "archived": {"type": ["boolean", "null"]},
                },
                "required": [
                    "id",
                    "name",
                    "type",
                    "topic_capability",
                    "last_message_at",
                    "first_message_at",
                    "unread_count",
                    "sync_coverage_pct",
                    "saved_message_count",
                    "history_scope",
                    "history_depth_state",
                    "history_sync_state",
                    "history_complete_at",
                    "last_delta_checked_at",
                    "coverage_state",
                    "local_knowledge_at",
                    "local_knowledge_age_seconds",
                    "access_lost_at",
                    "members",
                    "unread_in",
                    "unread_out",
                    "unread_mentions_count",
                    "unread_reactions_count",
                    "scheduled_count",
                    "next_scheduled_at",
                    "unresolved_scheduled_count",
                    "scheduled_coverage",
                    "inclusion_basis",
                    "folder_ids",
                    "folders",
                    "archived",
                    "is_self",
                ],
                "additionalProperties": False,
            },
        },
        "folders": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "title": TELEGRAM_CONTENT_OUTPUT_SCHEMA,
                    "dialog_count": {"type": "integer"},
                    "unread_dialog_count": {
                        "type": ["integer", "null"],
                        "description": "Dialogs that list_dialogs returns for this folder with unread_only=true: unread messages, mentions, reactions or an unread mark.",
                    },
                    "unread_count": {"type": ["integer", "null"]},
                    "last_message_at": {"type": ["integer", "string", "null"]},
                    "unknown_membership_count": {"type": "integer"},
                },
                "required": [
                    "id",
                    "title",
                    "dialog_count",
                    "unread_dialog_count",
                    "unread_count",
                    "last_message_at",
                    "unknown_membership_count",
                ],
                "additionalProperties": False,
            },
        },
        "count": {"type": "integer"},
        "navigation": {
            "type": "object",
            "properties": {
                "has_more": {
                    "type": "boolean",
                    "description": "Unexamined local candidates remain; a short or empty page may still have a continuation.",
                },
                "order": {"enum": list(_DIRECTORY_ORDERS)},
                "consistency": {
                    "const": "live",
                    "description": "Each page sees current local state; restart for a fresh traversal.",
                },
                "next_navigation": {"type": ["string", "null"]},
            },
            "required": ["has_more", "order", "consistency"],
            "additionalProperties": False,
        },
        "filters": {
            "type": "object",
            "properties": {
                "exclude_archived": {"type": "boolean"},
                "ignore_pinned": {"type": "boolean"},
                "filter": {"type": ["string", "null"]},
                "message_state": {
                    "type": "string",
                    "enum": ["sent", "scheduled", "draft", "all"],
                    "description": "Filter dialog summaries by pending scheduled or active draft lifecycle state.",
                },
                "scope": {"type": "string", "enum": ["all", "own_only"]},
                "folder_id": {"type": ["integer", "null"]},
                "limit": {"type": ["integer", "null"]},
                "view": {"type": "string", "enum": ["dialogs", "folders"]},
                "dialog_type": {
                    "type": ["string", "null"],
                    "enum": ["user", "bot", "service", "channel", "supergroup", "forum", "group", "unknown", None],
                },
                "exclude_self": {"type": "boolean"},
                "unread_only": {"type": "boolean"},
                "last_message_since_utc": {"type": ["string", "null"]},
                "last_message_until_utc": {"type": ["string", "null"]},
                "first_message_since_utc": {"type": ["string", "null"]},
                "first_message_until_utc": {"type": ["string", "null"]},
                "last_message_direction": {"type": ["string", "null"], "enum": ["incoming", "outgoing", None]},
                "navigation": {"type": ["string", "null"]},
                "order": {
                    "type": ["string", "null"],
                    "enum": [item for item in _DIRECTORY_ORDERS if item != "dialog_id_asc"] + [None],
                },
            },
            "required": [
                "exclude_archived",
                "ignore_pinned",
                "filter",
                "message_state",
                "scope",
                "folder_id",
                "limit",
                "view",
            ],
            "additionalProperties": False,
        },
        "snapshot_age_h": {"type": ["integer", "null"]},
        "scheduled_coverage": {"type": "object"},
        "draft_coverage": {"type": "object"},
        "directory_coverage": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["never", "in_progress", "stale", "complete"]},
                "publication_generation": {"type": ["integer", "null"]},
                "observation_started_at": {"type": ["integer", "null"]},
                "age_seconds": {"type": ["integer", "null"]},
                "refresh_status": {"type": ["string", "null"]},
                "reason": {"type": ["string", "null"]},
                "lookup_complete": {"type": "boolean"},
                "lookup_fresh": {"type": "boolean"},
            },
            "required": [
                "status",
                "publication_generation",
                "observation_started_at",
                "age_seconds",
                "refresh_status",
                "reason",
                "lookup_complete",
                "lookup_fresh",
            ],
            "additionalProperties": False,
        },
        "bootstrap_pending": {"type": "boolean"},
        "scope": {"type": "string", "enum": ["all", "own_only"]},
        "folder_snapshot": FOLDER_SNAPSHOT_OUTPUT_SCHEMA,
        "folder_membership_unknown_count": {"type": "integer"},
        "warnings": WARNINGS_OUTPUT_SCHEMA,
    },
    "required": [
        "view",
        "dialogs",
        "count",
        "filters",
        "snapshot_age_h",
        "scheduled_coverage",
        "directory_coverage",
        "bootstrap_pending",
        "scope",
        "folder_snapshot",
        "folder_membership_unknown_count",
        "warnings",
    ],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class _FolderSnapshotSurface:
    generation: int | None
    status: str
    completed_at: int | None
    age_seconds: int | None
    complete: bool

    def to_wire(self) -> dict[str, object]:
        return {
            "generation": self.generation,
            "status": self.status,
            "completed_at": self.completed_at,
            "age_seconds": self.age_seconds,
            "complete": self.complete,
        }


@dataclass(frozen=True, slots=True)
class _DialogSurface:
    model: SyncReadModel
    dialog_id: int
    name: str | None
    display_name_source: str | None
    dialog_type: str | None
    topic_capability: str
    last_message_at: int | str | None
    first_message_at: int | str | None
    last_message_direction: str | None
    has_draft: bool | None
    draft_count: int | None
    draft_updated_at: int | str | None
    unread_count: int | None
    access_lost_at: int | None
    members: int | None
    joined_at: int | None
    created_at: int | None
    unread_in: int | None
    unread_out: int | None
    unread_mentions_count: int | None
    unread_reactions_count: int | None
    scheduled_count: int
    next_scheduled_at: int | None
    unresolved_scheduled_count: int
    scheduled_coverage: dict[str, object] | None
    inclusion_basis: list[str] | None
    availability: dict[str, object] | None
    folder_ids: list[int]
    folders: list[tuple[int, str]]
    archived: bool | None
    is_self: bool


@dataclass(frozen=True, slots=True)
class _FolderSummarySurface:
    folder_id: int
    title: str
    dialog_count: int
    unread_dialog_count: int | None
    unread_count: int | None
    last_message_at: int | None
    unknown_membership_count: int


@dataclass(frozen=True, slots=True)
class _ListDialogsSurface:
    dialogs: list[_DialogSurface]
    snapshot_age_h: int | None
    bootstrap_pending: bool
    scope: str
    folder_snapshot: _FolderSnapshotSurface
    directory_coverage: dict[str, object]
    scheduled_coverage: dict[str, object]
    draft_coverage: dict[str, object]
    folder_membership_unknown_count: int
    navigation: dict[str, object] | None


def _list_dialogs_contract_error(detail: str) -> ToolResult:
    return error_result(
        f"Error: daemon_protocol_error: invalid list_dialogs contract ({detail}).\n"
        "Action: Restart the daemon with the same mcp-telegram build, then retry ListDialogs."
    )


def _required(data: Mapping[str, object], name: str, *, context: str) -> object:
    if name not in data:
        raise SyncReadModelContractError(f"missing {context} field: {name}")
    return data[name]


def _strict_int(data: Mapping[str, object], name: str, *, context: str) -> int:
    value = _required(data, name, context=context)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SyncReadModelContractError(f"{context}.{name} must be an integer")
    return value


def _strict_optional_int(data: Mapping[str, object], name: str, *, context: str) -> int | None:
    value = _required(data, name, context=context)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SyncReadModelContractError(f"{context}.{name} must be an integer or null")
    return value


def _strict_optional_string(data: Mapping[str, object], name: str, *, context: str) -> str | None:
    value = _required(data, name, context=context)
    if value is None or isinstance(value, str):
        return value
    raise SyncReadModelContractError(f"{context}.{name} must be a string or null")


def _strict_display_name_source(data: Mapping[str, object], *, context: str) -> str | None:
    value = data.get("display_name_source")
    if value is None:
        return None
    if value not in {"name", "username", "numeric"}:
        raise SyncReadModelContractError(f"{context}.display_name_source is invalid")
    return cast(str, value)


def _strict_optional_timestamp(data: Mapping[str, object], name: str, *, context: str) -> int | str | None:
    value = _required(data, name, context=context)
    if value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    raise SyncReadModelContractError(f"{context}.{name} must be an integer, string, or null")


def _strict_message_direction(data: Mapping[str, object], *, context: str) -> str | None:
    value = data.get("last_message_direction")
    if value is None or value in ("incoming", "outgoing"):
        return cast(str | None, value)
    raise SyncReadModelContractError(f"{context}.last_message_direction must be incoming, outgoing, or absent")


def _strict_bool(data: Mapping[str, object], name: str, *, context: str) -> bool:
    value = _required(data, name, context=context)
    if not isinstance(value, bool):
        raise SyncReadModelContractError(f"{context}.{name} must be a boolean")
    return value


def _strict_optional_bool(data: Mapping[str, object], name: str, *, context: str) -> bool | None:
    value = _required(data, name, context=context)
    if value is None or isinstance(value, bool):
        return value
    raise SyncReadModelContractError(f"{context}.{name} must be a boolean or null")


def _strict_string_list_or_none(data: Mapping[str, object], name: str, *, context: str) -> list[str] | None:
    value = _required(data, name, context=context)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SyncReadModelContractError(f"{context}.{name} must be an array of strings or null")
    return value


def _strict_object(data: Mapping[str, object], name: str, *, context: str) -> dict[str, object]:
    """Return a required JSON object as the daemon sent it, without reshaping it."""
    value = _required(data, name, context=context)
    if not isinstance(value, Mapping):
        raise SyncReadModelContractError(f"{context}.{name} must be an object")
    return dict(value)


def _strict_int_list(data: Mapping[str, object], name: str, *, context: str) -> list[int]:
    value = _required(data, name, context=context)
    if not isinstance(value, list) or not all(isinstance(item, int) and not isinstance(item, bool) for item in value):
        raise SyncReadModelContractError(f"{context}.{name} must be an array of integers")
    return value


def _strict_folders(data: Mapping[str, object], *, context: str) -> list[tuple[int, str]]:
    value = _required(data, "folders", context=context)
    if not isinstance(value, list):
        raise SyncReadModelContractError(f"{context}.folders must be an array")
    folders: list[tuple[int, str]] = []
    for index, item in enumerate(value):
        item_context = f"{context}.folders[{index}]"
        if not isinstance(item, Mapping):
            raise SyncReadModelContractError(f"{item_context} must be an object")
        folder_id = _strict_int(item, "id", context=item_context)
        title = _required(item, "title", context=item_context)
        if not isinstance(title, str):
            raise SyncReadModelContractError(f"{item_context}.title must be a string")
        folders.append((folder_id, title))
    return folders


def _strict_folder_snapshot(value: object) -> _FolderSnapshotSurface:
    if not isinstance(value, Mapping):
        raise SyncReadModelContractError("folder_snapshot must be an object")
    context = "folder_snapshot"
    generation = _strict_optional_int(value, "generation", context=context)
    completed_at = _strict_optional_int(value, "completed_at", context=context)
    age_seconds = _strict_optional_int(value, "age_seconds", context=context)
    status = _required(value, "status", context=context)
    complete = _required(value, "complete", context=context)
    if not isinstance(status, str) or status not in {"fresh", "stale", "unavailable"}:
        raise SyncReadModelContractError("folder_snapshot.status is invalid")
    if not isinstance(complete, bool):
        raise SyncReadModelContractError("folder_snapshot.complete must be a boolean")
    return _FolderSnapshotSurface(generation, cast(str, status), completed_at, age_seconds, complete)


def _strict_directory_coverage(value: object, *, context: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise SyncReadModelContractError(f"{context} must be an object")
    status = _required(value, "status", context=context)
    if not isinstance(status, str) or status not in {"never", "in_progress", "stale", "complete"}:
        raise SyncReadModelContractError(f"{context}.status is invalid")
    lookup_complete = _required(value, "lookup_complete", context=context)
    if not isinstance(lookup_complete, bool):
        raise SyncReadModelContractError(f"{context}.lookup_complete must be a boolean")
    lookup_fresh = _required(value, "lookup_fresh", context=context)
    if not isinstance(lookup_fresh, bool):
        raise SyncReadModelContractError(f"{context}.lookup_fresh must be a boolean")

    coverage: dict[str, object] = {
        "status": status,
        "lookup_complete": lookup_complete,
        "lookup_fresh": lookup_fresh,
    }
    optional_fields = {
        "publication_generation": _strict_optional_int,
        "observation_started_at": _strict_optional_int,
        "age_seconds": _strict_optional_int,
        "refresh_status": _strict_optional_string,
        "reason": _strict_optional_string,
    }
    for name, validator in optional_fields.items():
        if name in value:
            coverage[name] = validator(value, name, context=context)
    return coverage


def _strict_dialog(value: object, index: int) -> _DialogSurface:
    context = f"dialogs[{index}]"
    if not isinstance(value, Mapping):
        raise SyncReadModelContractError(f"{context} must be an object")
    capability = _required(value, "topic_capability", context=context)
    if capability not in ("supported", "unsupported", "unknown"):
        raise SyncReadModelContractError(f"{context}.topic_capability is invalid")
    return _DialogSurface(
        model=decode_sync_read_model(value),
        dialog_id=_strict_int(value, "id", context=context),
        name=_strict_optional_string(value, "name", context=context),
        display_name_source=_strict_display_name_source(value, context=context),
        dialog_type=_strict_optional_string(value, "type", context=context),
        topic_capability=capability,
        last_message_at=_strict_optional_timestamp(value, "last_message_at", context=context),
        first_message_at=_strict_optional_timestamp(value, "first_message_at", context=context),
        last_message_direction=_strict_message_direction(value, context=context),
        has_draft=_strict_optional_bool(value, "has_draft", context=context) if "has_draft" in value else None,
        draft_count=_strict_optional_int(value, "draft_count", context=context) if "draft_count" in value else None,
        draft_updated_at=(
            _strict_optional_timestamp(value, "draft_updated_at", context=context)
            if "draft_updated_at" in value
            else None
        ),
        unread_count=_strict_optional_int(value, "unread_count", context=context),
        access_lost_at=_strict_optional_int(value, "access_lost_at", context=context),
        members=_strict_optional_int(value, "members", context=context),
        joined_at=_strict_optional_int(value, "joined_at", context=context),
        created_at=_strict_optional_int(value, "created_at", context=context),
        unread_in=_strict_optional_int(value, "unread_in", context=context),
        unread_out=_strict_optional_int(value, "unread_out", context=context),
        unread_mentions_count=_strict_optional_int(value, "unread_mentions_count", context=context),
        unread_reactions_count=_strict_optional_int(value, "unread_reactions_count", context=context),
        scheduled_count=_strict_int(value, "scheduled_count", context=context),
        next_scheduled_at=_strict_optional_int(value, "next_scheduled_at", context=context),
        unresolved_scheduled_count=_strict_int(value, "unresolved_scheduled_count", context=context),
        scheduled_coverage=(
            dict(value["scheduled_coverage"]) if isinstance(value.get("scheduled_coverage"), Mapping) else None
        ),
        inclusion_basis=_strict_string_list_or_none(value, "inclusion_basis", context=context),
        availability=dict(value["availability"]) if isinstance(value.get("availability"), Mapping) else None,
        folder_ids=_strict_int_list(value, "folder_ids", context=context),
        folders=_strict_folders(value, context=context),
        archived=_strict_optional_bool(value, "archived", context=context),
        is_self=_strict_bool(value, "is_self", context=context),
    )


def _strict_directory_navigation(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SyncReadModelContractError("navigation must be an object")
    has_more = value.get("has_more")
    cursor = value.get("next_navigation")
    if (
        not isinstance(has_more, bool)
        or value.get("order") not in _DIRECTORY_ORDERS
        or value.get("consistency") != "live"
    ):
        raise SyncReadModelContractError("invalid directory navigation")
    if not _valid_directory_cursor(has_more, cursor):
        raise SyncReadModelContractError("invalid directory navigation")
    return {"has_more": has_more, "order": value["order"], "consistency": "live", "next_navigation": cursor}


def _valid_directory_cursor(has_more: bool, cursor: object) -> bool:
    if has_more:
        return isinstance(cursor, str) and bool(cursor)
    return cursor is None


def _strict_list_dialogs_data(
    response: Mapping[str, object],
) -> _ListDialogsSurface:
    raw_data = response.get("data")
    if not isinstance(raw_data, Mapping):
        raise SyncReadModelContractError("data must be an object")
    raw_dialogs = _required(raw_data, "dialogs", context="list_dialogs")
    if not isinstance(raw_dialogs, list):
        raise SyncReadModelContractError("dialogs must be an array")
    dialogs = [_strict_dialog(raw_dialog, index) for index, raw_dialog in enumerate(raw_dialogs)]
    bootstrap_pending = _strict_bool(raw_data, "bootstrap_pending", context="list_dialogs")
    scope = _required(raw_data, "scope", context="list_dialogs")
    if not isinstance(scope, str) or scope not in {"all", "own_only"}:
        raise SyncReadModelContractError("scope must be all or own_only")
    return _ListDialogsSurface(
        dialogs=dialogs,
        snapshot_age_h=_strict_optional_int(raw_data, "snapshot_age_h", context="list_dialogs"),
        bootstrap_pending=bootstrap_pending,
        scope=cast(str, scope),
        folder_snapshot=_strict_folder_snapshot(_required(raw_data, "folder_snapshot", context="list_dialogs")),
        directory_coverage=_strict_object(raw_data, "directory_coverage", context="list_dialogs"),
        scheduled_coverage=_strict_object(raw_data, "scheduled_coverage", context="list_dialogs"),
        draft_coverage=_strict_object(raw_data, "draft_coverage", context="list_dialogs"),
        folder_membership_unknown_count=(
            _strict_int(raw_data, "folder_membership_unknown_count", context="list_dialogs")
            if "folder_membership_unknown_count" in raw_data
            else 0
        ),
        navigation=_strict_directory_navigation(raw_data.get("navigation")),
    )


def _strict_folder_summaries(
    response: Mapping[str, object],
) -> tuple[list[_FolderSummarySurface], _FolderSnapshotSurface, dict[str, object], int, str | None]:
    raw_data = response.get("data")
    if not isinstance(raw_data, Mapping):
        raise SyncReadModelContractError("data must be an object")
    raw_folders = _required(raw_data, "folders", context="list_folders")
    if not isinstance(raw_folders, list):
        raise SyncReadModelContractError("folders must be an array")
    folders: list[_FolderSummarySurface] = []
    for index, value in enumerate(raw_folders):
        context = f"folders[{index}]"
        if not isinstance(value, Mapping):
            raise SyncReadModelContractError(f"{context} must be an object")
        title = _required(value, "title", context=context)
        if not isinstance(title, str):
            raise SyncReadModelContractError(f"{context}.title must be a string")
        folders.append(
            _FolderSummarySurface(
                folder_id=_strict_int(value, "id", context=context),
                title=title,
                dialog_count=_strict_int(value, "dialog_count", context=context),
                unread_dialog_count=_strict_optional_int(value, "unread_dialog_count", context=context),
                unread_count=_strict_optional_int(value, "unread_count", context=context),
                last_message_at=_strict_optional_int(value, "last_message_at", context=context),
                unknown_membership_count=(
                    _strict_int(value, "unknown_membership_count", context=context)
                    if "unknown_membership_count" in value
                    else 0
                ),
            )
        )
    return (
        folders,
        _strict_folder_snapshot(_required(raw_data, "folder_snapshot", context="list_folders")),
        _strict_directory_coverage(
            _required(raw_data, "directory_coverage", context="list_folders"),
            context="directory_coverage",
        ),
        _strict_int(raw_data, "account_id", context="list_folders"),
        _strict_optional_string(raw_data, "catalog_version", context="list_folders"),
    )


LIST_TOPICS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "dialog": {"type": "string"},
        "dialog_id": {"type": ["integer", "null"]},
        "catalog": {
            "type": "object",
            "properties": {
                "coverage": {"enum": ["not_observed", "partial", "complete", "not_applicable"]},
                "completed_at": {"type": ["integer", "null"]},
                "pending": {"type": "boolean"},
                "reason": {"type": ["string", "null"]},
                "retry_at": {"type": ["integer", "null"]},
            },
            "required": ["coverage", "completed_at", "pending", "reason", "retry_at"],
            "additionalProperties": False,
        },
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic_id": {"type": "integer"},
                    "title": {"type": ["string", "null"]},
                    "title_content": TELEGRAM_CONTENT_OUTPUT_SCHEMA,
                    "icon": {
                        "type": "object",
                        "properties": {
                            "emoji": {"type": ["string", "null"]},
                            "color": {"type": ["string", "null"]},
                        },
                        "required": ["emoji", "color"],
                        "additionalProperties": False,
                    },
                    "pinned": {"type": ["boolean", "null"]},
                    "hidden": {"type": ["boolean", "null"]},
                    "snapshot_at": {"type": ["integer", "null"]},
                },
                "required": ["topic_id", "title"],
                "additionalProperties": False,
            },
        },
        "count": {"type": "integer"},
        "empty_reason": {
            "type": ["string", "null"],
            "description": (
                "no_active_topics requires a completed catalog enumeration. Other reasons "
                "describe unavailable or partial local evidence, or a dialog without topic support."
            ),
        },
    },
    "required": ["dialog", "dialog_id", "topics", "count", "empty_reason", "catalog"],
    "additionalProperties": False,
}


class ListDialogs(ToolArgs):
    """Inspect Telegram dialogs or the custom-folder structure that organizes them.

    Use view="folders" for a compact folder-level overview, including empty folders,
    membership counts, unread counts, and last activity. Use the default view="dialogs"
    with folder_id to inspect the chats contained in one folder.

    Returns both archived and non-archived dialogs by default (Telegram uses archiving as a UI
    organization tool, not data archival). Set exclude_archived=True to show only non-archived
    dialogs (equivalent to old archived=False behavior).

    Pass `filter` to narrow by dialog name: case- and script-insensitive fuzzy match.
    Order: substring in latinized space → word-initials acronym (for 2-4 char queries,
    e.g. "ЖС" → "KS x Женские Сезоны") → typo-tolerant partial ratio. Prefer a filter
    over loading the full list.

    DM rows include 'unread_in' (incoming unread by me) and 'unread_out' (outgoing
    unread by peer) when known; unknown counts and non-DM fields are omitted.

    Dialog rows include a local scheduled buffer summary and draft presence summary
    (without draft body text). Use message_state="scheduled" for dialogs with future or
    unresolved pending queue facts, or message_state="draft" for dialogs with active
    drafts; "all" is the default. Set unread_only=True to keep only dialogs where
    Telegram reports unread activity (unread messages, mentions, reactions, or an
    unread mark).
    Use scope="own_only" for direct user and bot chats, your personal or administered
    broadcast channels, and the discussion group linked to your personal channel.

    A new type, self-exclusion or message-time filter, or navigation="start", selects
    bounded live pages (default limit 100). has_more means unexamined local candidates
    remain: a short or empty page may still have next_navigation. Repeat the same
    selectors when continuing, and start again for a fresh traversal. Restart navigation
    after a service update. Time order ignores pins; use ignore_pinned to exclude them.

    History state and its completion boundary are reported separately from message delivery.
    Call `get_sync_status` for retention policy, history boundary and separate delivery diagnostics.
    """

    view: Literal["dialogs", "folders"] = "dialogs"
    exclude_archived: bool = False
    ignore_pinned: bool = False
    filter: str | None = Field(default=None, max_length=200)
    message_state: Literal["sent", "scheduled", "draft", "all"] = "all"
    scope: Literal["all", "own_only"] = "all"
    folder_id: int | None = Field(default=None, ge=0)
    dialog_type: Literal["user", "bot", "service", "channel", "supergroup", "forum", "group", "unknown"] | None = None
    exclude_self: bool = False
    unread_only: bool = Field(
        default=False,
        description="Keep only dialogs where Telegram reports unread activity: unread messages, mentions, reactions, or an unread mark (the same rule as get_unread_summary). Dialogs whose unread facts were never observed are excluded.",
    )
    last_message_since_utc: str | None = Field(
        default=None,
        description="Inclusive UTC bound on the latest observed message creation time; unknown times are excluded.",
    )
    last_message_until_utc: str | None = Field(
        default=None,
        description="Exclusive UTC bound on the latest observed message creation time; unknown times are excluded.",
    )
    first_message_since_utc: str | None = Field(
        default=None,
        description="Inclusive UTC bound on the earliest retained message creation time (use it to find new conversations); dialogs without retained messages are excluded.",
    )
    first_message_until_utc: str | None = Field(
        default=None,
        description="Exclusive UTC bound on the earliest retained message creation time; dialogs without retained messages are excluded.",
    )
    last_message_direction: Literal["incoming", "outgoing"] | None = Field(
        default=None,
        description="Keep dialogs whose latest message is incoming (written by the other side, so the ball is on your side) or outgoing (written by you). Dialogs where retained history does not reach the latest known message are excluded.",
    )
    order: (
        Literal["last_message_at_asc", "last_message_at_desc", "first_message_at_asc", "first_message_at_desc"] | None
    ) = Field(
        default=None,
        description="Sort by latest (last_message_at_*) or earliest retained (first_message_at_*) message time; unknown times last, ties by dialog ID ascending. Folder pages default to descending latest-message time.",
    )
    navigation: str | None = Field(
        default=None,
        min_length=1,
        description="Start a live bounded directory traversal with 'start', or continue with its opaque token.",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        le=500,
        description="Optional maximum number of dialogs to return after all filters are applied.",
    )

    @model_validator(mode="after")
    def validate_view_filters(self) -> ListDialogs:
        uses_dialog_filters = any(
            (
                self.exclude_archived,
                self.ignore_pinned,
                self.filter is not None,
                self.message_state != "all",
                self.scope != "all",
                self.folder_id is not None,
                self.limit is not None,
                self.dialog_type is not None,
                self.exclude_self,
                self.unread_only,
                self.last_message_since_utc is not None,
                self.last_message_until_utc is not None,
                self.first_message_since_utc is not None,
                self.first_message_until_utc is not None,
                self.last_message_direction is not None,
                self.navigation is not None,
                self.order is not None,
            )
        )
        if self.view == "folders" and uses_dialog_filters:
            raise ValueError("Dialog filters are only available with view='dialogs'.")
        _validate_boundary_pair(self.last_message_since_utc, self.last_message_until_utc, "last_message")
        _validate_boundary_pair(self.first_message_since_utc, self.first_message_until_utc, "first_message")
        return self


def _validate_boundary_pair(since_value: str | None, until_value: str | None, prefix: str) -> None:
    since = _directory_boundary(since_value, f"{prefix}_since_utc")
    until = _directory_boundary(until_value, f"{prefix}_until_utc")
    if since is not None and until is not None and since >= until:
        raise ValueError(f"{prefix}_since_utc must be earlier than {prefix}_until_utc.")


def _list_dialogs_filters(args: ListDialogs) -> dict[str, object]:
    filters: dict[str, object] = {
        "exclude_archived": args.exclude_archived,
        "ignore_pinned": args.ignore_pinned,
        "filter": args.filter,
        "message_state": args.message_state,
        "scope": args.scope,
        "folder_id": args.folder_id,
        "limit": args.limit,
        "view": args.view,
    }
    if _directory_audit_requested(args):
        filters.update(
            dialog_type=args.dialog_type,
            exclude_self=args.exclude_self,
            unread_only=args.unread_only,
            last_message_since_utc=args.last_message_since_utc,
            last_message_until_utc=args.last_message_until_utc,
            first_message_since_utc=args.first_message_since_utc,
            first_message_until_utc=args.first_message_until_utc,
            last_message_direction=args.last_message_direction,
            navigation=args.navigation,
        )
        if args.order is not None:
            filters["order"] = args.order
    return filters


def _directory_audit_requested(args: ListDialogs) -> bool:
    return any(
        (
            args.dialog_type is not None,
            args.exclude_self,
            args.unread_only,
            args.message_state == "draft",
            args.last_message_since_utc is not None,
            args.last_message_until_utc is not None,
            args.first_message_since_utc is not None,
            args.first_message_until_utc is not None,
            args.last_message_direction is not None,
            args.navigation is not None,
            args.order is not None,
        )
    )


def _directory_boundary(value: str | None, field: str) -> datetime | None:
    parse_utc_boundary(value, field=field)
    return datetime.fromisoformat(value) if value is not None else None


def _directory_boundary_seconds(value: str | None, field: str) -> int | None:
    boundary = _directory_boundary(value, field)
    if boundary is None:
        return None
    delta = boundary - datetime(1970, 1, 1, tzinfo=UTC)
    return delta.days * 86400 + delta.seconds + int(delta.microseconds != 0)


async def _fetch_directory_audit(conn: DaemonConnection, args: ListDialogs) -> dict:
    return await conn.list_dialogs(
        exclude_archived=args.exclude_archived,
        ignore_pinned=args.ignore_pinned,
        filter=args.filter,
        message_state=args.message_state,
        scope=args.scope,
        folder_id=args.folder_id,
        limit=args.limit,
        dialog_type=args.dialog_type,
        exclude_self=args.exclude_self,
        unread_only=args.unread_only,
        last_message_since_utc=_directory_boundary_seconds(args.last_message_since_utc, "last_message_since_utc"),
        last_message_until_utc=_directory_boundary_seconds(args.last_message_until_utc, "last_message_until_utc"),
        first_message_since_utc=_directory_boundary_seconds(args.first_message_since_utc, "first_message_since_utc"),
        first_message_until_utc=_directory_boundary_seconds(args.first_message_until_utc, "first_message_until_utc"),
        last_message_direction=args.last_message_direction,
        navigation=args.navigation,
        order=args.order,
    )


async def _fetch_directory(conn: DaemonConnection, args: ListDialogs) -> dict:
    if args.view == "folders":
        return await conn.list_folders()
    if _directory_audit_requested(args):
        return await _fetch_directory_audit(conn, args)
    return await conn.list_dialogs(
        exclude_archived=args.exclude_archived,
        ignore_pinned=args.ignore_pinned,
        filter=args.filter,
        message_state=args.message_state,
        scope=args.scope,
        folder_id=args.folder_id,
        limit=args.limit,
    )


def _directory_surface(response: Mapping[str, object], args: ListDialogs) -> _ListDialogsSurface:
    surface = _strict_list_dialogs_data(response)
    if _directory_audit_requested(args) and surface.navigation is None:
        raise SyncReadModelContractError("directory navigation is missing")
    return surface


def _directory_navigation_output(surface: _ListDialogsSurface) -> dict[str, object]:
    return {} if surface.navigation is None else {"navigation": surface.navigation}


def _folder_view_result(args: ListDialogs, response: Mapping[str, object]) -> ToolResult:
    try:
        folders, snapshot, directory_coverage, account_id, catalog_version = _strict_folder_summaries(response)
    except SyncReadModelContractError as exc:
        return _list_dialogs_contract_error(str(exc))
    warnings: list[StructuredWarning] = []
    if snapshot.status != "fresh":
        warnings.append(
            structured_warning(
                "folder_snapshot_stale" if snapshot.status == "stale" else "folder_snapshot_unavailable",
                f"Folder snapshot status is {snapshot.status}.",
                severity="warning",
                action="Treat this folder structure as incomplete until the daemon refreshes it.",
            )
        )
    structured_folders = [
        {
            "id": folder.folder_id,
            "title": telegram_content(folder.title, "message_text"),
            "dialog_count": folder.dialog_count,
            "unread_dialog_count": folder.unread_dialog_count,
            "unread_count": folder.unread_count,
            "last_message_at": folder.last_message_at,
            "unknown_membership_count": folder.unknown_membership_count,
        }
        for folder in folders
    ]
    raw_data = response.get("data")
    scheduled_coverage = (
        dict(raw_data["scheduled_coverage"])
        if isinstance(raw_data, Mapping) and isinstance(raw_data.get("scheduled_coverage"), Mapping)
        else {"state": "unknown", "account_id": None, "reason": "coverage_not_returned_for_folder_view"}
    )
    return structured_result(
        {
            "view": "folders",
            "account_id": account_id,
            "catalog_version": catalog_version,
            "dialogs": [],
            "folders": structured_folders,
            "count": len(structured_folders),
            "filters": _list_dialogs_filters(args),
            "snapshot_age_h": None,
            "scheduled_coverage": scheduled_coverage,
            "bootstrap_pending": not snapshot.complete,
            "scope": "all",
            "folder_snapshot": snapshot.to_wire(),
            "directory_coverage": directory_coverage,
            "folder_membership_unknown_count": sum(folder.unknown_membership_count for folder in folders),
            "warnings": warnings,
        },
        result_count=len(structured_folders),
    )


def _known_message_direction(dialog: _DialogSurface) -> dict[str, str]:
    return {} if dialog.last_message_direction is None else {"last_message_direction": dialog.last_message_direction}


def _known_draft_summary(dialog: _DialogSurface) -> dict[str, object]:
    result: dict[str, object] = {}
    if dialog.has_draft is not None:
        result["has_draft"] = dialog.has_draft
    if dialog.draft_count is not None:
        result["draft_count"] = dialog.draft_count
    if dialog.draft_updated_at is not None:
        result["draft_updated_at"] = dialog.draft_updated_at
    return result


def _known_dialog_dates(dialog: _DialogSurface) -> dict[str, int]:
    return {
        key: value
        for key, value in (("joined_at", dialog.joined_at), ("created_at", dialog.created_at))
        if value is not None
    }


@mcp_tool(
    name="list_dialogs",
    title="List Dialogs",
    posture="secondary/helper",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=LIST_DIALOGS_OUTPUT_SCHEMA,
)
async def list_dialogs(args: ListDialogs) -> ToolResult:
    try:
        async with daemon_connection() as conn:
            response = await _fetch_directory(conn, args)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if err := _check_daemon_response(response):
        return err
    if args.view == "folders":
        return _folder_view_result(args, response)

    try:
        surface = _directory_surface(response, args)
    except SyncReadModelContractError as exc:
        return _list_dialogs_contract_error(str(exc))
    warnings: list[StructuredWarning] = []
    if surface.snapshot_age_h is not None:
        warnings.append(
            structured_warning(
                "snapshot_stale",
                f"Dialog snapshot may be stale: snapshot_age_h={surface.snapshot_age_h}.",
                severity="warning",
                action=(
                    "list_dialogs shows retained local directory facts; consider their observation age separately "
                    "from coverage, and call get_sync_status for critical dialogs."
                ),
            )
        )
    structured_dialogs: list[dict[str, object]] = []
    for dialog in surface.dialogs:
        wire = dialog.model.to_wire()
        structured_dialogs.append(
            {
                "id": dialog.dialog_id,
                "name": dialog.name,
                "display_name_source": dialog.display_name_source,
                "type": dialog.dialog_type,
                "topic_capability": dialog.topic_capability,
                "last_message_at": dialog.last_message_at,
                "first_message_at": dialog.first_message_at,
                **_known_message_direction(dialog),
                **_known_draft_summary(dialog),
                "unread_count": dialog.unread_count,
                "sync_coverage_pct": wire["sync_coverage_pct"],
                "saved_message_count": wire["saved_message_count"],
                "history_scope": wire["history_scope"],
                "history_depth_state": wire["history_depth_state"],
                "history_sync_state": wire["history_sync_state"],
                "history_complete_at": wire["history_complete_at"],
                "last_delta_checked_at": wire["last_delta_checked_at"],
                "coverage_state": wire["coverage_state"],
                "local_knowledge_at": wire["local_knowledge_at"],
                "local_knowledge_age_seconds": wire["local_knowledge_age_seconds"],
                "access_lost_at": dialog.access_lost_at,
                "members": dialog.members,
                **_known_dialog_dates(dialog),
                "unread_in": dialog.unread_in,
                "unread_out": dialog.unread_out,
                "unread_mentions_count": dialog.unread_mentions_count,
                "unread_reactions_count": dialog.unread_reactions_count,
                "scheduled_count": dialog.scheduled_count,
                "next_scheduled_at": dialog.next_scheduled_at,
                "unresolved_scheduled_count": dialog.unresolved_scheduled_count,
                "scheduled_coverage": dialog.scheduled_coverage,
                "inclusion_basis": dialog.inclusion_basis,
                "availability": dialog.availability,
                "folder_ids": dialog.folder_ids,
                "folders": [
                    {"id": folder_id, "title": telegram_content(title, "message_text")}
                    for folder_id, title in dialog.folders
                ],
                "archived": dialog.archived,
                "is_self": dialog.is_self,
            }
        )
    structured_content = {
        "view": "dialogs",
        "dialogs": structured_dialogs,
        "count": len(structured_dialogs),
        "filters": _list_dialogs_filters(args),
        "snapshot_age_h": surface.snapshot_age_h,
        "bootstrap_pending": surface.bootstrap_pending,
        "scope": surface.scope,
        "folder_snapshot": surface.folder_snapshot.to_wire(),
        "directory_coverage": surface.directory_coverage,
        "scheduled_coverage": surface.scheduled_coverage,
        "draft_coverage": surface.draft_coverage,
        "folder_membership_unknown_count": surface.folder_membership_unknown_count,
        "warnings": warnings,
        **_directory_navigation_output(surface),
    }

    if not surface.dialogs:
        return structured_result(structured_content, result_count=0)

    return structured_result(structured_content, result_count=len(structured_dialogs))


class ListTopics(ToolArgs):
    """
    List topics/threads for one topic-capable dialog.

    Provide dialog= for a name, username, link, or numeric dialog id, or exact_dialog_id=
    when the dialog id is already known. Do not pass message sender_id values here:
    sender_id identifies a message author, while dialog_id identifies the chat/bot/channel
    whose topics should be listed.

    Use this before topic= when working with forum supergroups or bot DM topics so you
    can choose an exact topic name or numeric topic_id instead of guessing via fuzzy match.
    Reads only retained local topics; authorized background acquisition maintains the catalog.
    An empty response is conclusive only when empty_reason is no_active_topics. Catalog
    coverage reports incomplete or unavailable evidence separately from retained topic facts.
    """

    dialog: str | None = Field(default=None, max_length=500, description=NATURAL_DIALOG_SELECTOR_DESCRIPTION)
    exact_dialog_id: StrictInt | None = Field(
        default=None,
        description=EXACT_DIALOG_ID_DESCRIPTION,
    )

    @model_validator(mode="after")
    def validate_dialog_selector(self) -> ListTopics:
        try:
            required_dialog_selector(exact_id=self.exact_dialog_id, dialog=self.dialog)
        except DialogSelectorError as exc:
            raise ValueError(f"{exc.code}: {exc}") from exc
        return self


def _list_topics_input_label(args: ListTopics) -> str:
    if args.exact_dialog_id is not None:
        return str(args.exact_dialog_id)
    return args.dialog or ""


def _list_topics_target(args: ListTopics) -> tuple[int | None, str | None]:
    selector = required_dialog_selector(exact_id=args.exact_dialog_id, dialog=args.dialog)
    return selector.exact_id, selector.query


async def _fetch_topics_response(
    conn: DaemonConnection,
    dialog_id: int | None,
    dialog_name: str | None,
) -> dict[str, object]:
    if dialog_id is not None:
        return await conn.list_topics(dialog_id=dialog_id)
    return await conn.list_topics(dialog=dialog_name)


def _list_topics_error_result(args: ListTopics, response: dict[str, object]) -> ToolResult:
    error_code = response.get("error", "")
    error_msg = response.get("message", "Request failed.")
    if error_code == "saved_messages_not_supported":
        action = response.get("required_action")
        return error_result(
            f"Error: {error_code}: {error_msg}\nAction: {action}",
            has_filter=True,
        )
    projection = project_dialog_resolution_error(
        response,
        fallback_action="Retry ListTopics with an exact dialog id.",
    )
    if projection is not None:
        err = error_result(
            projection.text,
            has_filter=True,
        )
        return ToolResult(
            content=err.content,
            is_error=True,
            structured_content=projection.structured_content,
            has_filter=True,
        )
    if error_code == "dialog_not_found":
        from ..errors import dialog_not_found_text

        return error_result(
            dialog_not_found_text(_list_topics_input_label(args), retry_tool="ListTopics"), has_filter=True
        )
    error_prefix = f"{error_code}: " if error_code else ""
    return error_result(
        f"Error: {error_prefix}{error_msg}\n"
        "Action: Retry ListTopics with a corrected dialog id/name, or call ListDialogs first.",
        has_filter=True,
    )


def _structured_topic(topic: dict[str, object]) -> dict[str, object]:
    title = topic.get("title")
    structured_topic: dict[str, object] = {
        "topic_id": topic.get("topic_id", topic.get("id")),
        "title": title,
    }
    if isinstance(title, str):
        structured_topic["title_content"] = telegram_content(title, "message_text")
    if icon := _structured_topic_icon(topic):
        structured_topic["icon"] = icon
    for field in ("pinned", "hidden", "snapshot_at"):
        if field in topic:
            structured_topic[field] = topic.get(field)
    return structured_topic


def _structured_topic_icon(topic: dict[str, object]) -> dict[str, object] | None:
    emoji = topic.get("icon_emoji")
    color_value = topic.get("icon_color")
    color = f"#{color_value:06X}" if isinstance(color_value, int) else None
    if not isinstance(emoji, str) or not emoji:
        emoji = None
    if emoji is None and color is None:
        return None
    return {"emoji": emoji, "color": None if emoji is not None else color}


def _list_topics_payload(args: ListTopics, data: dict[str, object]) -> dict[str, object]:
    raw_topics = data.get("topics", [])
    topics = [_structured_topic(topic) for topic in cast(list[dict[str, object]], raw_topics)]
    return {
        "dialog": _list_topics_input_label(args),
        "dialog_id": data.get("dialog_id"),
        "topics": topics,
        "count": len(topics),
        "empty_reason": None if topics else data.get("empty_reason"),
        "catalog": data.get("catalog"),
    }


@mcp_tool(
    name="list_topics",
    title="List Topics",
    posture="secondary/helper",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=LIST_TOPICS_OUTPUT_SCHEMA,
)
async def list_topics(args: ListTopics) -> ToolResult:
    dialog_id, dialog_name = _list_topics_target(args)

    try:
        async with daemon_connection() as conn:
            response = await _fetch_topics_response(conn, dialog_id, dialog_name)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}", has_filter=True)

    if not response.get("ok"):
        return _list_topics_error_result(args, response)

    data = response.get("data", {})
    structured_content = _list_topics_payload(args, data if isinstance(data, dict) else {})
    structured_topics = cast(list[dict[str, object]], structured_content["topics"])

    if not structured_topics:
        return structured_result(structured_content, has_filter=True)

    return structured_result(
        structured_content,
        result_count=len(structured_topics),
        has_filter=True,
    )
