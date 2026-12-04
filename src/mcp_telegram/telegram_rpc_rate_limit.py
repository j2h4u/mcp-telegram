"""Shared validation of Telegram RPC rate limits."""

import math


def validate_rpc_rate_limit(max_calls_per_period: int, period_seconds: float) -> None:
    if isinstance(max_calls_per_period, bool) or not isinstance(max_calls_per_period, int) or max_calls_per_period < 1:
        raise ValueError("max_calls_per_period must be a positive integer")
    if (
        isinstance(period_seconds, bool)
        or not isinstance(period_seconds, (int, float))
        or not math.isfinite(period_seconds)
        or period_seconds <= 0
    ):
        raise ValueError("period_seconds must be a positive finite number")
