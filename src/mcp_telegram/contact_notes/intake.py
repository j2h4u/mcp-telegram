"""Synchronous fences for contact note writes awaiting physical admission."""

from typing import cast

from mcp_telegram.peer_intake_fence import PeerIntakeFence

_fence = PeerIntakeFence()
track_contact_note = _fence.track
is_current = _fence.is_current
invalidate_contact_note = _fence.invalidate
intake_marker = _fence.intake_marker
current_note_marker = _fence.current_marker


def capture_contact_note_intake(updates: list[object]) -> None:
    with _fence.lock:
        _fence.scope_generation += sum(type(update).__name__ == "UpdateContactsReset" for update in updates)
        _fence.capture_peers(updates)


def invalidate_contact_note_scope() -> None:
    with _fence.lock:
        _fence.scope_generation += 1


def note_semantic_fingerprint(note: object) -> str:
    """Fingerprint the plain native replacement without capabilities."""
    from telethon.tl import types

    if not isinstance(note, types.TextWithEntities) or note.entities:
        raise ValueError("contact note mutation must be plain text")
    return plain_note_fingerprint(note.text)


def plain_note_fingerprint(text: str) -> str:
    """Fingerprint the same capability-free semantic representation sent to Telegram."""
    import hashlib
    import json

    encoded = json.dumps([text, []], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def validate_note_wire_request(binding: object, request: object) -> bool:
    """Bind the admitted native request to its intended peer and note body."""
    from telethon.tl import types
    from telethon.tl.functions.contacts import UpdateContactNoteRequest

    from mcp_telegram.native_write_fence import NativeWriteReceiptBinding

    if not isinstance(binding, NativeWriteReceiptBinding) or binding.domain != "contact_note":
        return False
    if not isinstance(request, UpdateContactNoteRequest):
        return False
    peer = cast(object, request.id)
    if not isinstance(peer, types.InputUser):
        return False
    if peer.user_id != binding.target or not isinstance(request.note, types.TextWithEntities):
        return False
    return _note_body_matches(binding.action, binding.semantic_fingerprint, request.note)


def _note_body_matches(action: str, fingerprint: str, note: object) -> bool:
    from telethon.tl import types

    if not isinstance(note, types.TextWithEntities) or note.entities or action not in {"create", "update", "clear"}:
        return False
    if (action == "clear" and (note.text or note.entities)) or (action != "clear" and not note.text):
        return False
    return note_semantic_fingerprint(note) == fingerprint
