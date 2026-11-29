"""Unit tests for the pinned moderation cases guide in #moderator-only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sidequest_bot.lib.embeds import make_embed
from sidequest_bot.plugins import moderator_guide
from sidequest_bot.plugins.moderator_guide import GUIDE_TITLE, HISTORY_LIMIT, ModeratorGuideCog
from sidequest_common.settings import WebSettings
from tests import fakes
from tests.fakes import named, sidequest_server


def _make_cog(guild: object, *, log_channel_id: int | None) -> ModeratorGuideCog:
    cog = ModeratorGuideCog.__new__(ModeratorGuideCog)
    configs = AsyncMock()
    configs.get.return_value = SimpleNamespace(log_channel_id=log_channel_id)
    cog.bot = SimpleNamespace(
        configs=configs,
        user=SimpleNamespace(id=fakes.BOT_USER_ID),
        get_guild=lambda gid: guild if gid == guild.id else None,
    )
    return cog


@pytest.fixture
def guild(monkeypatch: pytest.MonkeyPatch) -> object:
    server = sidequest_server()
    settings = WebSettings(_env_file=None, GUILD_ID=server.id, BASE_URL="https://example.test/")
    monkeypatch.setattr(moderator_guide, "_web_settings", lambda: settings)
    return server


def _guides(channel: object) -> list[object]:
    return [m for m in channel.messages if m.embeds and m.embeds[0].title == GUIDE_TITLE]


class TestSyncLoop:
    async def test_posts_and_pins_the_guide_naming_the_log_channel(self, guild: object) -> None:
        log = named(guild.channels, "guild-log")
        cog = _make_cog(guild, log_channel_id=log.id)

        await cog._sync_loop.coro(cog)

        (guide,) = _guides(named(guild.channels, "moderator-only"))
        assert guide.pinned
        fields = {field.name: field.value for field in guide.embeds[0].fields}
        assert log.mention in fields["What happens when you act"]
        assert "https://example.test/officers/#moderation" in fields["Reviewing cases"]

    async def test_unchanged_guide_is_neither_edited_nor_reposted(self, guild: object) -> None:
        cog = _make_cog(guild, log_channel_id=named(guild.channels, "guild-log").id)
        await cog._sync_loop.coro(cog)
        channel = named(guild.channels, "moderator-only")
        channel.send.reset_mock()

        await cog._sync_loop.coro(cog)

        channel.send.assert_not_called()
        _guides(channel)[0].edit.assert_not_called()

    async def test_moved_log_channel_edits_the_guide_in_place_and_leaves_case_logs_alone(self, guild: object) -> None:
        channel = named(guild.channels, "moderator-only")
        cog = _make_cog(guild, log_channel_id=named(guild.channels, "guild-log").id)
        await cog._sync_loop.coro(cog)
        case_log = await channel.send(embed=make_embed("Case #1 | Warn", timestamp=False))
        cog.bot.configs.get.return_value = SimpleNamespace(log_channel_id=channel.id)

        await cog._sync_loop.coro(cog)

        (guide,) = _guides(channel)
        guide.edit.assert_awaited_once()
        what_happens = next(f.value for f in guide.embeds[0].fields if f.name == "What happens when you act")
        assert channel.mention in what_happens
        case_log.edit.assert_not_called()
        assert case_log in channel.messages

    async def test_pinned_guide_buried_under_traffic_is_not_reposted(self, guild: object) -> None:
        channel = named(guild.channels, "moderator-only")
        cog = _make_cog(guild, log_channel_id=None)
        await cog._sync_loop.coro(cog)
        for _ in range(HISTORY_LIMIT):
            await channel.send("automod alert")

        await cog._sync_loop.coro(cog)

        assert len(_guides(channel)) == 1
