"""Someone else's server with the bot in it must get nothing that is meant for SideQuest."""

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from sidequest_bot.bot import ANY_SERVER, HOME_ONLY_MESSAGE, SideQuestBot

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

HOME = 1
ELSEWHERE = 2

pytestmark = pytest.mark.filterwarnings("ignore:'asyncio.iscoroutinefunction':DeprecationWarning")
"""discord.py still calls it while building a real bot."""


def _server(guild_id: int) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    return guild


@pytest.fixture
async def bot() -> AsyncIterator[SideQuestBot]:
    bot = SideQuestBot(api=AsyncMock(), home_guild_ids=[HOME])
    await bot._async_setup_hook()
    bot._connection._guilds = {HOME: _server(HOME), ELSEWHERE: _server(ELSEWHERE)}
    yield bot
    await bot.close()


async def test_background_jobs_only_see_the_home_server(bot: SideQuestBot) -> None:
    assert [guild.id for guild in bot.guilds] == [HOME]
    assert [guild.id for guild in bot.all_guilds] == [HOME, ELSEWHERE]


@pytest.mark.parametrize(
    ("event", "make_args"),
    [
        ("message", lambda guild: [SimpleNamespace(guild=guild)]),
        ("member_join", lambda guild: [SimpleNamespace(guild=guild)]),
        ("member_update", lambda guild: [SimpleNamespace(guild=guild), SimpleNamespace(guild=guild)]),
        ("voice_state_update", lambda guild: [SimpleNamespace(guild=guild), object(), object()]),
        ("raw_message_delete", lambda guild: [SimpleNamespace(guild_id=guild.id)]),
        ("scheduled_event_create", lambda guild: [SimpleNamespace(guild=None, guild_id=guild.id)]),
        ("guild_join", lambda guild: [guild]),
    ],
)
async def test_listeners_never_hear_about_other_servers(bot: SideQuestBot, event: str, make_args: Any) -> None:
    heard: list[tuple[Any, ...]] = []

    async def listener(*args: Any) -> None:
        heard.append(args)

    bot.add_listener(listener, f"on_{event}")
    bot.dispatch(event, *make_args(_server(ELSEWHERE)))
    await asyncio.sleep(0)
    assert heard == []

    bot.dispatch(event, *make_args(_server(HOME)))
    await asyncio.sleep(0)
    assert len(heard) == 1


async def test_direct_messages_still_arrive(bot: SideQuestBot) -> None:
    heard = AsyncMock()

    async def listener(message: Any) -> None:
        await heard(message)

    bot.add_listener(listener, "on_message")
    bot.dispatch("message", SimpleNamespace(guild=None))
    await asyncio.sleep(0)
    heard.assert_awaited_once()


IN_A_SERVER, IN_A_DM = 0, 1
"""Discord's interaction context types."""


def _add_commands(bot: SideQuestBot) -> None:
    @app_commands.command(name="ban", description="Home only.")
    @app_commands.guild_only()
    async def ban(interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="item", description="A lookup people also use in DMs.")
    async def item(interaction: discord.Interaction) -> None: ...

    @app_commands.command(name="signup", description="For every server.", extras=ANY_SERVER)
    @app_commands.guild_only()
    async def signup(interaction: discord.Interaction) -> None: ...

    @app_commands.context_menu(name="Report message")
    async def report(interaction: discord.Interaction, message: discord.Message) -> None: ...

    for command in (ban, item, signup, report):
        bot.tree.add_command(command)


async def test_other_servers_are_only_offered_commands_meant_for_them(
    bot: SideQuestBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_commands(bot)
    published: dict[int | None, dict[str, dict[str, Any]]] = {}

    async def sync(*, guild: discord.abc.Snowflake | None = None) -> list[Any]:
        payloads = [command.to_dict(bot.tree) for command in bot.tree.get_commands(guild=guild)]
        published[guild.id if guild else None] = {payload["name"]: payload for payload in payloads}
        return []

    monkeypatch.setattr(bot.tree, "sync", sync)
    await bot.publish_commands()

    assert set(published[HOME]) == {"ban", "item", "Report message"}
    assert published[HOME]["item"].get("contexts") != [IN_A_DM], "lookups must keep working in the home server"
    assert set(published[None]) == {"item", "signup"}
    assert published[None]["item"]["contexts"] == [IN_A_DM]
    assert published[None]["signup"]["contexts"] == [IN_A_SERVER]


@pytest.mark.parametrize(
    ("guild_id", "name", "allowed"),
    [(HOME, "ban", True), (None, "item", True), (ELSEWHERE, "ban", False), (ELSEWHERE, "signup", True)],
)
async def test_home_only_commands_are_refused_elsewhere(
    bot: SideQuestBot, guild_id: int | None, name: str, *, allowed: bool
) -> None:
    _add_commands(bot)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild_id = guild_id
    interaction.command = bot.tree.get_command(name)
    interaction.type = discord.InteractionType.application_command
    interaction.response.send_message = AsyncMock()

    assert await bot.tree.interaction_check(interaction) is allowed
    if allowed:
        interaction.response.send_message.assert_not_awaited()
    else:
        interaction.response.send_message.assert_awaited_once_with(HOME_ONLY_MESSAGE, ephemeral=True)
