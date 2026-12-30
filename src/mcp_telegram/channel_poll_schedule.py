"""How long a channel may stay silent before its update difference is polled again."""

from __future__ import annotations

from dataclasses import dataclass, replace

# Telegram can stop pushing updates for a channel, so even a silent one is polled at least this often.
_BASE_INTERVAL_SECONDS = 15 * 60
_QUIET_CEILING_SECONDS = 3600
_DORMANT_CEILING_SECONDS = 86400
_DORMANT_AFTER_SECONDS = 30 * 86400


@dataclass(frozen=True, slots=True)
class ChannelPollSchedule:
    """Observed facts of one channel; the interval is always derived, never stored."""

    active_at: float | None = None
    empty_polls: int = 0

    def after_activity(self, now: float) -> ChannelPollSchedule:
        return ChannelPollSchedule(active_at=now)

    def after_empty_poll(self) -> ChannelPollSchedule:
        return replace(self, empty_polls=self.empty_polls + 1)

    def interval_seconds(self, now: float) -> int:
        # An unknown last message is not evidence of dormancy.
        dormant = self.active_at is not None and now - self.active_at >= _DORMANT_AFTER_SECONDS
        ceiling = _DORMANT_CEILING_SECONDS if dormant else _QUIET_CEILING_SECONDS
        return min(_BASE_INTERVAL_SECONDS << min(self.empty_polls, 8), ceiling)
