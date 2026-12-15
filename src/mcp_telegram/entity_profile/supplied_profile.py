"""Project supplied profile facts and summarize collection invalidation."""

from collections.abc import Mapping

from .contracts import SuppliedProfileUser


def summary_fingerprint(path: str, value: object) -> object:
    """Only configured membership/role summaries invalidate catalog acquisition."""
    if not isinstance(value, Mapping):
        return value
    if path in {"user.photo", "full_user.profile_photo", "full_user.personal_photo", "full_user.fallback_photo"}:
        return value.get("photo_id", value.get("id")), value.get("personal")
    if path == "user.stories_max_id":
        return value.get("max_id")
    if path == "full_user.saved_music":
        return value.get("id")
    return value


def authorized_legacy_user_fields(user: SuppliedProfileUser) -> dict[str, object]:
    """Apply the semantic authority mask to compatible legacy projection fields."""
    return {
        name: value
        for name, value in user.legacy_fields.items()
        if _legacy_authority(user, name) or (user.minimal and name != "name" and _positive_partial(value))
    }


def _positive_partial(value: object) -> bool:
    return value is not None and value is not False and value not in ("", [], {})


def _legacy_authority(user: SuppliedProfileUser, name: str) -> bool:
    if name == "name":
        return all(
            path in user.coverage and user.coverage[path].authoritative
            for path in ("user.first_name", "user.last_name")
        )
    alias = {"current_photo": "photo", "extra_usernames": "usernames", "emoji_status_id": "emoji_status"}.get(
        name, name
    )
    for prefix in ("user.", "full_user."):
        evidence = user.coverage.get(prefix + alias)
        if evidence is not None:
            if evidence.authoritative:
                return True
            component = {"current_photo": "photo_id", "emoji_status_id": "document_id"}.get(name)
            leaf = user.coverage.get(prefix + alias + "." + component) if component else None
            return leaf is not None and leaf.authoritative
    return False
