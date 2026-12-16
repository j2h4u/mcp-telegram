"""MCP tool: GetEntityInfo — universal entity inspector (Phase 47).

Universal replacement covering User / Bot / BroadcastChannel / Supergroup /
LegacyChat. Reads durable local observations without contacting Telegram; the
tool maps daemon data into the structured MCP response.
"""

import asyncio
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, TypedDict, cast

import phonenumbers
from pydantic import ConfigDict, Field, StrictInt, model_validator

from ..daemon_client import ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS
from ..entity_profile.read_schema import profile_read_schemas
from ..errors import (
    entity_not_found_text,
    fetch_entity_info_error_text,
)
from ..models import DialogType
from ._base import (
    DaemonConnection,
    DaemonNotRunningError,
    ToolAnnotations,
    ToolArgs,
    ToolResult,
    _daemon_not_running_text,
    daemon_connection,
    error_result,
    mcp_tool,
    safe_error_code,
    structured_result,
)
from .contacts import CONTACT_STATE_SCHEMA
from .dialog_resolution import dialog_candidate_payload
from .structured import (
    DIALOG_AVAILABILITY_OUTPUT_SCHEMA,
    TELEGRAM_CONTENT_OUTPUT_SCHEMA,
    StructuredWarning,
    TelegramContentKind,
    structured_warning,
    telegram_content,
)

GET_ENTITY_INFO_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "resolved_query": {
            "type": "object",
            "properties": {
                "input": {"type": "string"},
                "resolution": {"type": "string"},
                "entity_id": {"type": "integer"},
                "display_name": {"type": "string"},
            },
            "required": ["input", "resolution", "entity_id", "display_name"],
            "additionalProperties": True,
        },
        "entity_id": {"type": "integer"},
        "display_name": {"type": "string"},
        "type": {"type": "string", "enum": [item.value for item in DialogType]},
        "completeness": {"type": "string", "enum": ["complete", "partial"]},
        "sections": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["fresh", "stale", "pending", "unavailable", "not_applicable"],
                    },
                    "observed_at": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["status"],
                "additionalProperties": True,
            },
        },
        "common": {"type": "object", "additionalProperties": True},
        "avatar_history": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
        "type_specific": {"type": "object", "additionalProperties": True},
        "relationships": {"type": "object", "additionalProperties": True},
        "privacy_or_access": {"type": "object", "additionalProperties": True},
        "warnings": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
        "content_fields": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
        "dialog_placement": {
            "type": "object",
            "properties": {
                "archived": {"type": ["boolean", "null"]},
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
            },
            "required": ["archived", "folders"],
            "additionalProperties": False,
        },
    },
    "required": [
        "resolved_query",
        "entity_id",
        "display_name",
        "type",
        "completeness",
        "sections",
        "common",
        "avatar_history",
        "type_specific",
        "relationships",
        "privacy_or_access",
        "warnings",
        "content_fields",
        "dialog_placement",
    ],
    "additionalProperties": True,
}


_PROFILE_PROPERTIES, _PROFILE_DEFINITIONS = profile_read_schemas()
cast(dict[str, object], GET_ENTITY_INFO_OUTPUT_SCHEMA["properties"]).update(_PROFILE_PROPERTIES)
cast(dict[str, object], GET_ENTITY_INFO_OUTPUT_SCHEMA["properties"])["contact_note"] = {
    "type": "object",
    "properties": {
        "state": {"enum": ["unknown", "absent", "retained"]},
        "expected_version": {"type": ["string", "null"]},
    },
    "required": ["state", "expected_version"],
    "additionalProperties": False,
}
cast(dict[str, object], GET_ENTITY_INFO_OUTPUT_SCHEMA["properties"])["availability"] = DIALOG_AVAILABILITY_OUTPUT_SCHEMA
cast(dict[str, object], GET_ENTITY_INFO_OUTPUT_SCHEMA["properties"])["contact"] = CONTACT_STATE_SCHEMA
cast(dict[str, object], GET_ENTITY_INFO_OUTPUT_SCHEMA["properties"])["common_chats_page"] = _PROFILE_PROPERTIES["page"]
GET_ENTITY_INFO_OUTPUT_SCHEMA["$defs"] = _PROFILE_DEFINITIONS
GET_ENTITY_INFO_OUTPUT_SCHEMA["additionalProperties"] = False


# ---------------------------------------------------------------------------
# Helpers — preserved verbatim from the old tools/user_info.py
# (SPEC Req 4: User/Bot field-surface preservation extends to formatting).
# ---------------------------------------------------------------------------


def _format_relative_ymd(iso_date: str, now: datetime | None = None) -> str:
    """Render an ISO date as a coarse relative string (year/month/day granularity)."""
    then = _parse_iso_datetime(iso_date)
    if then is None:
        return iso_date
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    reference = now or datetime.now(tz=UTC)
    delta_days = (reference.date() - then.date()).days
    return _format_ymd_delta(delta_days)


def _parse_iso_datetime(iso_date: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_date)
    except ValueError:
        return None


def _format_ymd_delta(delta_days: int) -> str:
    if delta_days < 0:
        return "future date"
    if delta_days == 0:
        return "today"
    years, rem = divmod(delta_days, 365)
    months, days = divmod(rem, 30)
    parts: list[str] = []
    if years:
        parts.append(f"{years}y")
    if months:
        parts.append(f"{months}mo")
    if days and not years:
        parts.append(f"{days}d")
    return (" ".join(parts) + " ago") if parts else f"{delta_days}d ago"


def _phone_country(phone: str) -> str | None:
    try:
        parsed = phonenumbers.parse(phone)
        return phonenumbers.region_code_for_number(parsed)
    except phonenumbers.NumberParseException:
        return None


def _content_field(path: str, text: str | None, kind: TelegramContentKind) -> dict[str, object] | None:
    if not text:
        return None
    return {
        "field": path,
        "content": telegram_content(text, kind),
        "untrusted_content": True,
        "trust": {
            "source": "telegram",
            "is_untrusted": True,
        },
    }


def _restriction_payloads(restrictions: list[dict] | None, *, base_path: str) -> list[dict[str, object]]:
    payloads: list[dict[str, object]] = []
    for idx, restriction in enumerate(restrictions or []):
        text = restriction.get("text")
        payloads.append(
            {
                "platform": restriction.get("platform"),
                "reason": restriction.get("reason"),
                "text": text,
                "content": (_content_field(f"{base_path}.{idx}.text", text, "restriction_reason") if text else None),
            }
        )
    return payloads


@dataclass(frozen=True)
class _EntityIdentity:
    id: int
    name: str | None
    username: str | None


def _entity_identity(data: Mapping[str, object], entity_id: int) -> _EntityIdentity:
    raw_id = data.get("id", entity_id)
    name = data.get("name")
    username = data.get("username")
    return _EntityIdentity(
        id=raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else entity_id,
        name=name if isinstance(name, str) else None,
        username=username if isinstance(username, str) else None,
    )


def _common_structured(data: dict, *, identity: _EntityIdentity) -> dict[str, object]:
    about = data.get("about")
    return {
        "id": identity.id,
        "name": identity.name,
        "username": identity.username,
        "about": _content_field("common.about", about, "about") if about else None,
        "avatar_count": data.get("avatar_count"),
    }


def _authoritative_profile_field(item: object, path: str) -> bool:
    if not isinstance(item, dict) or item.get("path") != path:
        return False
    evidence = item.get("value")
    return isinstance(evidence, dict) and evidence.get("authoritative") is True


def _contact_relationship(data: dict) -> dict[str, object]:
    semantic = data.get("semantic")
    semantic = semantic if isinstance(semantic, dict) else {}
    fields = semantic.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    evidence = semantic.get("field_evidence")
    evidence = evidence if isinstance(evidence, list) else []
    result: dict[str, object] = {"close_friend": data.get("close_friend"), "blocked": data.get("blocked")}
    for name in ("contact", "mutual_contact"):
        path = f"user.{name}"
        value = fields.get(path)
        authoritative = any(_authoritative_profile_field(item, path) for item in evidence)
        result[name] = value if authoritative and isinstance(value, bool) else None
    return result


def _relationships_structured(data: dict) -> dict[str, object]:
    contacts = data.get("contacts_subscribed")
    return {
        **({"membership": data["my_membership"]} if data.get("my_membership") else {}),
        "contact": _contact_relationship(data),
        **({"common_chats": data["common_chats"]} if isinstance(data.get("common_chats"), list) else {}),
        "contacts_subscribed": {
            "items": contacts,
            "available": contacts is not None,
            "partial": data.get("contacts_subscribed_partial"),
            "reason": data.get("contacts_reason"),
        },
    }


def _privacy_or_access_structured(data: dict) -> dict[str, object]:
    contacts = data.get("contacts_subscribed")
    phone = data.get("phone")
    return {
        "phone": {
            "value": phone,
            "country": _phone_country(phone) if phone else None,
            "visibility": "visible_to_operator" if phone else "absent_or_hidden",
        },
        "contacts_subscribed": {
            "items": contacts,
            "is_gated": contacts is None and data.get("contacts_reason") is not None,
            "reason": data.get("contacts_reason"),
            "partial": data.get("contacts_subscribed_partial"),
        },
        "restrictions": _restriction_payloads(
            data.get("restriction_reason") or data.get("restrictions"),
            base_path="privacy_or_access.restrictions",
        ),
        "access": {
            "left": data.get("left"),
        },
    }


def _entity_warnings(data: dict) -> list[StructuredWarning]:
    warnings: list[StructuredWarning] = []
    contacts_reason = data.get("contacts_reason")
    if contacts_reason:
        warnings.append(
            structured_warning(
                "contacts_subscribed_gated",
                f"contacts_subscribed unavailable: {contacts_reason}",
                severity="info",
            )
        )
    restrictions = data.get("restriction_reason") or data.get("restrictions") or []
    if restrictions:
        warnings.append(
            structured_warning(
                "entity_restricted",
                "Telegram reports restriction metadata for this entity.",
                severity="warning",
            )
        )
    warnings.extend(_personal_channel_warnings(data))
    return warnings


def _personal_channel_warnings(data: dict) -> list[StructuredWarning]:
    personal_channel_reason = data.get("personal_channel_unavailable_reason")
    if not personal_channel_reason:
        return []
    return [
        structured_warning(
            "personal_channel_enrichment_unavailable",
            f"Personal channel metadata unavailable: {personal_channel_reason}",
            severity="info",
        )
    ]


def _content_fields(data: dict) -> list[dict[str, object]]:
    maybe_fields = _base_content_fields(data)
    maybe_fields.extend(_bot_content_fields(data))
    maybe_fields.extend(_business_content_fields(data))
    maybe_fields.extend(_personal_channel_content_fields(data))
    maybe_fields.extend(_restriction_content_fields(data))
    return [field for field in maybe_fields if field is not None]


def _base_content_fields(data: dict) -> list[dict[str, object] | None]:
    return [
        _content_field("common.about", data.get("about"), "about"),
        _content_field("type_specific.note", data.get("note"), "note"),
        _content_field("type_specific.private_forward_name", data.get("private_forward_name"), "private_forward_name"),
    ]


def _bot_content_fields(data: dict) -> list[dict[str, object] | None]:
    bot_info = data.get("bot_info") or {}
    fields = [_content_field("type_specific.bot_info.description", bot_info.get("description"), "bot_description")]
    fields.extend(
        _content_field(
            f"type_specific.bot_info.commands.{idx}.description",
            command.get("description"),
            "bot_command_description",
        )
        for idx, command in enumerate(bot_info.get("commands") or [])
    )
    return fields


def _business_content_fields(data: dict) -> list[dict[str, object] | None]:
    business_intro = data.get("business_intro") or {}
    business_location = data.get("business_location") or {}
    return [
        _content_field("type_specific.business.intro.title", business_intro.get("title"), "business_intro"),
        _content_field("type_specific.business.intro.description", business_intro.get("description"), "business_intro"),
        _content_field(
            "type_specific.business.location.address",
            business_location.get("address"),
            "business_location",
        ),
    ]


def _restriction_content_fields(data: dict) -> list[dict[str, object] | None]:
    restrictions = data.get("restriction_reason") or data.get("restrictions") or []
    return [
        _content_field(
            f"type_specific.restrictions.{idx}.text",
            restriction.get("text"),
            "restriction_reason",
        )
        for idx, restriction in enumerate(restrictions)
    ]


def _personal_channel_content_fields(data: dict) -> list[dict[str, object]]:
    personal_channel = data.get("personal_channel")
    if not isinstance(personal_channel, dict):
        return []
    personal_channel_post = personal_channel.get("latest_or_attached_post")
    if not isinstance(personal_channel_post, dict):
        return []
    text_preview = personal_channel_post.get("text_preview")
    if not isinstance(text_preview, str):
        return []
    field = _content_field(
        "type_specific.personal_channel.latest_or_attached_post.text_preview",
        text_preview,
        "message_text",
    )
    return [] if field is None else [field]


def _personal_channel_structured(data: object) -> dict[str, object] | None:
    if not isinstance(data, dict):
        return None
    return {key: value for key, value in data.items() if value is not None}


def _personal_channel_type_specific(data: dict) -> dict[str, object]:
    personal_channel = _personal_channel_structured(data.get("personal_channel"))
    if personal_channel is None:
        return {}
    return {"personal_channel": personal_channel}


def _bot_info_structured(bot_info: dict | None) -> dict[str, object] | None:
    if bot_info is None:
        return None
    commands = []
    for idx, command in enumerate(bot_info.get("commands") or []):
        commands.append(
            {
                "command": command.get("command"),
                "description": command.get("description"),
                "description_content": _content_field(
                    f"type_specific.bot_info.commands.{idx}.description",
                    command.get("description"),
                    "bot_command_description",
                ),
            }
        )
    return {
        "description": bot_info.get("description"),
        "description_content": _content_field(
            "type_specific.bot_info.description",
            bot_info.get("description"),
            "bot_description",
        ),
        "commands": commands,
    }


def _business_structured(data: dict) -> dict[str, object]:
    intro = data.get("business_intro") or {}
    location = data.get("business_location") or {}
    return {
        "intro": (
            {
                "title": intro.get("title"),
                "title_content": _content_field(
                    "type_specific.business.intro.title",
                    intro.get("title"),
                    "business_intro",
                ),
                "description": intro.get("description"),
                "description_content": _content_field(
                    "type_specific.business.intro.description",
                    intro.get("description"),
                    "business_intro",
                ),
            }
            if data.get("business_intro") is not None
            else None
        ),
        "location": (
            {
                "address": location.get("address"),
                "address_content": _content_field(
                    "type_specific.business.location.address",
                    location.get("address"),
                    "business_location",
                ),
                "lat": location.get("lat"),
                "long": location.get("long"),
            }
            if data.get("business_location") is not None
            else None
        ),
        "work_hours": data.get("business_work_hours"),
    }


def _wire_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _wire_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _wire_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class _UserProfileScalars:
    first_name: str | None
    last_name: str | None
    lang_code: str | None
    verified: bool | None
    premium: bool | None
    bot: bool | None
    scam: bool | None
    fake: bool | None
    restricted: bool | None


def _user_profile_scalars(data: Mapping[str, object]) -> _UserProfileScalars:
    return _UserProfileScalars(
        first_name=_wire_str(data.get("first_name")),
        last_name=_wire_str(data.get("last_name")),
        lang_code=_wire_str(data.get("lang_code")),
        verified=_wire_bool(data.get("verified")),
        premium=_wire_bool(data.get("premium")),
        bot=_wire_bool(data.get("bot")),
        scam=_wire_bool(data.get("scam")),
        fake=_wire_bool(data.get("fake")),
        restricted=_wire_bool(data.get("restricted")),
    )


def _user_or_bot_structured(
    data: dict, identity: _EntityIdentity, scalars: _UserProfileScalars, kind: str
) -> dict[str, object]:
    phone = data.get("phone")
    payload: dict[str, object] = {
        "kind": kind,
        "identity": {
            "first_name": scalars.first_name,
            "last_name": scalars.last_name,
            "username": identity.username,
            "extra_usernames": data.get("extra_usernames") or [],
            "display_name": identity.name,
            "lang_code": scalars.lang_code,
            "status": data.get("status"),
            "emoji_status_id": data.get("emoji_status_id"),
            "birthday": data.get("birthday"),
            "personal_channel_id": data.get("personal_channel_id"),
        },
        "flags": {
            "verified": scalars.verified,
            "premium": scalars.premium,
            "bot": scalars.bot,
            "scam": scalars.scam,
            "fake": scalars.fake,
            "restricted": scalars.restricted,
        },
        "phone": {
            "value": phone,
            "country": _phone_country(phone) if phone else None,
            "visibility": "visible_to_operator" if phone else "absent_or_hidden",
        },
        "relationship": _contact_relationship(data),
        "bot_info": _bot_info_structured(data.get("bot_info")),
        "business": _business_structured(data),
        **({"common_chats": data["common_chats"]} if isinstance(data.get("common_chats"), list) else {}),
        "restrictions": _restriction_payloads(data.get("restriction_reason"), base_path="type_specific.restrictions"),
        "folder": {
            "folder_id": data.get("folder_id"),
            "folder_name": data.get("folder_name"),
        },
        "message_options": {
            "send_paid_messages_stars": data.get("send_paid_messages_stars"),
            "ttl_period": data.get("ttl_period"),
            "private_forward_name": data.get("private_forward_name"),
            "private_forward_name_content": _content_field(
                "type_specific.message_options.private_forward_name",
                data.get("private_forward_name"),
                "private_forward_name",
            ),
        },
        "note": data.get("note"),
        "note_content": _content_field("type_specific.note", data.get("note"), "note"),
    }
    payload.update(_personal_channel_type_specific(data))
    return payload


def _contacts_subscribed_structured(data: dict) -> dict[str, object]:
    contacts = data.get("contacts_subscribed")
    return {
        "items": contacts,
        "available": contacts is not None,
        "partial": data.get("contacts_subscribed_partial"),
        "reason": data.get("contacts_reason"),
    }


@dataclass(frozen=True)
class _CommunityScalars:
    subscribers_count: int | None
    linked_chat_id: int | None
    pinned_msg_id: int | None
    slow_mode_seconds: int | None
    members_count: int | None
    linked_broadcast_id: int | None
    has_topics: bool | None
    migrated_to: int | None
    invite_link: str | None


def _community_scalars(data: Mapping[str, object]) -> _CommunityScalars:
    return _CommunityScalars(
        subscribers_count=_wire_int(data.get("subscribers_count")),
        linked_chat_id=_wire_int(data.get("linked_chat_id")),
        pinned_msg_id=_wire_int(data.get("pinned_msg_id")),
        slow_mode_seconds=_wire_int(data.get("slow_mode_seconds")),
        members_count=_wire_int(data.get("members_count")),
        linked_broadcast_id=_wire_int(data.get("linked_broadcast_id")),
        has_topics=_wire_bool(data.get("has_topics")),
        migrated_to=_wire_int(data.get("migrated_to")),
        invite_link=_wire_str(data.get("invite_link")),
    )


def _community_common_structured(data: dict, identity: _EntityIdentity) -> dict[str, object]:
    return {
        "title": identity.name,
        "restrictions": _restriction_payloads(data.get("restrictions"), base_path="type_specific.restrictions"),
        "contacts_subscribed": _contacts_subscribed_structured(data),
    }


def _channel_structured(data: dict, identity: _EntityIdentity, scalars: _CommunityScalars) -> dict[str, object]:
    return {
        "kind": "channel",
        "classification": {
            "broadcast": True,
            "megagroup": False,
        },
        **_community_common_structured(data, identity),
        "username": identity.username,
        "subscribers_count": scalars.subscribers_count,
        "linked_chat_id": scalars.linked_chat_id,
        "pinned_msg_id": scalars.pinned_msg_id,
        "slow_mode_seconds": scalars.slow_mode_seconds,
        "available_reactions": data.get("available_reactions"),
    }


def _supergroup_structured(data: dict, identity: _EntityIdentity, scalars: _CommunityScalars) -> dict[str, object]:
    return {
        "kind": "supergroup",
        "classification": {
            "broadcast": False,
            "megagroup": True,
            "forum": scalars.has_topics,
        },
        **_community_common_structured(data, identity),
        "username": identity.username,
        "members_count": scalars.members_count,
        "linked_broadcast_id": scalars.linked_broadcast_id,
        "slow_mode_seconds": scalars.slow_mode_seconds,
        "has_topics": scalars.has_topics,
    }


def _group_structured(data: dict, identity: _EntityIdentity, scalars: _CommunityScalars) -> dict[str, object]:
    return {
        "kind": "group",
        "classification": {
            "broadcast": False,
            "megagroup": False,
        },
        **_community_common_structured(data, identity),
        "members_count": scalars.members_count,
        "migrated_to": scalars.migrated_to,
        "invite_link": scalars.invite_link,
        "omitted_type_specific_fields": [
            "available_reactions",
            "has_topics",
            "linked_broadcast_id",
            "linked_chat_id",
            "pinned_msg_id",
            "slow_mode_seconds",
        ],
    }


@dataclass(frozen=True)
class _DecodedEntity:
    identity: _EntityIdentity
    kind: str
    dialog_type: DialogType
    details: _UserProfileScalars | _CommunityScalars | None


def _decode_entity(data: Mapping[str, object], entity_id: int) -> _DecodedEntity:
    raw_kind = _wire_str(data.get("type"))
    kind = "unknown" if raw_kind is None else raw_kind
    dialog_type = DialogType.parse(kind)
    details: _UserProfileScalars | _CommunityScalars | None = None
    if dialog_type in (DialogType.USER, DialogType.BOT, DialogType.SERVICE):
        details = _user_profile_scalars(data)
    elif dialog_type in (DialogType.CHANNEL, DialogType.SUPERGROUP, DialogType.FORUM, DialogType.GROUP):
        details = _community_scalars(data)
    return _DecodedEntity(_entity_identity(data, entity_id), kind, dialog_type, details)


def _type_specific_structured(data: dict, entity: _DecodedEntity) -> dict[str, object]:
    dt = entity.dialog_type
    if isinstance(entity.details, _UserProfileScalars):
        return _user_or_bot_structured(data, entity.identity, entity.details, entity.kind)
    if isinstance(entity.details, _CommunityScalars):
        if dt == DialogType.CHANNEL:
            return _channel_structured(data, entity.identity, entity.details)
        if dt in (DialogType.SUPERGROUP, DialogType.FORUM):
            return _supergroup_structured(data, entity.identity, entity.details)
        return _group_structured(data, entity.identity, entity.details)
    return {"kind": entity.kind}


def _entity_structured_content(
    *,
    args: GetEntityInfo,
    data: dict,
    entity_id: int,
    display_name: str,
    resolution: str,
) -> dict[str, object]:
    entity = _decode_entity(data, entity_id)
    identity = entity.identity
    if resolution in ("numeric_id", "exact_entity_id") and identity.name:
        display_name = identity.name
    input_value = _entity_input_label(args)
    return {
        "resolved_query": {
            "input": input_value,
            "resolution": resolution,
            "entity_id": entity_id,
            "display_name": display_name,
        },
        "entity_id": entity_id,
        "display_name": display_name,
        "type": entity.kind,
        "completeness": data.get("completeness", "partial"),
        "sections": data.get("sections", {}),
        "common": _common_structured(data, identity=identity),
        "avatar_history": data.get("avatar_history") or [],
        "type_specific": _type_specific_structured(data, entity),
        "relationships": _relationships_structured(data),
        "privacy_or_access": _privacy_or_access_structured(data),
        "warnings": _entity_warnings(data),
        "content_fields": _content_fields(data),
        "dialog_placement": _dialog_placement_structured(data.get("dialog_placement")),
        **({"availability": data["availability"]} if "availability" in data else {}),
        **{
            key: data[key]
            for key in (
                "semantic",
                "collections",
                "history_coverage",
                "page",
                "common_chats_page",
                "contact_note",
            )
            if key in data
        },
        **({"contact": data["contact_state"]} if "contact_state" in data else {}),
    }


def _dialog_placement_structured(value: object) -> dict[str, object]:
    placement = value if isinstance(value, dict) else {}
    raw_folders = placement.get("folders")
    folders = raw_folders if isinstance(raw_folders, list) else []
    return {
        "archived": placement.get("archived"),
        "folders": [
            {
                "id": int(folder["id"]),
                "title": telegram_content(str(folder.get("title", "")), "message_text"),
            }
            for folder in folders
            if isinstance(folder, dict) and "id" in folder
        ],
    }


def _entity_input_label(args: GetEntityInfo) -> str:
    return args.entity if args.entity is not None else str(args.exact_entity_id)


def _bounded_daemon_connection() -> AbstractAsyncContextManager[DaemonConnection]:
    """Open entity-info IPC with the endpoint budget.

    The fallback keeps narrow test doubles written for the original zero-argument
    context manager compatible while production uses ``daemon_connection``'s
    timeout-aware path.
    """
    try:
        return daemon_connection(timeout_seconds=ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS)
    except TypeError:
        return daemon_connection()


@dataclass(frozen=True, slots=True)
class _EntityLookup:
    entity_id: int
    display_name: str
    resolution: str


def _numeric_entity_lookup(entity: str) -> _EntityLookup | None:
    try:
        entity_id = int(entity)
    except ValueError:
        return None
    return _EntityLookup(entity_id=entity_id, display_name=entity, resolution="numeric_id")


def _local_entity_miss(evidence: dict[str, object], *, exact: bool) -> ToolResult:
    raw = evidence.get("directory_coverage")
    diagnosis = evidence.get("directory_diagnostic")
    details: dict[str, object] = {"lookup_scope": "local_entity_observations", "directory_diagnostic": "unknown"}
    if (
        isinstance(raw, dict)
        and isinstance(diagnosis, str)
        and diagnosis in {"incomplete", "stale", "complete"}
        and _valid_directory_receipt(raw)
    ):
        details["directory_coverage"] = dict(raw)
        details["directory_diagnostic"] = diagnosis
    else:
        diagnosis = "unknown"
    opening = "No local observations exist for this entity." if exact else "No local observations match this query."
    if diagnosis == "complete":
        context = (
            "The retained dialog directory is complete for its observation, not for every Telegram entity; "
            "it cannot confirm absence from Telegram."
        )
    elif diagnosis == "stale":
        context = (
            "The retained dialog directory or its identity lookup is stale; it cannot confirm absence from Telegram."
        )
    else:
        context = (
            "The local dialog directory is incomplete or has unknown coverage; it cannot confirm absence from Telegram."
        )
    return error_result(
        f"{opening} {context}\n"
        "Action: Use list_dialogs for retained local dialogs, or retry get_entity_info after directory acquisition progresses. "
        "Inspect account_protection for an acquisition block. No explicit entity-refresh MCP tool is available.",
        error_code="entity_not_observed",
        details=details,
    )


def _valid_directory_receipt(value: dict[str, object]) -> bool:
    if set(value) != {
        "status",
        "publication_generation",
        "observation_started_at",
        "age_seconds",
        "refresh_status",
        "reason",
        "lookup_complete",
        "lookup_fresh",
    }:
        return False
    if not isinstance(value["status"], str) or value["status"] not in {"never", "in_progress", "stale", "complete"}:
        return False
    if type(value["lookup_complete"]) is not bool or type(value["lookup_fresh"]) is not bool:
        return False
    return _valid_directory_receipt_fields(value)


def _valid_directory_receipt_fields(value: dict[str, object]) -> bool:
    numbers = (value[key] for key in ("publication_generation", "observation_started_at", "age_seconds"))
    return all(item is None or (type(item) is int and cast(int, item) >= 0) for item in numbers) and all(
        value[key] is None or isinstance(value[key], str) for key in ("refresh_status", "reason")
    )


async def _resolve_entity_lookup(entity: str) -> ToolResult | _EntityLookup:
    # Two daemon connections: daemon handles one request per connection.
    # Accepted race: entity_id obtained from resolve_entity could theoretically
    # become stale if the entities table is modified between the two calls, but
    # this window is negligible in practice (entities are stable once synced).
    try:
        async with daemon_connection() as conn:
            resolve_response = await conn.resolve_entity(query=entity)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if not resolve_response.get("ok"):
        if resolve_response.get("error") == "account_unverified":
            return error_result(
                "The Telegram account could not be verified for this lookup.\n"
                "Action: Retry after the account identity is verified.",
                error_code="account_unverified",
            )
        return error_result(
            entity_not_found_text(entity, retry_tool="GetEntityInfo"),
            error_code=safe_error_code(resolve_response.get("error"), fallback="entity_resolution_failed"),
        )

    resolve_data = resolve_response.get("data", {})
    resolve_status = resolve_data.get("result", "not_found")

    if resolve_status == "not_found":
        return _local_entity_miss(resolve_data, exact=False)

    if resolve_status == "candidates":
        matches = resolve_data.get("matches", [])
        err = error_result(
            "Multiple entities matched.\n"
            "Action: Retry get_entity_info with one numeric entity_id from "
            "structuredContent.error.details.candidates.",
            error_code="ambiguous_entity",
        )
        return ToolResult(
            content=err.content,
            is_error=True,
            structured_content={
                "error": "ambiguous_entity",
                "candidates": [dialog_candidate_payload(match) for match in matches if isinstance(match, dict)],
            },
            error_code=err.error_code,
        )

    return _EntityLookup(
        entity_id=resolve_data["entity_id"],
        display_name=resolve_data["display_name"],
        resolution="resolver_match",
    )


def _entity_info_fetch_error(args: GetEntityInfo, response: dict) -> ToolResult | None:
    if response.get("ok"):
        return None

    entity = args.entity if args.entity is not None else str(args.exact_entity_id)
    error_code = response.get("error", "")
    if error_code == "entity_not_observed":
        return _local_entity_miss(response, exact=True)
    if error_code == "entity_not_found":
        return error_result(entity_not_found_text(entity, retry_tool="GetEntityInfo"), error_code="entity_not_found")

    error_msg = response.get("message", "Request failed.")
    return error_result(
        fetch_entity_info_error_text(entity, error_msg),
        error_code=safe_error_code(error_code, fallback="entity_info_failed"),
    )


# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------


class GetEntityInfo(ToolArgs):
    """Read locally observed facts by name or exact numeric id (user, bot, service,
    channel, supergroup, or legacy basic group), without contacting Telegram or
    requesting acquisition. Missing sections are reported explicitly; observation
    age does not erase stored facts. Returns a type-tagged profile:

      - user / bot:    id, name, usernames, bio, phone (with country),
                       language, online status, relationship
                       (contact/blocked), status flags (verified, premium,
                       bot, scam, fake), emoji status, personal channel
                       card (title/username/url/preview when available),
                       birthday, folder, business info, common chats,
                       profile-photo history.
      - channel:       subscribers_count, linked_chat_id, pinned_msg_id,
                       slow_mode_seconds, available_reactions, restrictions,
                       contacts_subscribed (when admin).
      - supergroup:    members_count, linked_broadcast_id, slow_mode_seconds,
                       has_topics, restrictions, contacts_subscribed.
      - group (legacy): members_count, migrated_to (id of the supergroup
                        it migrated to, if any), invite_link,
                        contacts_subscribed.

    Select section to read one bounded retained collection or observed history page;
    limit controls its page size. Without section, the card returns scalar facts and
    collection progress. To continue, pass that section and its next_cursor as cursor.
    For deleted accounts, semantic.last_known shows previously observed identity; its username is historical and cannot resolve current requests.
    Field observation age is separate from acquisition age and coverage.
    Photo dates describe uploads; change bounds describe local observations,
    not action dates or actors. Avatar history contains metadata only; no download capability. The `type` field tells you which kind was
    resolved; non-applicable per-type fields are simply absent.
    Resolves the name via fuzzy match — returns candidates if ambiguous.
    Provide either `entity` for fuzzy/name lookup or `exact_entity_id` for a
    direct numeric lookup; the two inputs are mutually exclusive."""

    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {"required": ["entity"], "not": {"required": ["exact_entity_id"]}},
                {"required": ["exact_entity_id"], "not": {"required": ["entity"]}},
            ]
        }
    )

    entity: str | None = Field(
        default=None,
        max_length=500,
        description="Natural name or handle for fuzzy resolution. Mutually exclusive with exact_entity_id.",
    )
    section: (
        Literal[
            "common_chats",
            "avatar_history",
            "saved_music",
            "saved_gifts",
            "history",
        ]
        | None
    ) = None
    cursor: str | None = Field(default=None, max_length=4000)
    limit: int = Field(default=50, ge=1, le=100)

    exact_entity_id: StrictInt | None = Field(
        default=None,
        description="Exact numeric Telegram entity id for direct lookup. Mutually exclusive with entity.",
    )

    @model_validator(mode="after")
    def _validate_entity_selector(self) -> GetEntityInfo:
        if self.cursor is not None and self.section is None:
            raise ValueError("A cursor requires a selected section.")
        if self.entity is None and self.exact_entity_id is None:
            raise ValueError("Provide either entity or exact_entity_id.")
        if self.entity is not None and self.exact_entity_id is not None:
            raise ValueError("entity and exact_entity_id are mutually exclusive.")
        return self


def _resolve_entity_lookup_sync(args: GetEntityInfo) -> _EntityLookup | None:
    if args.exact_entity_id is not None:
        return _EntityLookup(
            entity_id=args.exact_entity_id, display_name=str(args.exact_entity_id), resolution="exact_entity_id"
        )
    assert args.entity is not None
    lookup = _numeric_entity_lookup(args.entity)
    if lookup is not None:
        return lookup
    return None


async def _get_entity_lookup(args: GetEntityInfo) -> ToolResult | _EntityLookup:
    lookup = _resolve_entity_lookup_sync(args)
    if lookup is not None:
        return lookup
    assert args.entity is not None
    return await _resolve_entity_lookup(args.entity)


@mcp_tool(
    name="get_entity_info",
    title="Entity Info",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    output_schema=GET_ENTITY_INFO_OUTPUT_SCHEMA,
)
async def get_entity_info(args: GetEntityInfo) -> ToolResult:
    try:
        async with asyncio.timeout(ENTITY_PROFILE_ENDPOINT_TIMEOUT_CAP_SECONDS):
            return await _get_entity_info_within_budget(args)
    except TimeoutError:
        entity = args.entity if args.entity is not None else str(args.exact_entity_id)
        return error_result(
            fetch_entity_info_error_text(entity, "entity info exceeded the endpoint time budget"),
            error_code="entity_info_timeout",
        )


_DEFAULT_PROFILE_LIMIT = 50


class _ProfileRequest(TypedDict, total=False):
    section: str
    cursor: str
    limit: int


async def _get_entity_info_within_budget(args: GetEntityInfo) -> ToolResult:
    resolved = await _get_entity_lookup(args)
    if isinstance(resolved, ToolResult):
        return resolved
    lookup = resolved

    try:
        async with _bounded_daemon_connection() as conn:
            request: _ProfileRequest = {}
            if args.section is not None:
                request["section"] = args.section
            if args.cursor is not None:
                request["cursor"] = args.cursor
            if args.limit != _DEFAULT_PROFILE_LIMIT:
                request["limit"] = args.limit
            response = await conn.get_entity_info(entity_id=lookup.entity_id, **request)
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")

    if err := _entity_info_fetch_error(args, response):
        return err

    data = response.get("data", {})
    structured_content = _entity_structured_content(
        args=args,
        data=data,
        entity_id=lookup.entity_id,
        display_name=lookup.display_name,
        resolution=lookup.resolution,
    )
    return structured_result(structured_content, result_count=1)
