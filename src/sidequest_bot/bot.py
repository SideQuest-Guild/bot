"""Bot class: wiring for the API client, config cache, plugins, and slash-command errors.

Anyone can add this bot to their server, but almost every feature is only for the SideQuest server. So a feature runs
there alone unless it says otherwise: ``guilds`` lists only home servers, events from other servers are dropped, and
commands are published only at home unless marked with ``extras=ANY_SERVER``.
"""

import logging
import pkgutil
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from sidequest_bot import plugins
from sidequest_bot.api_client import APIError, SideQuestAPI
from sidequest_bot.config_cache import GuildConfigCache
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sidequest_common.settings import APISettings, DiscordSettings

logger = logging.getLogger(__name__)

ANY_SERVER: dict[Any, Any] = {"any_server": True}
"""``extras`` for a command that every server with the bot gets, not only SideQuest's."""
HOME_ONLY_MESSAGE = "That command only works in the SideQuest server."


def event_guild_id(args: Iterable[object]) -> int | None:
    """The server a gateway event happened in, from its arguments. ``None`` for DMs and events without a server."""
    for arg in args:
        if isinstance(arg, discord.Guild):
            return arg.id
        guild = getattr(arg, "guild", None)
        if guild is not None:
            return guild.id
        guild_id = getattr(arg, "guild_id", None)
        if guild_id is not None:
            return guild_id
    return None


def build_intents() -> discord.Intents:
    """Default intents plus the privileged ones the plugins need.

    ``members``: welcome, auto-role, member logs. ``message_content``: automod filters and logging message text.
    Both must also be enabled for the application in the Discord Developer Portal.
    """
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    return intents


class SideQuestBot(commands.Bot):
    """Slash-command bot. ``api`` and ``configs`` are shared by every plugin."""

    def __init__(self, *, api: SideQuestAPI, home_guild_ids: Iterable[int]) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,  # slash-only; prefix commands are unused
            intents=build_intents(),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
            tree_cls=SideQuestTree,
        )
        self.api = api
        self.configs = GuildConfigCache(api)
        self.home_guild_ids = frozenset(home_guild_ids)

    @property
    def guilds(self) -> Sequence[discord.Guild]:
        """The home servers only, so a loop over ``bot.guilds`` never touches someone else's. See ``all_guilds``."""
        return [guild for guild in super().guilds if guild.id in self.home_guild_ids]

    @property
    def all_guilds(self) -> Sequence[discord.Guild]:
        """Every server the bot is in. Only for features those servers' admins turn on."""
        return super().guilds

    def is_home(self, guild_id: int) -> bool:
        """Whether ``guild_id`` is a server that gets every feature."""
        return guild_id in self.home_guild_ids

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        """Drop events from servers that aren't home, so listeners never act there."""
        guild_id = event_guild_id(args)
        if guild_id is not None and not self.is_home(guild_id):
            return
        super().dispatch(event_name, *args, **kwargs)

    async def setup_hook(self) -> None:
        """Load every plugin module, then sync slash commands."""
        for module in pkgutil.iter_modules(plugins.__path__, prefix=f"{plugins.__name__}."):
            await self.load_extension(module.name)
            logger.info("Loaded plugin %s", module.name)
        await self.publish_commands()

    async def publish_commands(self) -> None:
        """Give home servers every command, other servers only the ``ANY_SERVER`` ones, and DMs the lookups."""
        home_only = [command for command in self.tree.get_commands() if not command.extras.get("any_server")]
        for guild_id in self.home_guild_ids:
            guild = discord.Object(id=guild_id)
            for command in home_only:
                self.tree.add_command(command, guild=guild)
            try:
                synced = await self.tree.sync(guild=guild)
            except discord.Forbidden:
                logger.warning("Couldn't publish commands in server %s; is the bot in it?", guild_id)
                continue
            logger.info("Published %d commands in server %s", len(synced), guild_id)
        for command in home_only:
            if isinstance(command, app_commands.ContextMenu):
                self.tree.remove_command(command.name, type=command.type)
            elif command.guild_only:
                self.tree.remove_command(command.name)
            else:
                # After the home sync: Discord only takes contexts on commands that aren't tied to a server.
                command.allowed_contexts = app_commands.AppCommandContext(guild=False, dm_channel=True)
        synced = await self.tree.sync()
        logger.info("Published %d commands for DMs and every server", len(synced))

    async def close(self) -> None:
        """Close the API client along with the gateway connection."""
        await super().close()
        await self.api.aclose()

    async def on_ready(self) -> None:
        """Log the identity we connected as."""
        logger.info(
            "Connected as %s (%s) to %d guild(s), %d of them home",
            self.user,
            getattr(self.user, "id", "?"),
            len(self.all_guilds),
            len(self.guilds),
        )

    async def on_message(self, message: discord.Message, /) -> None:
        """Do nothing: commands are slash-only, and parsing a mention as a prefix command logs CommandNotFound.

        Cog ``on_message`` listeners still run.
        """

    async def send_log(self, guild: discord.Guild, embed: discord.Embed) -> discord.Message | None:
        """Post ``embed`` to the guild's configured log channel. No-op if unset, missing, or not writable."""
        config = await self.configs.get(guild.id)
        if config.log_channel_id is None:
            return None
        channel = guild.get_channel(config.log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        try:
            return await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Could not post to log channel %s in guild %s", channel.id, guild.id, exc_info=True)
            return None


class SideQuestTree(app_commands.CommandTree[SideQuestBot]):
    """Command tree that tells users what went wrong (ephemerally) instead of failing silently."""

    async def interaction_check(self, interaction: discord.Interaction[SideQuestBot], /) -> bool:
        """Refuse home-only commands elsewhere, such as ones Discord still lists from before they were limited."""
        if interaction.guild_id is None or interaction.client.is_home(interaction.guild_id):
            return True
        command = interaction.command
        root = command.root_parent or command if isinstance(command, app_commands.Command) else command
        if root is not None and root.extras.get("any_server"):
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message(HOME_ONLY_MESSAGE, ephemeral=True)
        return False

    async def on_error(  # ty: ignore[invalid-method-override]  # discord.py also binds on_error as an attribute
        self, interaction: discord.Interaction[SideQuestBot], error: app_commands.AppCommandError, /
    ) -> None:
        """Map known failures to a friendly message; log everything unexpected."""
        original = error.original if isinstance(error, app_commands.CommandInvokeError) else error
        command_name = interaction.command.name if interaction.command else "?"
        # CommandOnCooldown and MissingPermissions subclass CheckFailure, so they go first.
        if isinstance(original, app_commands.CommandOnCooldown):
            message = f"Slow down! Try again in {original.retry_after:.0f}s."
        elif isinstance(original, app_commands.MissingPermissions | app_commands.BotMissingPermissions):
            message = str(original)
        elif isinstance(original, app_commands.CheckFailure):
            message = "You can't use this command here."
        elif isinstance(original, discord.Forbidden):
            message = "I don't have permission to do that. Check my role's position and permissions."
        elif isinstance(original, APIError):
            logger.warning("API error in /%s: %s", command_name, original)
            message = f"The guild records rejected that: {original.detail}"
        else:
            logger.error("Unhandled error in /%s", command_name, exc_info=error)
            message = "Something went wrong running that command."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


def create_bot(discord_settings: DiscordSettings, api_settings: APISettings) -> SideQuestBot:
    """Bot wired to the API described by ``api_settings``."""
    api = SideQuestAPI(api_settings.URL, api_settings.KEY.get_secret_value())
    home = {WebSettings().GUILD_ID}
    if discord_settings.GUILD_ID is not None:
        home.add(discord_settings.GUILD_ID)
    return SideQuestBot(api=api, home_guild_ids=home)
