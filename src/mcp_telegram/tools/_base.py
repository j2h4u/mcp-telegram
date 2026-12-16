import functools
import itertools
import json
import logging
import re
import typing as t
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, singledispatch
from typing import TypedDict, Unpack

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from jsonschema.exceptions import ValidationError as SchemaValidationError  # type: ignore[import-untyped]
from mcp.types import (
    EmbeddedResource,
    ImageContent,
    TextContent,
    Tool,
    ToolAnnotations,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..daemon_client import DaemonConnection, DaemonNotRunningError, daemon_connection
from ..dialog_selector import required_dialog_selector
from ..errors import action_text
from ..sync_assessment import ASSESSMENT_SCHEMA, ASSESSMENT_TOOLS
from ..temporal import (
    normalize_temporal_output_schema,
    project_temporal_response,
    response_timezone,
    validate_timezone,
)

__all__ = ["DaemonConnection", "DaemonNotRunningError", "daemon_connection"]

logger = logging.getLogger(__name__)
DEFAULT_DIRECTORY_COVERAGE = {
    "status": "never",
    "publication_generation": 0,
    "observation_started_at": 0,
    "age_seconds": 0,
    "refresh_status": "never",
    "reason": None,
    "lookup_complete": False,
    "lookup_fresh": False,
}


def dialog_selector_request(*, exact_id: object, dialog: object) -> dict[str, object]:
    selector = required_dialog_selector(exact_id=exact_id, dialog=dialog)
    if selector.exact_id is not None:
        return {"dialog_id": selector.exact_id}
    return {"dialog": selector.query}


_TOOL_TITLE_WORDS_MIN = 1
_TOOL_TITLE_WORDS_MAX = 3
_DAEMON_NOT_RUNNING_KIND = "not_running"
_DAEMON_NOT_RUNNING_TEXT = "Telegram backend is not running.\nAction: Start it with: mcp-telegram sync"
_DAEMON_TIMEOUT_TEXT = (
    "Telegram backend IPC timed out; request completion may be unconfirmed and the running service may still own "
    "the request.\nAction: Inspect service status and wait before retrying a mutation."
)
_DAEMON_CONNECT_TIMEOUT_TEXT = (
    "Telegram backend connection was not established before the IPC timeout.\n"
    "Action: Inspect the existing service and try connecting again later."
)
_DAEMON_CONNECTION_FAILURE_TEXT = (
    "Telegram backend connection failed while handling the request.\n"
    "Action: Retry the tool call. If this repeats, inspect service logs for daemon IPC errors."
)
_DAEMON_NOT_RUNNING_TEXT_BY_KIND = {
    "connect_timeout": _DAEMON_CONNECT_TIMEOUT_TEXT,
    **dict.fromkeys(("send_timeout", "response_timeout"), _DAEMON_TIMEOUT_TEXT),
    **dict.fromkeys(("connection_broken", "malformed_response"), _DAEMON_CONNECTION_FAILURE_TEXT),
    _DAEMON_NOT_RUNNING_KIND: _DAEMON_NOT_RUNNING_TEXT,
}

_PURE_NULL_SCHEMA = object()

ACTIVE_ACCOUNT_PROTECTION_SCHEMA: dict[str, object] = {
    "type": "object",
    "description": (
        "Global background Telegram acquisition status. It does not describe this tool's outcome, "
        "data source, completeness, or a request caused by this read."
    ),
    "properties": {
        "status": {"const": "active"},
        "outbound_acquisition": {"const": "blocked"},
        "recovery": {"enum": ["manual", "automatic"]},
        "automatic_resume": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "eligible": {
                    "type": "boolean",
                    "description": "Policy eligibility; dispatch still requires the due trial and admission checks.",
                },
                "phase": {"enum": ["fencing", "waiting", "consumed", "succeeded", "exhausted"]},
                "cause": {"enum": ["flood_wait", "transient", "read_uncertainty"]},
                "block_reason": {"type": "string"},
                "state": {"enum": ["reconciling", "waiting", "trial", "stability", "manual", "disabled"]},
                "attempts": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 6,
                    "description": "FloodWait budget attempts.",
                },
                "max_attempts": {"const": 6, "description": "FloodWait budget limit, not the total trial limit."},
                "attempts_total": {"type": "integer", "minimum": 0},
                "attempts_by_policy": {
                    "type": "object",
                    "properties": {
                        "flood_wait": {"type": "integer", "minimum": 0},
                        "transient": {"type": "integer", "minimum": 0},
                        "read_uncertainty": {"type": "integer", "minimum": 0},
                    },
                    "required": ["flood_wait", "transient", "read_uncertainty"],
                    "additionalProperties": False,
                },
                "next_attempt_at_utc": {"type": "number", "minimum": 0},
                "next_trial_at_utc": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Durably scheduled conditional trial time, not a recovery ETA.",
                },
                "known_restriction_until_utc": {"type": "number", "minimum": 0},
            },
            "required": ["enabled", "state", "attempts", "max_attempts"],
            "additionalProperties": False,
        },
        "notice": {"type": "string"},
        "reason": {"type": "string"},
        "opened_at": {"type": "integer"},
        "known_retry_until_utc": {"type": "number", "minimum": 0},
        "unresolved_request_count": {"type": "integer", "minimum": 0},
        "blocking_request_count": {"type": "integer", "minimum": 0},
        "historical_unknown_request_count": {"type": "integer", "minimum": 0},
        "unresolved_requests": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "maxLength": 256},
                    "phase": {"enum": ["prepared", "unknown"]},
                    "blocks_acquisition": {"type": "boolean"},
                },
                "required": ["method", "phase"],
                "additionalProperties": False,
            },
        },
        "unresolved_requests_truncated": {"type": "boolean"},
    },
    "required": ["status", "outbound_acquisition", "recovery", "notice"],
    "additionalProperties": False,
}


def _native_content_field(key: object, value: Mapping[object, object]) -> bool:
    return key == "rich_message" or (key == "todo" and value.get("type") == "todo")


def omit_none_mapping_values(value: object) -> object:
    """Omit ``None``-valued mapping properties from an MCP response.

    This is deliberately a mapping-only operation: ``None`` elements in lists
    and tuples are data and remain present.  Nested mappings are handled at the
    final MCP boundary so both normal structured results and direct
    ``ToolResult`` paths share one wire contract.
    """
    if isinstance(value, Mapping):
        return {
            key: item if _native_content_field(key, value) else omit_none_mapping_values(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [omit_none_mapping_values(item) for item in value]
    if isinstance(value, tuple):
        return tuple(omit_none_mapping_values(item) for item in value)
    return value


def _schema_is_null(value: object) -> bool:
    if value is _PURE_NULL_SCHEMA:
        return True
    if not isinstance(value, dict):
        return False
    schema_type = value.get("type")
    if schema_type in ("null", ["null"]):
        return True
    if "const" in value and value["const"] is None:
        return True
    enum = value.get("enum")
    return bool(isinstance(enum, list) and enum and all(item is None for item in enum))


def _schema_enum_has_null(value: dict[object, object]) -> bool:
    enum = value.get("enum")
    return isinstance(enum, list) and any(item is None for item in enum)


def _schema_has_null(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    schema_type = value.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    for union_key in ("anyOf", "oneOf"):
        variants = value.get(union_key)
        if isinstance(variants, list) and any(_schema_has_null(item) for item in variants):
            return True
    if _schema_enum_has_null(value):
        return True
    return _schema_is_null(value)


def _normalize_schema_properties(child: dict[object, object]) -> dict[object, object]:
    properties: dict[object, object] = {}
    for property_name, property_schema in child.items():
        normalized_property = _normalize_output_schema_node(property_schema, nullable_property=True)
        if normalized_property is not _PURE_NULL_SCHEMA:
            properties[property_name] = normalized_property
    return properties


def _merge_nullable_union_variant(normalized: dict[str, object], variants: list[object]) -> dict[str, object] | object:
    replacement = variants[0]
    if not isinstance(replacement, dict):
        return replacement
    metadata = {key: item for key, item in normalized.items() if key not in {"anyOf", "oneOf"}}
    return {**replacement, **metadata}


def _normalize_nullable_union(normalized: dict[str, object], union_key: str) -> dict[str, object] | object:
    variants = normalized.get(union_key)
    if not isinstance(variants, list):
        return normalized
    non_null_variants = [variant for variant in variants if not _schema_is_null(variant)]
    if len(non_null_variants) == 0:
        return _PURE_NULL_SCHEMA
    if len(non_null_variants) == len(variants):
        return normalized
    if len(non_null_variants) == 1:
        return _merge_nullable_union_variant(normalized, non_null_variants)
    normalized[union_key] = non_null_variants
    return normalized


def _normalize_nullable_type(normalized: dict[str, object]) -> dict[str, object] | object:
    schema_type = normalized.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        non_null_types = [item for item in schema_type if item != "null"]
        if not non_null_types:
            return _PURE_NULL_SCHEMA
        normalized["type"] = non_null_types[0] if len(non_null_types) == 1 else non_null_types
    elif schema_type == "null" or ("const" in normalized and normalized["const"] is None):
        return _PURE_NULL_SCHEMA
    return normalized


def _remove_null_enum(normalized: dict[str, object]) -> None:
    enum = normalized.get("enum")
    if isinstance(enum, list) and None in enum:
        normalized["enum"] = [item for item in enum if item is not None]


def _normalize_nullable_schema(normalized: dict[str, object]) -> dict[str, object] | object:
    normalized_type = _normalize_nullable_type(normalized)
    if normalized_type is _PURE_NULL_SCHEMA or not isinstance(normalized_type, dict):
        return normalized_type
    normalized = normalized_type

    for union_key in ("anyOf", "oneOf"):
        normalized_union = _normalize_nullable_union(normalized, union_key)
        if normalized_union is _PURE_NULL_SCHEMA or not isinstance(normalized_union, dict):
            return normalized_union
        normalized = normalized_union

    _remove_null_enum(normalized)
    return normalized


def _normalize_required_properties(normalized: dict[str, object], original: dict[str, object]) -> None:
    properties = normalized.get("properties")
    required = normalized.get("required")
    original_properties = original.get("properties")
    if not isinstance(properties, dict) or not isinstance(required, list) or not isinstance(original_properties, dict):
        return
    nullable_names = {
        name for name, original_schema in original_properties.items() if _schema_has_null(original_schema)
    }
    normalized["required"] = [name for name in required if name in properties and name not in nullable_names]


def _normalize_schema_child(key: str, child: object, *, nullable_property: bool) -> object:
    if key == "properties" and isinstance(child, dict):
        return _normalize_schema_properties(child)
    child_nullable_property = nullable_property and key in {"anyOf", "oneOf"}
    return _normalize_output_schema_node(child, nullable_property=child_nullable_property)


def _normalize_output_schema_node(value: object, *, nullable_property: bool = False) -> object:
    """Normalize the small JSON Schema subset used by MCP output schemas.

    Nullability is removed only for object properties, where a null value is
    omitted from the wire object.  Array item schemas intentionally retain
    null so ``[None]`` remains a valid and lossless response.
    """
    if isinstance(value, list):
        return [_normalize_output_schema_node(item, nullable_property=nullable_property) for item in value]
    if not isinstance(value, dict):
        return value

    normalized: dict[str, object] = {}
    for key, child in value.items():
        normalized[key] = _normalize_schema_child(key, child, nullable_property=nullable_property)

    if nullable_property:
        normalized_nullable = _normalize_nullable_schema(normalized)
        if normalized_nullable is _PURE_NULL_SCHEMA or not isinstance(normalized_nullable, dict):
            return normalized_nullable
        normalized = normalized_nullable

    _normalize_required_properties(normalized, value)
    return normalized


def normalize_output_schema(schema: dict[str, object] | None) -> dict[str, object] | None:
    """Return the advertised output schema for the None-omitting wire contract."""
    if schema is None:
        return None
    normalized_value = _normalize_output_schema_node(deepcopy(schema))
    normalized = t.cast(dict[str, object], normalized_value)
    if normalized is _PURE_NULL_SCHEMA or not isinstance(normalized, dict):
        raise ValueError("Output schema root must remain an object schema")
    return normalized


# Each path controls schema and payload restoration, plus requiredness.
_MEANINGFUL_NULLS: dict[str, tuple[tuple[tuple[str, ...], bool], ...]] = {
    "get_entity_info": ((("semantic",), False), (("page",), False)),
    "get_sync_status": (
        (("enrollment_enabled",), True),
        (("latest_retained_message",), True),
        (("message_delivery",), False),
    ),
    "list_topics": ((("topics", "*", "title"), True),),
    "get_folder": ((("definition", "source_position"), True),),
}


def _restore_schema_path(
    target: dict[str, object], source: dict[str, object], path: tuple[str, ...], required: bool
) -> None:
    for part in path[:-1]:
        if part == "*":
            target = t.cast(dict[str, object], target["items"])
            source = t.cast(dict[str, object], source["items"])
        else:
            target = t.cast(dict[str, object], t.cast(dict[str, object], target["properties"])[part])
            source = t.cast(dict[str, object], t.cast(dict[str, object], source["properties"])[part])
    key = path[-1]
    t.cast(dict[str, object], target["properties"])[key] = deepcopy(
        t.cast(dict[str, object], source["properties"])[key]
    )
    if required:
        fields = t.cast(list[str], target["required"])
        if key not in fields:
            fields.append(key)


def _restore_payload_path(target: object, source: object, path: tuple[str, ...]) -> None:
    if path[0] == "*":
        if isinstance(target, list) and isinstance(source, list):
            for dst, src in zip(target, source, strict=True):
                _restore_payload_path(dst, src, path[1:])
    elif isinstance(target, dict) and isinstance(source, dict):
        key = path[0]
        if key in source:
            if len(path) == 1:
                target[key] = deepcopy(source[key])
            elif key in target:
                _restore_payload_path(target[key], source[key], path[1:])


def preserve_meaningful_nulls(name: str, original: dict[str, object], output: dict[str, object]) -> None:
    """Restore explicitly supplied semantic nulls after generic payload cleanup."""
    for path, _ in _MEANINGFUL_NULLS.get(name, ()):
        _restore_payload_path(output, original, path)


def _registered_output_schema(name: str, schema: dict[str, object] | None) -> dict[str, object] | None:
    temporal = normalize_temporal_output_schema(schema)
    normalized = normalize_output_schema(temporal)
    if normalized is not None and temporal is not None:
        for path, required in _MEANINGFUL_NULLS.get(name, ()):
            if name != "get_entity_info" or path[0] in t.cast(dict[str, object], temporal["properties"]):
                _restore_schema_path(normalized, temporal, path, required)
        if name == "get_entity_info" and "$defs" in temporal:
            normalized["$defs"] = deepcopy(temporal["$defs"])
    if name in ASSESSMENT_TOOLS and normalized is not None:
        properties = t.cast(dict[str, object], normalized["properties"])
        properties["assessment"] = deepcopy(ASSESSMENT_SCHEMA)
    return _protection_output_schema(normalized)


def _protection_output_schema(schema: dict[str, object] | None) -> dict[str, object] | None:
    if schema is None:
        return None
    result = deepcopy(schema)
    properties = result.get("properties")
    required = result.pop("required", None)
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise ValueError("Tool output schema must have root properties and required fields")
    if "error" in properties or "account_protection" in properties:
        raise ValueError("Tool output schema uses a reserved shared response property")
    properties["error"] = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "message": {"type": "string"},
            "action": {"type": "string"},
            "details": {"type": "object"},
        },
        "required": ["code", "message", "action"],
        "additionalProperties": False,
    }
    properties["account_protection"] = {
        "description": (
            "Global background Telegram acquisition status; this does not change the tool result or "
            "establish its source or coverage."
        ),
        "oneOf": [
            deepcopy(ACTIVE_ACCOUNT_PROTECTION_SCHEMA),
            {
                "type": "object",
                "description": (
                    "Global background acquisition status could not be confirmed; the tool result and "
                    "its source and coverage remain independent."
                ),
                "properties": {"status": {"const": "unavailable"}, "notice": {"type": "string"}},
                "required": ["status", "notice"],
                "additionalProperties": False,
            },
        ],
    }
    if_schema = {"required": ["error"]}
    then_schema = {
        "properties": {"error": {}, "account_protection": {}},
        "additionalProperties": False,
    }
    result.update(
        {
            "if": if_schema,
            "then": then_schema,
            "else": {"required": required},
        }
    )
    return result


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = Field(
        default="UTC",
        description=(
            "IANA timezone used only to render timestamps in this response. "
            "Defaults to UTC and never changes UTC query boundaries."
        ),
    )

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            return validate_timezone(value)
        except ValueError as exc:
            raise ValueError("timezone must be a known IANA timezone") from exc


class ToolResultMetadata(TypedDict, total=False):
    result_count: int
    has_cursor: bool
    page_depth: int
    has_filter: bool


def _text_response(text: str) -> list[TextContent]:
    """Wrap a plain string in the MCP TextContent envelope."""
    return [TextContent(type="text", text=text)]


def _daemon_not_running_text(exc: DaemonNotRunningError | None = None) -> str:
    """Return user-facing error text for daemon IPC failures."""
    return _DAEMON_NOT_RUNNING_TEXT_BY_KIND.get(_daemon_failure_kind(exc), _DAEMON_NOT_RUNNING_TEXT)


def _daemon_failure_kind(exc: DaemonNotRunningError | None) -> str:
    if exc is None:
        return _DAEMON_NOT_RUNNING_KIND
    return exc.kind


def _check_daemon_response(
    response: Mapping[str, object],
    *,
    action: str = "Retry with corrected arguments or inspect the relevant status/list tool for valid ids.",
    **extra_kwargs: Unpack[ToolResultMetadata],
) -> ToolResult | None:
    """Return a ToolResult with error text if response is not ok, else None.

    Callers use: ``if err := _check_daemon_response(response): return err``
    """
    if response.get("ok") is True:
        return None
    error_detail = _daemon_response_message(response)
    error_code = response.get("error")
    if isinstance(error_code, str) and error_code and error_code not in str(error_detail):
        text = f"Error: {error_code}: {error_detail}"
    else:
        text = f"Error: {error_detail}"
    text = _daemon_error_action(text, response.get("required_action"), action)
    details = response.get("details")
    return error_result(
        text,
        error_code=safe_error_code(error_code),
        details=details if isinstance(details, Mapping) else None,
        **extra_kwargs,
    )


async def native_management_request(args: ToolArgs, method: str) -> dict[str, object] | ToolResult:
    """Call a native management command and classify uncertain completion."""
    try:
        async with daemon_connection() as conn:
            response = await conn.request(
                {"method": method, **args.model_dump(exclude_unset=True, exclude={"timezone"})}
            )
    except DaemonNotRunningError as exc:
        if exc.kind in {"not_running", "connect_timeout"}:
            return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")
        subject, preposition = {
            "manage_contact": ("Contact", "with"),
            "manage_contact_note": ("Contact note", "using"),
            "manage_folder": ("Folder", "using"),
        }[method]
        return error_result(
            f"{subject} completion is unconfirmed.\nAction: retry the exact operation {preposition} the same operation key.",
            error_code=f"{method.removeprefix('manage_')}_completion_unconfirmed",
        )
    if error := _check_daemon_response(response):
        return error
    response.pop("request_id", None)
    return response


async def native_read_request(args: ToolArgs, method: str) -> ToolResult:
    """Read a native management projection from the daemon."""
    try:
        async with daemon_connection() as conn:
            response = await conn.request(
                {"method": method, **args.model_dump(exclude_unset=True, exclude={"timezone"})}
            )
    except DaemonNotRunningError as exc:
        return error_result(_daemon_not_running_text(exc), error_code=f"daemon_{exc.kind}")
    if error := _check_daemon_response(response):
        return error
    response.pop("request_id", None)
    return structured_result(response)


def contact_verification_guidance(response: dict[str, object], subject: str) -> None:
    """Explain an inconclusive contact or note mutation without changing its outcome."""
    if response.get("verification") == "inconclusive" and response.get("outcome") in {"unknown", "acknowledged"}:
        response["required_action"] = (
            f"The outcome remains unknown. Inspect the current local {subject} and reuse the exact operation key and request body to inspect it; "
            "do not repeat the write while the outcome is unresolved."
            if response.get("outcome") == "unknown"
            else f"The write was acknowledged, but its result could not be verified. Inspect the current local {subject}; "
            "do not retry the write with the same or a new key."
        )


def _daemon_response_message(response: Mapping[str, object]) -> str:
    for key in ("message", "detail"):
        value = response.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return "Request failed."


def _daemon_error_action(text: str, required_action: object, fallback: str) -> str:
    action = fallback
    if required_action == "manual_operator_recovery":
        action = "Recovery requires operator action."
    elif isinstance(required_action, str) and required_action.strip():
        action = required_action.strip()
    if required_action == "manual_operator_recovery" or (isinstance(required_action, str) and required_action.strip()):
        text = _without_action_lines(text)
    if "action:" not in text.lower():
        text = action_text(text, action)
    return text


def _without_action_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lower().startswith("action:"))


@dataclass
class ToolResult:
    """Internal wrapper carrying MCP content plus telemetry metadata."""

    content: t.Sequence[TextContent | ImageContent | EmbeddedResource] = ()
    is_error: bool = False
    structured_content: dict[str, object] | None = None
    result_count: int = 0
    has_cursor: bool = False
    page_depth: int = 1
    has_filter: bool = False
    error_code: str | None = None

    def __post_init__(self) -> None:
        """Give every recoverable error a bounded machine code."""
        if self.is_error:
            structured_error = (self.structured_content or {}).get("error")
            self.error_code = safe_error_code(self.error_code, fallback=safe_error_code(structured_error))


ToolArgT = t.TypeVar("ToolArgT", bound=ToolArgs)
type ToolRunnerFunc[TToolArg: ToolArgs] = t.Callable[[TToolArg], t.Awaitable[ToolResult]]


@dataclass(frozen=True)
class ToolRegistryEntry:
    cls: type[ToolArgs]
    posture: str
    annotations: ToolAnnotations | None
    exported_name: str
    title: str
    output_schema: dict[str, object] | None = None

    def __iter__(self) -> t.Iterator[object]:
        """Preserve tuple-unpack compatibility while callers migrate."""
        yield self.cls
        yield self.posture
        yield self.annotations

    def __getitem__(self, index: int) -> object:
        return (self.cls, self.posture, self.annotations)[index]


def structured_result(structured_content: Mapping[str, object], **metadata: Unpack[ToolResultMetadata]) -> ToolResult:
    """Return a successful structured-only tool result."""
    content = project_temporal_response(dict(structured_content), response_timezone.get())
    return ToolResult(content=(), structured_content=content, **metadata)


_MACHINE_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def safe_error_code(value: object, *, fallback: str = "tool_error") -> str:
    """Return a bounded machine code without inspecting human-facing text."""
    if isinstance(value, str) and _MACHINE_ERROR_CODE_RE.fullmatch(value):
        return value
    return fallback


def error_result(
    text: str,
    *,
    error_code: str = "tool_error",
    details: Mapping[str, object] | None = None,
    **metadata: Unpack[ToolResultMetadata],
) -> ToolResult:
    """Return recoverable error text; the MCP boundary adds its structured envelope."""
    result = ToolResult(
        content=_text_response(text),
        is_error=True,
        error_code=safe_error_code(error_code),
        **metadata,
    )
    if details is not None:
        result.structured_content = {"details": dict(details)}
    return result


async def _send_telemetry_event(event_dict: dict[str, object]) -> None:
    """Fire-and-forget: send telemetry to daemon. Never raises."""
    try:
        async with daemon_connection() as conn:
            await conn.record_telemetry(event=event_dict)
    except Exception as exc:  # noqa: BLE001 - telemetry must never affect tool execution
        logger.debug("telemetry_send_failed: %s", exc)


def _track_tool_telemetry(tool_name: str) -> t.Callable[[ToolRunnerFunc[ToolArgT]], ToolRunnerFunc[ToolArgT]]:
    """Decorator that installs response-timezone projection around a runner.

    Telemetry is emitted by the MCP boundary in ``server.call_tool`` so every
    logical call, including validation and cancellation, is recorded exactly once.
    """

    def decorator(fn: ToolRunnerFunc[ToolArgT]) -> ToolRunnerFunc[ToolArgT]:
        @functools.wraps(fn)
        async def wrapper(args: ToolArgT) -> ToolResult:
            logger.debug("method[%s]", tool_name)
            timezone_token = response_timezone.set(args.timezone)
            try:
                return await fn(args)
            finally:
                response_timezone.reset(timezone_token)

        return wrapper

    return decorator


@singledispatch
def tool_runner(
    args: ToolArgs,
) -> t.Awaitable[ToolResult]:
    """Dispatch a ToolArgs instance to its registered async handler."""
    raise NotImplementedError(f"Unsupported type: {type(args)}")


# ---------------------------------------------------------------------------
# Explicit tool registry — replaces class introspection + sys.modules lookup
# ---------------------------------------------------------------------------

TOOL_REGISTRY: dict[str, ToolRegistryEntry] = {}


def _class_name_to_snake(name: str) -> str:
    first_pass = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub("([a-z0-9])([A-Z])", r"\1_\2", first_pass).lower()


def mcp_tool(
    name: str,
    title: str | None = None,
    *,
    posture: str = "primary",
    annotations: ToolAnnotations | None = None,
    output_schema: dict[str, object] | None = None,
) -> t.Callable[[ToolRunnerFunc[ToolArgT]], ToolRunnerFunc[ToolArgT]]:
    """Register runner with singledispatch + timezone projection + tool registry.

    ``posture`` is a free-form internal label used for audits and documentation.
    Current values used in the codebase:

    * ``"primary"`` — core tools the LLM should reach for first.
    * ``"secondary/helper"`` — supporting tools (e.g. analytics, diagnostics).

    ``annotations`` is an optional ``ToolAnnotations`` instance carrying MCP
    behavioural hints (``readOnlyHint``, ``destructiveHint``, etc.) that
    clients and orchestrators use to gauge safety before invoking the tool.

    Replaces the 3-step manual registration:
      1. @tool_runner.register
      2. @_track_tool_telemetry("ToolName")
      3. TOOL_REGISTRY["ToolName"] = (ToolClass, posture, annotations)

    The decorated function must have a parameter annotated as ``args: YourToolArgs``
    — the parameter name ``args`` is required (used for type hint introspection).

    Usage:
        class MyTool(ToolArgs): ...

        @mcp_tool(name="my_tool", title="My Tool", annotations=ToolAnnotations(read_only_hint=True))
        async def my_tool(args: MyTool) -> ToolResult: ...
    """

    def decorator(fn: ToolRunnerFunc[ToolArgT]) -> ToolRunnerFunc[ToolArgT]:
        hints = t.get_type_hints(fn)
        cls_obj = t.cast(type[ToolArgs], hints["args"])
        if not isinstance(cls_obj, type) or not issubclass(cls_obj, ToolArgs):
            raise TypeError("@mcp_tool runner must annotate args with a ToolArgs subclass")
        cls: type[ToolArgs] = cls_obj
        exported_name = name
        exported_title = title
        exported_posture = posture
        if title is None and name in {"primary", "secondary/helper"}:
            exported_name = _class_name_to_snake(cls.__name__)
            exported_title = cls.__name__
            exported_posture = name
        # Apply telemetry wrapper
        wrapped = _track_tool_telemetry(exported_name)(fn)
        # Register with singledispatch
        tool_runner.register(cls, wrapped)
        # Add to registry
        TOOL_REGISTRY[exported_name] = ToolRegistryEntry(
            cls=cls,
            posture=exported_posture,
            annotations=annotations,
            exported_name=exported_name,
            title=exported_title or cls.__name__,
            output_schema=_registered_output_schema(exported_name, output_schema),
        )
        return wrapped

    return decorator


def tool_description(exported_name: str, cls: type[ToolArgs], entry: ToolRegistryEntry) -> Tool:
    """Build an MCP Tool descriptor from registry metadata."""
    schema = t.cast(dict[str, t.Any], _sanitize_tool_schema(cls.model_json_schema()))
    return Tool(
        name=exported_name,
        title=entry.title,
        description=cls.__doc__,
        input_schema=schema,
        output_schema=entry.output_schema,
        annotations=entry.annotations,
    )


def _sanitize_tool_schema(value: object) -> object:
    """Return MCP-friendly JSON schema without explicit null unions.

    Why: Claude Desktop and other MCP clients reject or misrender ``anyOf``
    with null variants as required fields. This strips those patterns so
    optional params appear as truly optional.

    Transforms: single-item ``anyOf`` with null variant → merged into parent dict;
    strips ``default: None`` from non-null typed fields.
    """
    if isinstance(value, dict):
        sanitized = {key: _sanitize_tool_schema(item) for key, item in value.items()}
        return _sanitize_schema_dict(sanitized)

    if isinstance(value, list):
        return [_sanitize_tool_schema(item) for item in value]

    return value


def _sanitize_schema_dict(sanitized: dict[object, object]) -> object:
    if sanitized.get("type") == "object" and "properties" in sanitized:
        sanitized["additionalProperties"] = False
    has_replacement, replacement = _nullable_schema_replacement(sanitized.get("anyOf"))
    if has_replacement:
        if not isinstance(replacement, dict):
            return replacement
        merged = {key: item for key, item in sanitized.items() if key not in {"anyOf", "default"}}
        return {**replacement, **merged}
    if sanitized.get("default") is None and sanitized.get("type") != "null":
        sanitized.pop("default", None)
    return sanitized


def _nullable_schema_replacement(any_of: object) -> tuple[bool, object]:
    if not isinstance(any_of, list):
        return False, None
    non_null_variants = [item for item in any_of if not _is_null_schema_variant(item)]
    has_null_variant = len(non_null_variants) != len(any_of)
    if has_null_variant and len(non_null_variants) == 1:
        return True, non_null_variants[0]
    return False, None


def _is_null_schema_variant(item: object) -> bool:
    return isinstance(item, dict) and item.get("type") == "null"


@cache
def _tool_input_validator(cls: type[ToolArgs]) -> Draft202012Validator:
    schema = t.cast(dict[str, object], _sanitize_tool_schema(cls.model_json_schema()))
    return Draft202012Validator(schema)


class ToolArgumentError(ValueError):
    """Safe, schema-derived argument guidance for the MCP boundary."""


def _missing_fields_detail(exc: SchemaValidationError, path: str) -> str:
    required, instance = exc.validator_value, exc.instance
    if not isinstance(required, list) or not isinstance(instance, dict):
        return f"{path}: missing required fields"
    missing = [name for name in required if isinstance(name, str) and name not in instance]
    return f"{path}: missing required field(s): {', '.join(missing)}"


def _forbidden_fields_detail(exc: SchemaValidationError, path: str) -> str:
    schema = exc.validator_value
    alternatives = schema.get("anyOf", [schema]) if isinstance(schema, dict) else []
    fields = [
        name
        for alternative in alternatives
        if isinstance(alternative, dict)
        for name in alternative.get("required", [])
        if isinstance(name, str) and isinstance(exc.instance, dict) and name in exc.instance
    ]
    return (
        f"{path}: remove fields not allowed in this combination: {', '.join(fields)}"
        if fields
        else (f"{path}: remove fields not allowed in this combination")
    )


def _schema_error_path(exc: SchemaValidationError) -> str:
    parts = list(exc.absolute_schema_path)
    fields = [name for part, name in itertools.pairwise(parts) if part == "properties" and isinstance(name, str)]
    return ".".join(fields) or "arguments"


def _schema_error_detail(exc: SchemaValidationError) -> str:
    path = _schema_error_path(exc)
    if exc.validator == "required":
        return _missing_fields_detail(exc, path)
    if exc.validator == "not":
        return _forbidden_fields_detail(exc, path)
    if exc.validator == "additionalProperties":
        return f"{path}: remove unsupported fields"
    if exc.context:
        details = list(dict.fromkeys(_schema_error_detail(child) for child in exc.context))
        return f"{path}: check the allowed combinations ({'; '.join(details)})"
    if exc.validator == "pattern":
        return f"{path} violates pattern; check the field schema"
    return f"{path}: invalid value; check the field schema"


def tool_args(tool: Tool, **kwargs: object) -> ToolArgs:
    """Validate the complete wire arguments before constructing handler arguments."""
    entry = TOOL_REGISTRY.get(tool.name)
    if entry is None:
        raise ValueError(f"Unknown tool: {tool.name}")
    try:
        _tool_input_validator(entry.cls).validate(kwargs)
    except SchemaValidationError as exc:
        raise ToolArgumentError(_schema_error_detail(exc)) from exc
    # JSON strict mode accepts schema-defined enum/date strings without scalar coercion.
    return _parse_tool_args(entry, kwargs)


def _parse_tool_args(entry: ToolRegistryEntry, kwargs: dict[str, object]) -> ToolArgs:
    try:
        return entry.cls.model_validate_json(json.dumps(kwargs), strict=True)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        for error in errors:
            cause = error.get("ctx", {}).get("error")
            if isinstance(cause, ToolArgumentError):
                raise cause from exc
        fields = [
            str(error["loc"][0])
            for error in errors
            if error["loc"] and error["loc"][0] in entry.cls.model_fields
        ]
        path = ", ".join(dict.fromkeys(fields)) or "arguments"
        raise ToolArgumentError(f"{path}: check the supplied fields and their allowed combinations") from exc


def verify_tool_registry() -> None:
    """Startup check: every registry entry has a valid exported name, runner, and telemetry decorator.

    Raises ``RuntimeError`` on mismatch — called at module load time in
    ``server.py`` without a catch, so failures crash the process immediately.

    The expected decorator stack is @tool_runner.register (outer) then @_track_tool_telemetry (inner).
    singledispatch sees the original type annotation via __wrapped__ on the telemetry wrapper.
    """
    name_pattern = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
    for name, entry in TOOL_REGISTRY.items():
        if not name_pattern.match(name):
            raise RuntimeError(f"Registry key {name!r} is not a valid snake_case tool name")
        if entry.exported_name != name:
            raise RuntimeError(f"Registry key {name!r} != exported name {entry.exported_name!r}")
        title_words = entry.title.split()
        if not _TOOL_TITLE_WORDS_MIN <= len(title_words) <= _TOOL_TITLE_WORDS_MAX:
            raise RuntimeError(f"Tool {name} title must be 1-3 words")
        cls = entry.cls
        dispatched = tool_runner.dispatch(cls)
        if dispatched is tool_runner:
            raise RuntimeError(f"No runner for {name}")
        if not hasattr(dispatched, "__wrapped__"):
            raise RuntimeError(f"Runner for {name} is missing __wrapped__ — ensure @_track_tool_telemetry is applied")
