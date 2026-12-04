"""Private authenticated-session identity used by local fact receipts.

This module owns only the scope value, validation, and private serialization.
It is not a Telegram API identity and must never cross a public response or
telemetry boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

AUTH_SCOPE_VERSION: Final = 1


def validate_account_binding(account_id: int, current: int | None, *, owner: str) -> None:
    """Validate a worker's verified startup account without changing its state."""
    if type(account_id) is not int or account_id <= 0:
        raise ValueError("account_id must be a positive integer")
    if current not in (None, account_id):
        raise RuntimeError(f"{owner} account does not match verified startup identity")


@dataclass(frozen=True, slots=True)
class TelegramAuthScope:
    """Stable-in-process identity for one authenticated primary session."""

    version: int
    account_id: int
    dc_id: int
    auth_key_id: int

    def __post_init__(self) -> None:
        if self.version != AUTH_SCOPE_VERSION:
            raise ValueError("unsupported auth scope version")
        for value, name in (
            (self.account_id, "account_id"),
            (self.dc_id, "dc_id"),
            (self.auth_key_id, "auth_key_id"),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

    def as_private_mapping(self) -> dict[str, int]:
        """Return the bounded representation permitted inside v61 evidence."""
        return {
            "version": self.version,
            "account_id": self.account_id,
            "dc_id": self.dc_id,
            "auth_key_id": self.auth_key_id,
        }


__all__ = ["AUTH_SCOPE_VERSION", "TelegramAuthScope"]
