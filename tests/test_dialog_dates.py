from datetime import UTC, datetime

from telethon.tl import types  # type: ignore[import-untyped]

from mcp_telegram.telethon_dialog import DialogDates, extract_dialog_dates


def test_dates_distinguish_membership_creation_and_unknown() -> None:
    date = datetime(2020, 1, 1, tzinfo=UTC)
    timestamp = int(date.timestamp())
    channel = types.Channel(id=1, title="channel", photo=types.ChatPhotoEmpty(), date=date)
    assert extract_dialog_dates(channel) == DialogDates(joined_at=timestamp)
    channel.left = True
    assert extract_dialog_dates(channel) == DialogDates(created_at=timestamp)
    channel.min = True
    assert extract_dialog_dates(channel) == DialogDates()
    chat = types.Chat(id=2, title="chat", photo=types.ChatPhotoEmpty(), participants_count=1, date=date, version=1)
    assert extract_dialog_dates(chat) == DialogDates(created_at=timestamp)
    chat.date = datetime(1970, 1, 1, tzinfo=UTC)
    assert extract_dialog_dates(chat) == DialogDates()
    assert extract_dialog_dates(types.ChatForbidden(id=2, title="chat")) == DialogDates()
