"""Normalize one ``users.GetFullUser`` response for Entity Profile.

The normalizer is deliberately transport and persistence agnostic.  It accepts
the response-shaped object returned by Telethon, validates the returned user
against the requested target, and emits bounded Python values for the two
projections that share this observation.  In particular, it never carries a
Telethon object, local entity metadata, or a message preview across the domain
boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime
from typing import TypedDict, cast

from ..contacts.profile import project_contact_profile
from ..dialog_identity_contracts import IDENTITY_OMITTED, DialogIdentityObservation
from ..identity_observation import USERNAME_UNOBSERVED, observe_username
from ..telethon_dialog import observe_dialog_identity
from .contracts import (
    FULL_PROFILE_OWNED_FIELDS,
    FULL_USER_ENDPOINT,
    NORMALIZATION_VERSION,
    PERSONAL_CHANNEL_OWNED_FIELDS,
    ObservationBoundary,
    ProfileSemanticSnapshot,
    ProjectionOutcome,
    ProjectionProvenance,
    ProjectionStatus,
    TargetKind,
    UserProfileObservation,
)
from .semantic_normalization import normalize_semantic_profile


class FullProfileFacts(TypedDict, total=False):
    about: str | None
    blocked: bool
    ttl_period: int
    private_forward_name: str
    folder_id: int
    birthday: dict[str, int | None]
    bot_info: dict[str, object]
    business_location: dict[str, object]
    business_intro: dict[str, str | None]
    business_work_hours: dict[str, str | None]
    note: str
    name: str
    username: str
    first_name: str
    last_name: str
    extra_usernames: list[str]
    emoji_status_id: int
    status: dict[str, str]
    phone: str
    lang_code: str
    contact: bool
    mutual_contact: bool
    close_friend: bool
    send_paid_messages_stars: int
    verified: bool
    premium: bool
    bot: bool
    scam: bool
    fake: bool
    restricted: bool
    restriction_reason: list[dict[str, str | None]]
    my_membership: dict[str, object]


class PersonalChannelFacts(TypedDict, total=False):
    personal_channel_id: int | None
    personal_channel_message: int
    title: str
    username: str


_MISSING = object()


def _attr(value: object, name: str, default: object = _MISSING) -> object:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value).get(name, default)
    try:
        return cast(object, object.__getattribute__(value, name))
    except AttributeError:
        return default


def _sequence(value: object) -> tuple[object, ...] | None:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        return None
    return tuple(cast(Sequence[object], value))


def _string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip()


def _integer(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _positive_integer(value: object) -> int | None:
    normalized = _integer(value)
    return normalized if normalized is not None and normalized > 0 else None


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _isoformat(value: object) -> str | None:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return None


ScalarField = tuple[str, str]

_FULL_USER_SCALAR_FIELDS: tuple[ScalarField, ...] = (
    ("about", "string"),
    ("blocked", "bool"),
    ("ttl_period", "int"),
    ("private_forward_name", "string"),
    ("folder_id", "int"),
)

_USER_SCALAR_FIELDS: tuple[ScalarField, ...] = (
    ("username", "string"),
    ("phone", "string"),
    ("lang_code", "string"),
    ("contact", "bool"),
    ("mutual_contact", "bool"),
    ("close_friend", "bool"),
    ("send_paid_messages_stars", "int"),
    ("verified", "bool"),
    ("premium", "bool"),
    ("bot", "bool"),
    ("scam", "bool"),
    ("fake", "bool"),
    ("restricted", "bool"),
)


def _normalize_scalar(value: object, kind: str) -> object | None:
    if kind == "string":
        return _string(value)
    if kind == "int":
        return _integer(value)
    if kind == "bool":
        return _boolean(value)
    raise ValueError(f"unsupported FullUser field kind: {kind}")


def _normalize_scalar_fields(source: object, fields: tuple[ScalarField, ...]) -> tuple[dict[str, object], bool]:
    facts: dict[str, object] = {}
    complete = True
    for name, kind in fields:
        raw = _attr(source, name)
        if raw is _MISSING:
            complete = False
            continue
        if raw is None:
            facts[name] = None
            continue
        normalized = _normalize_scalar(raw, kind)
        if normalized is None:
            complete = False
            continue
        facts[name] = normalized
    return facts, complete


def _normalize_birthday(value: object) -> dict[str, int | None] | None:
    if value is None or value is _MISSING:
        return None
    return {
        "day": _positive_integer(_attr(value, "day")),
        "month": _positive_integer(_attr(value, "month")),
        "year": _positive_integer(_attr(value, "year")),
    }


def _normalize_bot_info(value: object) -> dict[str, object] | None:
    if value is None or value is _MISSING:
        return None
    commands: list[dict[str, str]] = []
    raw_commands = _sequence(_attr(value, "commands"))
    if raw_commands is not None:
        for command in raw_commands:
            normalized_command = {
                "command": _string(_attr(command, "command")) or "",
                "description": _string(_attr(command, "description")) or "",
            }
            commands.append(normalized_command)
    return {"description": _string(_attr(value, "description")), "commands": commands}


def _normalize_business_location(value: object) -> dict[str, object] | None:
    if value is None or value is _MISSING:
        return None
    geo = _attr(value, "geo_point")
    latitude = _attr(geo, "lat") if geo is not _MISSING else _MISSING
    longitude = _attr(geo, "long") if geo is not _MISSING else _MISSING
    return {
        "address": _string(_attr(value, "address")),
        "lat": latitude if isinstance(latitude, (int, float)) and not isinstance(latitude, bool) else None,
        "long": longitude if isinstance(longitude, (int, float)) and not isinstance(longitude, bool) else None,
    }


def _normalize_business_intro(value: object) -> dict[str, str | None] | None:
    if value is None or value is _MISSING:
        return None
    return {"title": _string(_attr(value, "title")), "description": _string(_attr(value, "description"))}


def _normalize_business_hours(value: object) -> dict[str, str | None] | None:
    if value is None or value is _MISSING:
        return None
    return {"timezone": _string(_attr(value, "timezone_id"))}


def _normalize_note(value: object) -> str | None:
    if isinstance(value, str):
        return value
    text = _attr(value, "text")
    return text if isinstance(text, str) else None


def normalize_user_status(value: object) -> dict[str, str] | None:  # noqa: PLR0911
    if value is None or value is _MISSING:
        return None
    status_type = type(value).__name__
    if status_type == "UserStatusRecently":
        return {"type": "recently"}
    if status_type == "UserStatusLastWeek":
        return {"type": "last_week"}
    if status_type == "UserStatusLastMonth":
        return {"type": "last_month"}
    if status_type == "UserStatusOnline":
        timestamp = _isoformat(_attr(value, "expires"))
        return {"type": "online", "expires": timestamp} if timestamp is not None else {"type": "online"}
    if status_type == "UserStatusOffline":
        timestamp = _isoformat(_attr(value, "was_online"))
        return {"type": "offline", "was_online": timestamp} if timestamp is not None else {"type": "offline"}
    return None


def _normalize_restrictions(value: object) -> list[dict[str, str | None]] | None:
    restrictions = _sequence(value)
    if restrictions is None:
        return None
    return [
        {
            "platform": _string(_attr(restriction, "platform")),
            "reason": _string(_attr(restriction, "reason")),
            "text": _string(_attr(restriction, "text")),
        }
        for restriction in restrictions
    ]


def _normalize_nested_fields(full_user: object) -> tuple[dict[str, object], bool]:
    normalizers = (
        ("birthday", _normalize_birthday),
        ("bot_info", _normalize_bot_info),
        ("business_location", _normalize_business_location),
        ("business_intro", _normalize_business_intro),
        ("business_work_hours", _normalize_business_hours),
        ("note", _normalize_note),
    )
    facts: dict[str, object] = {}
    complete = True
    for name, normalizer in normalizers:
        raw = _attr(full_user, name)
        if raw is _MISSING:
            complete = False
            continue
        if raw is None:
            facts[name] = None
            continue
        value = normalizer(raw)
        if value is None:
            complete = False
            continue
        facts[name] = value
    return facts, complete


def normalize_user_names(user: object) -> tuple[dict[str, object], bool]:
    first_raw = _attr(user, "first_name")
    last_raw = _attr(user, "last_name")
    first_name, first_complete = _normalize_name_value(first_raw)
    last_name, last_complete = _normalize_name_value(last_raw)
    complete = first_complete and last_complete
    facts: dict[str, object] = {}
    if first_raw is not _MISSING:
        facts["first_name"] = first_name
    if last_raw is not _MISSING:
        facts["last_name"] = last_name
    if first_raw is not _MISSING or last_raw is not _MISSING:
        facts["name"] = " ".join(part for part in (first_name, last_name) if part)
    return facts, complete


def _normalize_name_value(raw: object) -> tuple[str | None, bool]:
    if raw is _MISSING:
        return None, False
    if raw is None:
        return None, True
    value = _string(raw)
    return value, value is not None


def _normalize_extra_usernames(user: object, username: object) -> tuple[object, bool]:
    raw_usernames = _attr(user, "usernames")
    if raw_usernames is _MISSING:
        return None, False
    if raw_usernames is None:
        return None, True
    usernames = _sequence(raw_usernames)
    if usernames is None:
        return None, False
    return [
        value for entry in usernames if (value := _string(_attr(entry, "username"))) is not None and value != username
    ], True


def _normalize_emoji_status(value: object) -> int | None:
    return _positive_integer(_attr(value, "document_id"))


def _store_optional_fact(
    facts: dict[str, object], name: str, raw: object, normalizer: Callable[[object], object | None]
) -> bool:
    if raw is _MISSING:
        return False
    if raw is None:
        facts[name] = None
        return True
    value = normalizer(raw)
    if value is None:
        return False
    facts[name] = value
    return True


def _normalize_user_optional(user: object) -> tuple[dict[str, object], bool]:
    facts: dict[str, object] = {}
    complete = True
    extra_usernames, usernames_complete = _normalize_extra_usernames(user, _string(_attr(user, "username")))
    if not usernames_complete:
        complete = False
    else:
        facts["extra_usernames"] = extra_usernames

    optional_fields = (
        ("emoji_status_id", _attr(user, "emoji_status"), _normalize_emoji_status),
        ("status", _attr(user, "status"), normalize_user_status),
        ("restriction_reason", _attr(user, "restriction_reason"), _normalize_restrictions),
    )
    for name, raw, normalizer in optional_fields:
        if not _store_optional_fact(facts, name, raw, normalizer):
            complete = False
    return facts, complete


def normalize_user_fields(user: object, *, default_unset_flags: bool = False) -> tuple[dict[str, object], bool]:
    """Normalize observed User fields, retaining missing and explicit null distinctions."""
    names, names_complete = normalize_user_names(user)
    scalars, scalars_complete = _normalize_scalar_fields(user, _USER_SCALAR_FIELDS)
    optional, optional_complete = _normalize_user_optional(user)
    if default_unset_flags:
        for name, kind in _USER_SCALAR_FIELDS:
            if kind == "bool" and _attr(user, name) is None:
                scalars[name] = False
    return names | scalars | optional, names_complete and scalars_complete and optional_complete


def _add_membership(facts: dict[str, object]) -> None:
    relationship: dict[str, object] = {
        name: facts[name] for name in ("contact", "mutual_contact", "close_friend") if name in facts
    }
    if "blocked" in facts:
        relationship["blocked"] = facts["blocked"]
    if relationship:
        facts["my_membership"] = {
            "is_member": bool(relationship.get("contact") or relationship.get("mutual_contact")),
            "is_admin": False,
            "admin_rights": None,
            "relationship": relationship,
        }


def _normalize_identity_patch(user: object, *, target_id: int, target_kind: TargetKind) -> dict[str, object]:
    """Return only identity fields explicitly materialized by Telegram."""
    patch: dict[str, object] = {"id": target_id, "type": target_kind.value}
    username = _normalized_username_observation(user)
    if username is not USERNAME_UNOBSERVED:
        patch["username"] = username
    name = _normalized_name_observation(user)
    if name is not USERNAME_UNOBSERVED:
        patch["name"] = name
    return patch


def _normalized_username_observation(user: object) -> object:
    raw_username = _attr(user, "username")
    primary_username = USERNAME_UNOBSERVED if raw_username is _MISSING else raw_username
    raw_usernames = _attr(user, "usernames")
    alternates = USERNAME_UNOBSERVED if raw_usernames is _MISSING else raw_usernames
    return observe_username(primary_username, alternates)


def _normalized_name_observation(user: object) -> object:
    first_raw = _attr(user, "first_name")
    last_raw = _attr(user, "last_name")
    if first_raw is _MISSING and last_raw is _MISSING:
        return USERNAME_UNOBSERVED
    first_name, _ = _normalize_name_value(first_raw)
    last_name, _ = _normalize_name_value(last_raw)
    name = " ".join(part for part in (first_name, last_name) if part)
    return name or None if first_raw is None and last_raw is None else name or USERNAME_UNOBSERVED


def _normalize_full_profile(
    full_user: object, user: object, *, target_id: int, target_kind: TargetKind
) -> tuple[dict[str, object], bool, dict[str, object]]:
    full_scalars, full_scalars_complete = _normalize_scalar_fields(full_user, _FULL_USER_SCALAR_FIELDS)
    nested, nested_complete = _normalize_nested_fields(full_user)
    user_fields, user_complete = normalize_user_fields(user)
    if _attr(user, "bot") is None:
        user_fields["bot"] = False
    facts = full_scalars | nested | user_fields
    _add_membership(facts)
    complete = all((full_scalars_complete, nested_complete, user_complete))
    return facts, complete, _normalize_identity_patch(user, target_id=target_id, target_kind=target_kind)


def _entity_id(value: object) -> int | None:
    return _positive_integer(_attr(value, "id"))


def _find_matching_user(
    users: tuple[object, ...], target_id: int, target_kind: TargetKind
) -> tuple[object | None, str | None]:
    matches = [user for user in users if _entity_id(user) == target_id]
    if not matches:
        return None, "target_identity_mismatch"
    if len(matches) != 1:
        return None, "target_identity_ambiguous"
    user = matches[0]
    if type(user).__name__ == "UserEmpty":
        return user, None
    raw_bot = _attr(user, "bot")
    is_bot = False if raw_bot is None else _boolean(raw_bot)
    if is_bot is None or is_bot is not (target_kind is TargetKind.BOT):
        return None, "target_kind_mismatch"
    return user, None


def _projection_provenance(
    declared_fields: tuple[str, ...],
    payload: Mapping[str, object],
    observation: ObservationBoundary,
    *,
    authoritative: bool,
) -> ProjectionProvenance:
    return ProjectionProvenance(
        endpoint=FULL_USER_ENDPOINT,
        normalization_version=NORMALIZATION_VERSION,
        declared_fields=declared_fields,
        materialized_fields=tuple(name for name in declared_fields if name in payload),
        authoritative=authoritative,
        observation=observation,
    )


def _unavailable(reason: str) -> ProjectionOutcome:
    return ProjectionOutcome(status=ProjectionStatus.UNAVAILABLE, payload=None, reason=reason, provenance=None)


def _channel_outcome(
    status: ProjectionStatus,
    payload: Mapping[str, object] | None,
    reason: str | None,
    observation: ObservationBoundary,
    *,
    authoritative: bool,
) -> ProjectionOutcome:
    return ProjectionOutcome(
        status=status,
        payload=payload,
        reason=reason,
        provenance=_projection_provenance(
            PERSONAL_CHANNEL_OWNED_FIELDS, payload or {}, observation, authoritative=authoritative
        ),
    )


def _channel_metadata_outcome(
    payload: dict[str, object], channel_id: int, chats: object, observation: ObservationBoundary
) -> ProjectionOutcome:
    chat_values = _sequence(chats)
    if chat_values is None:
        return _channel_outcome(
            ProjectionStatus.PARTIAL, payload, "channel_metadata_missing", observation, authoritative=False
        )
    matching_chat = next((chat for chat in chat_values if _entity_id(chat) == channel_id), None)
    title = _string(_attr(matching_chat, "title")) if matching_chat is not None else None
    username = _string(_attr(matching_chat, "username")) if matching_chat is not None else None
    if title is None and username is None:
        return _channel_outcome(
            ProjectionStatus.PARTIAL, payload, "channel_metadata_invalid", observation, authoritative=False
        )
    if title is not None:
        payload["title"] = title
    if username is not None:
        payload["username"] = username
    return _channel_outcome(ProjectionStatus.USABLE, payload, None, observation, authoritative=True)


def _normalize_personal_channel(
    full_user: object, chats: object, observation: ObservationBoundary
) -> ProjectionOutcome:
    raw_id = _attr(full_user, "personal_channel_id")
    if raw_id is _MISSING:
        return _channel_outcome(
            ProjectionStatus.PARTIAL, None, "personal_channel_id_missing", observation, authoritative=False
        )
    if raw_id is None:
        return _channel_outcome(
            ProjectionStatus.ABSENT,
            {"personal_channel_id": None},
            None,
            observation,
            authoritative=True,
        )
    channel_id = _positive_integer(raw_id)
    if channel_id is None:
        return _channel_outcome(
            ProjectionStatus.PARTIAL, None, "personal_channel_id_invalid", observation, authoritative=False
        )
    payload: dict[str, object] = {"personal_channel_id": channel_id}
    attached_message_id = _positive_integer(_attr(full_user, "personal_channel_message"))
    if attached_message_id is not None:
        payload["personal_channel_message"] = attached_message_id
    return _channel_metadata_outcome(payload, channel_id, chats, observation)


def _normalize_request_kind(target_id: int, target_kind: TargetKind | str) -> TargetKind:
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id <= 0:
        raise ValueError("target_id must be a positive integer")
    try:
        return TargetKind(target_kind)
    except (TypeError, ValueError) as exc:
        raise ValueError("target_kind must be 'user' or 'bot'") from exc


def _resolve_response_target(
    response: object, target_id: int, target_kind: TargetKind
) -> tuple[object, object | None, str | None]:
    full_user = _attr(response, "full_user")
    users = _sequence(_attr(response, "users"))
    if response is None:
        return full_user, None, "invalid_response"
    if full_user is _MISSING or full_user is None:
        return full_user, None, "missing_full_user"
    full_id = _attr(full_user, "id")
    if full_id is not _MISSING and _positive_integer(full_id) != target_id:
        return full_user, None, "full_user_identity_mismatch"
    if users is None:
        return full_user, None, "missing_users"
    user, reason = _find_matching_user(users, target_id, target_kind)
    return full_user, user, reason


def normalize_full_user_response(
    response: object,
    *,
    target_id: int,
    target_kind: TargetKind | str,
    observation: ObservationBoundary | None = None,
    owner_account_id: int | None = None,
) -> UserProfileObservation:
    """Validate and normalize one response for a User or Bot target.

    A valid target identity produces a usable full-profile outcome even when
    channel facts are deficient.  Channel absence is authoritative only when
    Telegram explicitly returns ``personal_channel_id=None``.  All response
    validation failures produce two unavailable outcomes with no provenance,
    so a caller cannot accidentally create a reusable receipt.
    """

    normalized_kind = _normalize_request_kind(target_id, target_kind)
    boundary = observation or ObservationBoundary()
    full_user, user, reason = _resolve_response_target(response, target_id, normalized_kind)
    if reason is not None or user is None:
        failure_reason = reason or "target_identity_missing"
        return UserProfileObservation(
            target_id=target_id,
            target_kind=normalized_kind,
            full_profile=_unavailable(failure_reason),
            personal_channel=_unavailable(failure_reason),
        )

    profile, complete, identity_patch = _normalize_full_profile(
        full_user, user, target_id=target_id, target_kind=normalized_kind
    )
    semantic = normalize_semantic_profile(
        user, full_user, target_id=target_id, owner_account_id=owner_account_id, observation=boundary
    )
    semantic = project_contact_profile(semantic, user)
    _retain_authorized_legacy_fields(profile, user, full_user, semantic)
    complete = complete and semantic.complete
    identity_observation = (
        observe_dialog_identity(
            user,
            dialog_id=target_id,
            source="profile",
            observed_at=int(boundary.started_at),
        )
        if boundary.valid and boundary.started_at is not None
        else None
    )
    identity_patch, identity_observation = _authorized_identity(user, semantic, identity_patch, identity_observation)
    profile_provenance = _projection_provenance(FULL_PROFILE_OWNED_FIELDS, profile, boundary, authoritative=complete)
    return UserProfileObservation(
        target_id=target_id,
        target_kind=normalized_kind,
        full_profile=ProjectionOutcome(
            status=ProjectionStatus.USABLE,
            payload=profile,
            reason=None if complete else "full_profile_fields_unknown",
            provenance=profile_provenance,
            identity_patch=identity_patch,
            dialog_identity_observation=identity_observation,
        ),
        personal_channel=_normalize_personal_channel(full_user, _attr(response, "chats"), boundary),
        semantic_snapshot=semantic,
    )


def _retain_authorized_legacy_fields(
    profile: dict[str, object], user: object, full_user: object, semantic: ProfileSemanticSnapshot
) -> None:
    """Keep partial or privacy-dependent omission from erasing retained v1 facts."""
    aliases = {"extra_usernames": "usernames", "emoji_status_id": "emoji_status"}
    user_fields = {name for name, _kind in _USER_SCALAR_FIELDS} | {
        "name",
        "first_name",
        "last_name",
        "extra_usernames",
        "emoji_status_id",
        "status",
        "restriction_reason",
    }
    for name in tuple(profile):
        source = user if name in user_fields else full_user
        if type(source).__name__ not in {"User", "UserFull"}:
            continue
        path = f"{'user' if name in user_fields else 'full_user'}.{aliases.get(name, name)}"
        if not _legacy_field_authoritative(semantic, name, path):
            profile.pop(name)
    _retain_membership(profile, user, full_user, semantic)


_LEGACY_COMPONENTS: dict[str, tuple[str, ...]] = {
    "birthday": ("day", "month", "year"),
    "bot_info": ("description", "commands"),
    "business_location": ("address", "geo_point.lat", "geo_point.long"),
    "business_intro": ("title", "description"),
    "business_work_hours": ("timezone_id",),
    "note": ("text",),
    "emoji_status_id": ("document_id",),
}


def _paths_authoritative(semantic: ProfileSemanticSnapshot, paths: tuple[str, ...]) -> bool:
    return all(path in semantic.coverage and semantic.coverage[path].authoritative for path in paths)


def _retain_membership(
    profile: dict[str, object], user: object, full_user: object, semantic: ProfileSemanticSnapshot
) -> None:
    paths: tuple[str, ...] = ()
    if type(user).__name__ in {"User", "UserEmpty"}:
        paths += ("user.contact", "user.mutual_contact", "user.close_friend")
    if type(full_user).__name__ == "UserFull":
        paths += ("full_user.blocked",)
    if not _paths_authoritative(semantic, paths):
        profile.pop("my_membership", None)


def _authorized_identity(
    user: object,
    semantic: ProfileSemanticSnapshot,
    patch: dict[str, object],
    observation: DialogIdentityObservation | None,
) -> tuple[dict[str, object], DialogIdentityObservation | None]:
    if type(user).__name__ not in {"User", "UserEmpty"}:
        return patch, observation
    name = _paths_authoritative(semantic, ("user.first_name", "user.last_name"))
    username = _paths_authoritative(semantic, ("user.username", "user.usernames"))
    if not name:
        patch.pop("name", None)
    if not username:
        patch.pop("username", None)
    if observation is not None:
        observation = replace(
            observation,
            name=observation.name if name else IDENTITY_OMITTED,
            username=observation.username if username else IDENTITY_OMITTED,
            complete=observation.complete and name and username,
        )
    return patch, observation


def _legacy_field_authoritative(semantic: ProfileSemanticSnapshot, name: str, path: str) -> bool:
    # A v1 compound value may replace only its own observed components.
    if name == "name":
        return _paths_authoritative(semantic, ("user.first_name", "user.last_name"))
    for component in _LEGACY_COMPONENTS.get(name, ("",)):
        key = f"{path}.{component}" if component else path
        coverage = semantic.coverage.get(key) or semantic.coverage.get(path)
        if coverage is not None and not coverage.authoritative:
            return False
    return True


__all__ = [
    "FullProfileFacts",
    "ObservationBoundary",
    "PersonalChannelFacts",
    "ProjectionOutcome",
    "ProjectionProvenance",
    "ProjectionStatus",
    "TargetKind",
    "normalize_full_user_response",
    "normalize_user_fields",
    "normalize_user_names",
    "normalize_user_status",
]
