from types import SimpleNamespace

from mcp_telegram.topics.contracts import is_topic_capable


def test_topic_capability_includes_forum_supergroups_and_private_bot_views() -> None:
    assert is_topic_capable(SimpleNamespace(forum=True))
    assert is_topic_capable(SimpleNamespace(bot=True, bot_forum_view=True))
    assert not is_topic_capable(SimpleNamespace(bot=True))
    assert not is_topic_capable(SimpleNamespace(bot_forum_view=True))
