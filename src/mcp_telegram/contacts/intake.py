"""Synchronous fences for contact writes awaiting physical admission."""

from mcp_telegram.peer_intake_fence import PeerIntakeFence

_fence = PeerIntakeFence()
_catalogue_generation = 0
track_contact = _fence.track
is_current = _fence.is_current
invalidate_contact = _fence.invalidate
intake_marker = _fence.intake_marker
current_contact_marker = _fence.current_marker


def capture_contact_intake(updates: list[object]) -> None:
    global _catalogue_generation
    with _fence.lock:
        if any(type(update).__name__ == "UpdateContactsReset" for update in updates):
            _fence.scope_generation += 1
        if any(
            type(update).__name__ in {"UpdateUser", "UpdateUserName", "UpdateUserPhone", "UpdateContactsReset"}
            for update in updates
        ):
            _catalogue_generation += 1
        _fence.capture_peers(updates)


def invalidate_contact_scope() -> None:
    global _catalogue_generation
    with _fence.lock:
        _fence.scope_generation += 1
        _catalogue_generation += 1


def catalogue_marker() -> int:
    with _fence.lock:
        return _catalogue_generation
