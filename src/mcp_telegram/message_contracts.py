"""Neutral message persistence contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .media_fact import decode_media_fact, encode_media_payload

TOPIC_ATTRIBUTION_EXTRACTOR_VERSION = 2


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredMessage:
    """Row shape for INSERT OR REPLACE INTO messages.

    Field names are the single source of truth for column names and INSERT SQL.
    is_deleted is always 0 at insert time (hardcoded in INSERT_MESSAGE_SQL).
    """

    dialog_id: int
    message_id: int
    sent_at: int
    text: str | None
    sender_id: int | None
    sender_first_name: str | None
    reply_to_msg_id: int | None
    forum_topic_id: int | None
    edit_date: int | None
    grouped_id: int | None
    reply_to_peer_id: int | None
    out: int
    is_service: int
    post_author: str | None
    media_kind: str | None = None
    media_payload: str | None = None
    formatting_entities: str | None = None
    service_action: str | None = None
    rich_message: str | None = None
    formatting_text: str | None = None

    def __post_init__(self) -> None:
        """Reject non-canonical media pairs before they reach SQLite."""
        if self.media_kind is None and self.media_payload is None:
            return
        fact = decode_media_fact(self.media_kind, self.media_payload)
        if fact is None or encode_media_payload(fact) != self.media_payload:
            raise ValueError("media_kind/media_payload must be a canonical media fact pair")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReactionRecord:
    """One row in message_reactions."""

    dialog_id: int
    message_id: int
    emoji: str
    count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class EntityRecord:
    """One row in message_entities."""

    dialog_id: int
    message_id: int
    offset: int
    length: int
    type: str
    value: str | None


# Telegram names a forward's source only when its account is hidden; otherwise it sends an id.
FORWARD_SOURCE_NAME_SQL = (
    "COALESCE(mf.fwd_from_name, (SELECT e.name FROM entities e WHERE e.id = mf.fwd_from_peer_id), "
    "CAST(mf.fwd_from_peer_id AS TEXT))"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ForwardRecord:
    """One row in message_forwards."""

    dialog_id: int
    message_id: int
    fwd_from_peer_id: int | None
    fwd_from_name: str | None
    fwd_date: int | None
    fwd_channel_post: int | None


@dataclass
class ExtractedMessage:
    """Bundle of extracted rows for atomic multi-table insert."""

    message: StoredMessage
    reply_count: int
    observation_order: int | None = None
    media_observation_order: int | None = None
    body_observation_order: int | None = None
    private_media_kind: Literal["photo", "document"] | None = field(default=None, repr=False)
    private_media_id: int | None = field(default=None, repr=False)
    private_mime_type: str | None = field(default=None, repr=False)
    private_original_filename: str | None = field(default=None, repr=False)
    private_byte_size: int | None = field(default=None, repr=False)
    private_media_eligible: bool = True
    invalidate_image_source: bool = True
    reactions_observed: bool = True
    reactions: list[ReactionRecord] = field(default_factory=list)
    entities: list[EntityRecord] = field(default_factory=list)
    forward: ForwardRecord | None = None
    reaction_can_see_list: bool | None = None


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """One response message with its actual peer and original direction evidence."""

    bundle: ExtractedMessage
    outgoing: bool | None
