"""Voice jail, managed from the pinned officer panel in #moderator-only."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from sidequest_bot.lib.channel_sync import find_text_channel, sync_pinned_post
from sidequest_bot.lib.embeds import Colors, make_embed
from sidequest_bot.lib.guild_ranks import OFFICER_RANK_ROLE_NAMES
from sidequest_bot.plugins.moderation import ALERT_CHANNEL_NAME, resolve_violation
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from sidequest_bot.bot import SideQuestBot

logger = logging.getLogger(__name__)
DURATION = timedelta(minutes=1)
_DURATION_LABEL = "1 minute"
ROOM_NAME = f"Jail · {_DURATION_LABEL}"
_JAIL_ROOMS = {ROOM_NAME, "Jail · 5 minutes"}
_PROTECTED_ROLES = {r.casefold() for r in OFFICER_RANK_ROLE_NAMES} | {"officer", "gm", "game master"}
# The bot's first message in the private voice chat doubles as the restart record.
_NOTICE = re.compile(r"<@(\d+)>, your voice break ends <t:(\d+):R>\. Return channel: <#(\d+)>\.")


@dataclass(frozen=True)
class Stay:
    """One member's private room and original voice destination."""

    room: discord.VoiceChannel
    member_id: int
    origin_id: int
    until: datetime


def _protected(member: discord.Member, staff: set[int]) -> bool:
    perms = member.guild_permissions
    return (
        member.bot
        or member.id == member.guild.owner_id
        or perms.administrator
        or perms.moderate_members
        or any(role.id in staff or role.name.casefold() in _PROTECTED_ROLES for role in member.roles)
    )


class JailPicker(discord.ui.Modal, title=f"Jail for {_DURATION_LABEL}"):
    """Pick one member; Discord's Submit is the confirmation."""

    def __init__(self, cog: JailCog) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.picker = discord.ui.UserSelect(min_values=1, max_values=1, required=True)
        self.add_item(discord.ui.Label(text="Member currently in voice", component=self.picker))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        """Recheck the moderator on submission, not just when the picker opened."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.cog.jail(interaction, self.picker.values[0].id)
        except discord.HTTPException:
            logger.warning("Voice jail failed for moderator %s", interaction.user.id, exc_info=True)
            result = "Couldn't move that member. Check their voice connection and my channel and move permissions."
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class JailPanel(discord.ui.View):
    """Persistent entry point. No selected user is stored on the shared view."""

    def __init__(self, cog: JailCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Jail a member", style=discord.ButtonStyle.danger, custom_id="moderation:jail")
    async def choose(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        """Open a private picker for authorized moderators only."""
        if self.cog.moderator(interaction) is None:
            await interaction.response.send_message("Only moderators in #moderator-only can do this.", ephemeral=True)
            return
        await interaction.response.send_modal(JailPicker(self.cog))


class JailCog(commands.Cog):
    """Manage temporary voice rooms without changing a member's server roles or timeout."""

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        settings = WebSettings()
        self.guild_id = settings.GUILD_ID
        self.staff = set(settings.OFFICER_ROLE_IDS) | set(settings.GM_ROLE_IDS)
        self.stays: dict[int, Stay] = {}
        self.lock = asyncio.Lock()
        self.recovered = asyncio.Event()
        self.panel = JailPanel(self)

    async def cog_load(self) -> None:
        """Register the persistent button before the first gateway ready event."""
        self.bot.add_view(self.panel)
        self._sync.start()
        self._tick.start()

    async def cog_unload(self) -> None:
        """Stop local tasks; existing rooms are recovered by the next process."""
        self.panel.stop()
        self._sync.cancel()
        self._tick.cancel()

    def moderator(self, interaction: discord.Interaction) -> discord.Member | None:
        """Check the configured server, actual panel channel, current role and move permission."""
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id:
            return None
        channel = find_text_channel(guild, ALERT_CHANNEL_NAME)
        actor = guild.get_member(interaction.user.id)
        if channel is None or interaction.channel_id != channel.id or actor is None or actor.bot:
            return None
        if actor.id == guild.owner_id:
            return actor
        perms = channel.permissions_for(actor)
        if perms.view_channel and actor.guild_permissions.move_members and any(r.id in self.staff for r in actor.roles):
            return actor
        return None

    @tasks.loop(hours=1)
    async def _sync(self) -> None:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or self.bot.user is None or not (channel := find_text_channel(guild, ALERT_CHANNEL_NAME)):
            return
        embed = make_embed(
            "Voice jail",
            f"Pick someone in voice to move them to a private room for **{_DURATION_LABEL}**. "
            "If they rejoin voice during that time, they'll go back to jail. "
            "At release, they'll return to their original channel if still connected and allowed in.\n\n"
            "Officers, GMs and bots are exempt. This does not mute text chat or issue a server timeout.",
            color=Colors.ORANGE,
            timestamp=False,
        )
        try:
            await sync_pinned_post(channel, self.bot.user.id, embed, view=self.panel, pin_reason="Voice jail controls")
        except discord.HTTPException:
            logger.warning("Could not sync voice jail panel", exc_info=True)

    @_sync.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()

    async def jail(self, interaction: discord.Interaction, member_id: int) -> str:
        """Serialize submissions so a double click cannot create two rooms or extend a stay."""
        if not self.recovered.is_set():
            return "I'm restoring the active timers. Try again in a moment."
        async with self.lock:
            actor = self.moderator(interaction)
            if actor is None:
                return "Only moderators in #moderator-only can do this."
            if member_id in self.stays:
                return "That member is already in jail. Their timer hasn't changed."
            target = await actor.guild.fetch_member(member_id)
            if blocked := self._blocked(actor, target):
                return blocked
            origin = target.voice.channel if target.voice else None
            if not isinstance(origin, discord.VoiceChannel) or origin.name in _JAIL_ROOMS:
                return "Choose someone connected to a regular voice channel."
            return await self._move(interaction, actor, target, origin)

    def _blocked(self, actor: discord.Member, target: discord.Member) -> str | None:
        if _protected(target, self.staff):
            return "Officers, GMs, moderators and bots can't be jailed."
        if target.voice and target.voice.channel and not target.voice.channel.permissions_for(actor).move_members:
            return "You can't move members from that voice channel."
        return resolve_violation(actor=actor, target_id=target.id, target_member=target, bot_member=actor.guild.me)

    async def _move(
        self,
        interaction: discord.Interaction,
        actor: discord.Member,
        target: discord.Member,
        origin: discord.VoiceChannel,
    ) -> str:
        guild = actor.guild
        reason = f"Voice jail: {actor} ({actor.id}) moved {target} ({target.id}) for {_DURATION_LABEL}"
        room = await guild.create_voice_channel(
            ROOM_NAME,
            category=interaction.channel.category if isinstance(interaction.channel, discord.TextChannel) else None,
            user_limit=1,
            overwrites={
                guild.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
                target: discord.PermissionOverwrite(
                    view_channel=True, connect=True, read_message_history=True, send_messages=False
                ),
                actor: discord.PermissionOverwrite(view_channel=True, connect=True, move_members=True),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, connect=True, send_messages=True, read_message_history=True
                ),
            },
            reason=reason,
        )
        until = discord.utils.utcnow() + DURATION
        stay = Stay(room, target.id, origin.id, until)
        self.stays[target.id] = stay
        moved = False
        try:
            await room.send(
                f"{target.mention}, your voice break ends {discord.utils.format_dt(until, 'R')}. "
                f"Return channel: {origin.mention}.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            current = guild.get_member(target.id)
            moderator = self.moderator(interaction)
            if (
                moderator is None
                or current is None
                or not current.voice
                or current.voice.channel != origin
                or self._blocked(moderator, current)
            ):
                return "Their voice channel or permissions changed. No one was moved."
            await current.move_to(room, reason=reason)
            moved = True
        finally:
            if not moved:
                # A failed deletion is retried as cleanup, never as another attempt to jail the target.
                self.stays[target.id] = Stay(room, target.id, origin.id, discord.utils.utcnow())
                await self._release(stay)
        return f"Moved {target.mention} to {room.mention}. Release: {discord.utils.format_dt(until, 'R')}."

    async def _release(self, stay: Stay) -> None:
        guild = stay.room.guild
        member = guild.get_member(stay.member_id)
        origin = guild.get_channel(stay.origin_id)
        if (
            member
            and member.voice
            and member.voice.channel == stay.room
            and isinstance(origin, discord.VoiceChannel)
            and origin.permissions_for(member).connect
            and origin.permissions_for(member).view_channel
        ):
            try:
                await member.move_to(origin, reason="Voice jail ended")
            except discord.HTTPException:
                logger.warning("Could not return member %s to %s", member.id, origin.id, exc_info=True)
        with suppress(discord.NotFound):
            await stay.room.delete(reason="Voice jail closed")
        self.stays.pop(stay.member_id, None)

    @tasks.loop(seconds=2)
    async def _tick(self) -> None:
        if not self.stays or not self.bot.is_ready():
            return
        async with self.lock:
            for stay in list(self.stays.values()):
                try:
                    await self._update(stay, discord.utils.utcnow())
                except discord.HTTPException:
                    logger.warning("Could not update jail %s", stay.room.id, exc_info=True)

    async def _update(self, stay: Stay, now: datetime) -> None:
        guild = stay.room.guild
        member = guild.get_member(stay.member_id)
        if now >= stay.until or member is None or _protected(member, self.staff):
            await self._release(stay)
        elif guild.get_channel(stay.room.id) is None:
            self.stays.pop(stay.member_id, None)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """Keep a reconnect from bypassing the timer, without trying to reconnect a disconnected user."""
        if member.guild.id != self.guild_id or member.id not in self.stays or before.channel == after.channel:
            return
        async with self.lock:
            stay = self.stays.get(member.id)
            if (
                stay
                and after.channel
                and after.channel != stay.room
                and member.voice
                and member.voice.channel == after.channel
                and discord.utils.utcnow() < stay.until
                and not _protected(member, self.staff)
            ):
                await member.move_to(stay.room, reason="Voice jail still active")

    @_tick.before_loop
    async def _recover(self) -> None:
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or self.bot.user is None:
            return
        for room in guild.voice_channels:
            if room.name not in _JAIL_ROOMS:
                continue
            try:
                async for message in room.history(limit=1, oldest_first=True):
                    if message.author.id == self.bot.user.id and (match := _NOTICE.fullmatch(message.content)):
                        member_id, expiry, origin_id = map(int, match.groups())
                        # Cap a pre-deploy stay from its original start, not from the restart.
                        until = min(datetime.fromtimestamp(expiry, UTC), message.created_at + DURATION)
                        self.stays[member_id] = Stay(room, member_id, origin_id, until)
            except discord.HTTPException:
                logger.warning("Could not recover jail %s", room.id, exc_info=True)
        self.recovered.set()


async def setup(bot: SideQuestBot) -> None:
    """Load the moderation panel and its release timer."""
    await bot.add_cog(JailCog(bot))
