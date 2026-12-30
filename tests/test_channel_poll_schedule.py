"""Silence backoff rules, independent of Telethon and the wall clock."""

from mcp_telegram.channel_poll_schedule import ChannelPollSchedule

DAY = 86400
NOW = 1_000 * DAY


def _minutes(schedule: ChannelPollSchedule, polls: int) -> list[int]:
    intervals: list[int] = []
    for _ in range(polls):
        schedule = schedule.after_empty_poll()
        intervals.append(schedule.interval_seconds(NOW) // 60)
    return intervals


def test_recent_or_unknown_activity_backs_off_to_an_hour() -> None:
    assert _minutes(ChannelPollSchedule(NOW - 30 * DAY + 1), 4) == [30, 60, 60, 60]
    assert _minutes(ChannelPollSchedule(), 4) == [30, 60, 60, 60]


def test_a_month_of_silence_backs_off_to_a_day() -> None:
    assert _minutes(ChannelPollSchedule(NOW - 30 * DAY), 8) == [30, 60, 120, 240, 480, 960, 1440, 1440]


def test_activity_restores_the_shortest_interval_and_ends_dormancy() -> None:
    dormant = ChannelPollSchedule(NOW - 60 * DAY, empty_polls=20)
    active = dormant.after_activity(NOW)
    assert active.interval_seconds(NOW) == 15 * 60
    assert _minutes(active, 3) == [30, 60, 60]
