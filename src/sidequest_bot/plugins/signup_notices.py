"""New-signup officer notices: an embed with Approve / Keep as guest / More info buttons for every first sign-in.

Every 60 s, for each guild with ``signup_notice_channel_id`` configured: pull members with no notice posted yet
(``GET /api/guilds/{guild_id}/signup-notices``), post one embed per member with a persistent **Approve** button
(``sq:sn:approve:<member_id>``) and a **More info** link button to the member's detail on the Officers page, then
ack each post so it isn't posted again. A candidate already ``confirmed_from_roster`` (one of their Battle.net
characters was already in the in-game guild when they signed in) posts with its Approve button disabled and its
status saying so, instead of "Guest". Also pulls posted notices that were confirmed since (e.g. on the site, or
automatically from the roster) and edits their message to say so, so officers reading the channel never see a
stale "Guest" notice for someone already on the roster. Clicking Approve re-checks the clicker holds a
``WEB_OFFICER_ROLE_IDS`` role, then confirms the notice's member (by site member id) through the same roster-
confirmation the GM console uses, with the clicker's Discord id as the acting officer, and edits the message in place.
**Keep as guest** (``sq:sn:guest:<member_id>``) only settles the notice: it says so and who decided. Approve stays, for
when they join the guild.
"""

import logging
import re
from functools import lru_cache
from typing import Any, Final, Self

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.embeds import Colors, make_embed
from sidequest_common.schemas import (
    ConfirmByDiscordRequest,
    GuildConfigUpdate,
    SignupNoticeAck,
    SignupNoticeCandidate,
    SignupNoticeResolution,
)
from sidequest_common.settings import WebSettings

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 60

CUSTOM_ID_RE: Final = re.compile(r"^sq:sn:approve:(?P<member_id>\d+)$")
GUEST_CUSTOM_ID_RE: Final = re.compile(r"^sq:sn:guest:(?P<member_id>\d+)$")
OPEN_NOTICE_HISTORY = 100
"""How many of the channel's latest messages are checked at startup for open notices without **Keep as guest**."""

STATUS_FIELD_NAME = "Status"
CHARACTERS_FIELD_NAME = "Characters"
FIELD_VALUE_MAX = 1024  # Discord's embed field value limit
GUEST_STATUS_TEXT = "Guest until an officer approves."
CONFIRMED_FROM_ROSTER_TEXT = "Confirmed automatically from the Battle.net guild roster."


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: ``BASE_URL`` and ``OFFICER_ROLE_IDS``."""
    return WebSettings()


def build_custom_id(member_id: int) -> str:
    """The ``custom_id`` for one member's Approve button."""
    return f"sq:sn:approve:{member_id}"


def build_guest_custom_id(member_id: int) -> str:
    """The ``custom_id`` for one member's Keep as guest button."""
    return f"sq:sn:guest:{member_id}"


def parse_custom_id(custom_id: str) -> int | None:
    """The member id encoded in ``custom_id``, or ``None`` if it doesn't match our template."""
    match = CUSTOM_ID_RE.match(custom_id)
    if match is None:
        return None
    return int(match["member_id"])


def avatar_url(discord_id: int, avatar_hash: str | None) -> str:
    """Discord CDN avatar URL; falls back to Discord's default avatar if the member has none set."""
    if avatar_hash:
        ext = "gif" if avatar_hash.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{discord_id}/{avatar_hash}.{ext}"
    index = (discord_id >> 22) % 6
    return f"https://cdn.discordapp.com/embed/avatars/{index}.png"


def more_info_url(base_url: str, member_id: int) -> str:
    """Deep link to this member's detail on the Officers page's Members tab."""
    return f"{base_url.rstrip('/')}/officers/#members?member={member_id}"


def holds_any_role(role_ids: set[int], allowed_role_ids: list[int]) -> bool:
    """Whether a Discord member holding ``role_ids`` holds any of ``allowed_role_ids``."""
    return bool(set(allowed_role_ids) & role_ids)


def characters_text(characters: list[str]) -> str:
    """The Characters field: the one they joined the guild on first, then their other roster characters."""
    text = ", ".join(characters)
    return text if len(text) <= FIELD_VALUE_MAX else text[: FIELD_VALUE_MAX - 1] + "…"


def build_notice_embed(candidate: SignupNoticeCandidate) -> discord.Embed:
    """The notice embed for one new sign-in.

    Name, avatar, BattleTag if linked, their guild characters if the roster knows any, and a Guest/confirmed status.
    """
    embed = make_embed(
        "New signature in the Ledger",
        f"{candidate.display_name} (@{candidate.username})",
        color=Colors.SITE_GOLD,
    )
    embed.set_thumbnail(url=avatar_url(int(candidate.discord_id), candidate.avatar_hash))
    if candidate.battletag:
        embed.add_field(name="BattleTag", value=candidate.battletag, inline=True)
    if candidate.guild_characters:
        embed.add_field(name=CHARACTERS_FIELD_NAME, value=characters_text(candidate.guild_characters), inline=False)
    status = CONFIRMED_FROM_ROSTER_TEXT if candidate.confirmed_from_roster else GUEST_STATUS_TEXT
    embed.add_field(name=STATUS_FIELD_NAME, value=status, inline=False)
    return embed


def apply_approval_status(embed: discord.Embed, status_text: str, characters: list[str] | None = None) -> discord.Embed:
    """Replace ``embed``'s Status field with ``status_text`` in place (appends one if somehow missing).

    With ``characters``, also sets its Characters field (added before Status if the notice was posted without one).
    """
    if characters:
        value = characters_text(characters)
        index = next((i for i, f in enumerate(embed.fields) if f.name == CHARACTERS_FIELD_NAME), None)
        if index is not None:
            embed.set_field_at(index, name=CHARACTERS_FIELD_NAME, value=value, inline=False)
        else:
            status_at = next((i for i, f in enumerate(embed.fields) if f.name == STATUS_FIELD_NAME), len(embed.fields))
            embed.insert_field_at(status_at, name=CHARACTERS_FIELD_NAME, value=value, inline=False)
    for index, field in enumerate(embed.fields):
        if field.name == STATUS_FIELD_NAME:
            embed.set_field_at(index, name=STATUS_FIELD_NAME, value=status_text, inline=False)
            return embed
    embed.add_field(name=STATUS_FIELD_NAME, value=status_text, inline=False)
    return embed


def open_notice_member_id(message: discord.Message) -> int | None:
    """The member of a notice posted before **Keep as guest** existed and still waiting on an officer, else ``None``."""
    buttons = {
        child.custom_id: child
        for row in message.components
        if isinstance(row, discord.ActionRow)
        for child in row.children
        if isinstance(child, discord.Button) and child.custom_id is not None
    }
    for custom_id, button in buttons.items():
        member_id = parse_custom_id(custom_id)
        if member_id is not None and not button.disabled and build_guest_custom_id(member_id) not in buttons:
            return member_id
    return None


def build_notice_view(
    member_id: int, more_info_link: str, *, approved: bool = False, guest: bool = False
) -> discord.ui.View:
    """Approve and Keep as guest, plus a link button to the member's detail on the Officers page.

    Once ``approved``, Approve is disabled and there's no guest to keep. Once kept as a ``guest``, only that is done.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(SignupApproveButton(member_id, disabled=approved))
    if not approved:
        view.add_item(SignupGuestButton(member_id, disabled=guest))
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="More info", url=more_info_link))
    return view


class SignupApproveButton(discord.ui.DynamicItem[discord.ui.Button], template=CUSTOM_ID_RE):
    """Persistent Approve button; survives bot restarts like ``role_menus.RoleMenuButton``."""

    def __init__(self, member_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="Approve",
                custom_id=build_custom_id(member_id),
                disabled=disabled,
            )
        )
        self.member_id = member_id

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["member_id"]), disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Re-check the clicker is an officer, confirm the member on the roster, then edit the message in place."""
        await interaction.response.defer(ephemeral=True, thinking=False)
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        if not holds_any_role({role.id for role in interaction.user.roles}, _web_settings().OFFICER_ROLE_IDS):
            await interaction.followup.send("Only officers can approve.", ephemeral=True)
            return
        bot = interaction.client
        request = ConfirmByDiscordRequest(
            actor_discord_id=str(interaction.user.id), actor_name=interaction.user.display_name
        )
        try:
            await bot.api.confirm_roster_from_notice(guild.id, self.member_id, request)
        except NotFoundError:
            await interaction.followup.send("That signup record no longer exists.", ephemeral=True)
            return
        except APIError:
            logger.warning("Failed to confirm roster for member %s via signup notice", self.member_id, exc_info=True)
            await interaction.followup.send("Couldn't reach the guild records; try again shortly.", ephemeral=True)
            return
        await self._mark_message_approved(bot, guild, interaction.message, f"Approved by {interaction.user.mention}")
        await interaction.followup.send("Approved.", ephemeral=True)

    async def _mark_message_approved(
        self, bot: SideQuestBot, guild: discord.Guild, message: discord.Message | None, status_text: str
    ) -> None:
        if message is None or not message.embeds:
            return
        updated_embed = apply_approval_status(message.embeds[0], status_text)
        view = build_notice_view(self.member_id, more_info_url(_web_settings().BASE_URL, self.member_id), approved=True)
        try:
            await message.edit(embed=updated_embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Failed to edit signup notice message for member %s", self.member_id, exc_info=True)
            return
        try:
            await bot.api.ack_signup_notice(
                guild.id, self.member_id, SignupNoticeAck(channel_id=message.channel.id, message_id=message.id)
            )
        except APIError:
            logger.warning("Failed to ack signup notice for member %s", self.member_id, exc_info=True)


class SignupGuestButton(discord.ui.DynamicItem[discord.ui.Button], template=GUEST_CUSTOM_ID_RE):
    """Persistent Keep as guest button. A guest already has their access, so this only settles the notice."""

    def __init__(self, member_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Keep as guest",
                custom_id=build_guest_custom_id(member_id),
                disabled=disabled,
            )
        )
        self.member_id = member_id

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["member_id"]), disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Re-check the clicker is an officer, then mark the notice in place."""
        clicker, message = interaction.user, interaction.message
        if not isinstance(clicker, discord.Member) or message is None or not message.embeds:
            return
        if not holds_any_role({role.id for role in clicker.roles}, _web_settings().OFFICER_ROLE_IDS):
            await interaction.response.send_message("Only officers can do that.", ephemeral=True)
            return
        embed = apply_approval_status(
            message.embeds[0], f"Staying as a guest, says {clicker.mention}. Approve them if they join the guild."
        )
        view = build_notice_view(self.member_id, more_info_url(_web_settings().BASE_URL, self.member_id), guest=True)
        await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())


class SignupNoticesCog(commands.Cog):
    """Periodic signup-notice poll plus the ``/signups channel`` admin command."""

    signups_group = app_commands.Group(
        name="signups",
        description="Configure where new-signup notices post for officers to approve.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._not_site_guild_ids: set[int] = set()
        self._refreshed_channel_ids: set[int] = set()
        self._poll_loop.start()

    async def cog_unload(self) -> None:
        """Stop the poll loop when the cog is unloaded."""
        self._poll_loop.cancel()

    @tasks.loop(seconds=POLL_INTERVAL_SECONDS)
    async def _poll_loop(self) -> None:
        for guild in list(self.bot.guilds):
            if guild.id in self._not_site_guild_ids:
                continue
            try:
                await self._poll_guild(guild)
            except NotFoundError:
                logger.info("Guild %s is not the site guild; no longer polling signup notices there", guild.id)
                self._not_site_guild_ids.add(guild.id)
            except APIError:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Signup notice poll failed for guild %s", guild.id, exc_info=True)

    @_poll_loop.before_loop
    async def _before_poll_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _poll_guild(self, guild: discord.Guild) -> None:
        config = await self.bot.configs.get(guild.id)
        if config.signup_notice_channel_id is None:
            return
        channel = guild.get_channel(config.signup_notice_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        if channel.id not in self._refreshed_channel_ids:
            await self._add_guest_buttons(channel)
        page = await self.bot.api.list_signup_notices(guild.id)
        for candidate in page.pending:
            await self._post_notice(guild, channel, candidate)
        for resolution in page.resolved:
            await self._resolve_notice(guild, channel, resolution)

    async def _add_guest_buttons(self, channel: discord.TextChannel) -> None:
        """Give open notices from before **Keep as guest** the button. Once per start."""
        me = self.bot.user
        try:
            async for message in channel.history(limit=OPEN_NOTICE_HISTORY):
                if me is None or message.author.id != me.id or (member_id := open_notice_member_id(message)) is None:
                    continue
                await message.edit(
                    view=build_notice_view(member_id, more_info_url(_web_settings().BASE_URL, member_id))
                )
        except discord.HTTPException:
            logger.warning("Failed to update open signup notices in channel %s", channel.id, exc_info=True)
            return
        self._refreshed_channel_ids.add(channel.id)

    async def _post_notice(
        self, guild: discord.Guild, channel: discord.TextChannel, candidate: SignupNoticeCandidate
    ) -> None:
        embed = build_notice_embed(candidate)
        view = build_notice_view(
            candidate.member_id,
            more_info_url(_web_settings().BASE_URL, candidate.member_id),
            approved=candidate.confirmed_from_roster,
        )
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.HTTPException:
            logger.warning(
                "Failed to post signup notice for member %s in guild %s", candidate.member_id, guild.id, exc_info=True
            )
            return
        try:
            await self.bot.api.ack_signup_notice(
                guild.id, candidate.member_id, SignupNoticeAck(channel_id=message.channel.id, message_id=message.id)
            )
        except APIError:
            logger.warning("Failed to ack signup notice for member %s", candidate.member_id, exc_info=True)

    async def _resolve_notice(
        self, guild: discord.Guild, channel: discord.TextChannel, resolution: SignupNoticeResolution
    ) -> None:
        try:
            message = await channel.fetch_message(int(resolution.message_id))
        except discord.HTTPException:
            logger.warning("Failed to fetch signup notice message for member %s", resolution.member_id, exc_info=True)
            return
        if not message.embeds:
            return
        who = resolution.confirmed_by or "an officer"
        status_text = (
            CONFIRMED_FROM_ROSTER_TEXT if resolution.confirmed_from_roster else f"Approved on the site by {who}"
        )
        updated_embed = apply_approval_status(message.embeds[0], status_text, resolution.guild_characters)
        view = build_notice_view(
            resolution.member_id, more_info_url(_web_settings().BASE_URL, resolution.member_id), approved=True
        )
        try:
            await message.edit(embed=updated_embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Failed to edit signup notice message for member %s", resolution.member_id, exc_info=True)
            return
        try:
            await self.bot.api.ack_signup_notice(
                guild.id,
                resolution.member_id,
                SignupNoticeAck(channel_id=int(resolution.channel_id), message_id=int(resolution.message_id)),
            )
        except APIError:
            logger.warning("Failed to ack resolved signup notice for member %s", resolution.member_id, exc_info=True)

    @signups_group.command(name="channel", description="Set (or clear) the channel for new-signup approval notices.")
    @app_commands.describe(channel="Channel to post signup notices in; omit to disable.")
    async def signups_channel(
        self, interaction: discord.Interaction[SideQuestBot], channel: discord.TextChannel | None = None
    ) -> None:
        """Update ``signup_notice_channel_id``."""
        guild = interaction.guild
        if guild is None:
            return
        await interaction.client.configs.update(
            guild.id, GuildConfigUpdate(signup_notice_channel_id=channel.id if channel else None)
        )
        message = (
            f"New signups will post in {channel.mention} for officers to approve."
            if channel
            else "Signup notices disabled."
        )
        await interaction.response.send_message(message, ephemeral=True)


async def setup(bot: SideQuestBot) -> None:
    """Register the persistent button handlers and the cog."""
    bot.add_dynamic_items(SignupApproveButton, SignupGuestButton)
    await bot.add_cog(SignupNoticesCog(bot))
