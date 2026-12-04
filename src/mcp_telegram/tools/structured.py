"""Compatibility imports for the shared structured projection."""

from ..structured import (  # noqa: F401
    DIALOG_AVAILABILITY_OUTPUT_SCHEMA,
    FOLDER_SNAPSHOT_OUTPUT_SCHEMA,
    MEDIA_OUTPUT_SCHEMA,
    TELEGRAM_CONTENT_OUTPUT_SCHEMA,
    Attachment,
    DeliveryContentKind,
    NavigationDirection,
    NavigationMetadata,
    ResultCountSemantics,
    SerializedMessageContent,
    StructuredWarning,
    TelegramContent,
    TelegramContentKind,
    WarningSeverity,
    navigation_metadata,
    project_media_description,
    result_count_semantics,
    serialize_message_content,
    structured_warning,
    telegram_content,
)

WARNINGS_OUTPUT_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string"},
            "severity": {"type": "string"},
            "message": {"type": "string"},
            "action": {"type": "string"},
        },
        "required": ["kind", "severity", "message"],
        "additionalProperties": False,
    },
}

READ_STATE_OUTPUT_SCHEMA = {
    "type": ["object", "null"],
    "properties": {
        "dialog_type": {"type": ["string", "null"]},
        "state": {"type": ["object", "null"]},
        "header_lines": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["dialog_type", "state", "header_lines"],
    "additionalProperties": False,
}
