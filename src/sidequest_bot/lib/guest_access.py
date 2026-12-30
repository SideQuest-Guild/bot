"""What guests see of the server: PUG players, during a group and after.

The guild PUG role's own channel settings, which officers edit in Discord, are the template for the text channels in
:data:`GUEST_CHANNELS`. The voice channels in :data:`LOOK_ONLY_VOICE` are fixed here: guests see who's in them and
can't join.
"""

import logging
from typing import TYPE_CHECKING

import discord

from sidequest_bot.lib.forums import CLASS_HALLS_FORUM, INSTANCES_FORUM

if TYPE_CHECKING:
    from collections.abc import Collection

logger = logging.getLogger(__name__)

# Never copy unrelated grants (in particular, other groups' voice access).
GUEST_CHANNELS = {
    CLASS_HALLS_FORUM: discord.ForumChannel,
    INSTANCES_FORUM: discord.ForumChannel,
    "guest-chat": discord.TextChannel,
    "pull-reviews": discord.TextChannel,
    "roles": discord.TextChannel,
}
SIGNED_IN_CHANNELS = frozenset({CLASS_HALLS_FORUM, INSTANCES_FORUM, "pull-reviews"})
"""The text channels where the signed-in role briefly had settings."""
LOOK_ONLY_VOICE = frozenset({"The Tavern", "Goldshire Basement"})

_ACCESS = discord.Permissions(
    view_channel=True,
    read_message_history=True,
    send_messages=True,
    add_reactions=True,
    create_public_threads=True,
    create_private_threads=True,
    send_messages_in_threads=True,
).value
_VIEW = discord.Permissions(view_channel=True).value
_CONNECT = discord.Permissions(connect=True).value


async def _set(channel: discord.abc.GuildChannel, role: discord.Role, *, allow: int, deny: int, mask: int) -> None:
    """Make ``role``'s settings on ``channel`` ``allow`` and ``deny`` within ``mask``; leave its others alone."""
    current = channel.overwrites_for(role)
    old_allow, old_deny = current.pair()
    updated = discord.PermissionOverwrite.from_pair(
        discord.Permissions((old_allow.value & ~mask) | (allow & mask)),
        discord.Permissions((old_deny.value & ~mask) | (deny & mask)),
    )
    if updated != current:
        await channel.set_permissions(
            role, overwrite=None if updated.is_empty() else updated, reason="Guest access: see what guests may see"
        )


async def sync_guest_access(
    guild: discord.Guild,
    shared: discord.Role,
    groups: Collection[discord.Role],
    *,
    signed_in: discord.Role | None = None,
) -> None:
    """Give the PUG roles their channels: ``shared`` (the guild PUG role) and each group's own.

    ``signed_in`` gets nothing of its own: members hold it too, and most of what they may do comes from server-wide
    role permissions, which a channel setting on it would override. Settings it was given before are removed.
    """
    for channel in guild.channels:
        if channel.name in LOOK_ONLY_VOICE and isinstance(channel, discord.VoiceChannel):
            allow, deny, mask, roles = _VIEW, _CONNECT, _VIEW | _CONNECT, (shared, *groups)
        elif (kind := GUEST_CHANNELS.get(channel.name)) is not None and isinstance(channel, kind):
            template = channel.overwrites_for(shared).pair()
            allow, deny, mask, roles = template[0].value, template[1].value, _ACCESS, tuple(groups)
        else:
            continue
        try:
            for role in roles:
                await _set(channel, role, allow=allow, deny=deny, mask=mask)
            if signed_in is None or channel.name not in SIGNED_IN_CHANNELS | LOOK_ONLY_VOICE:
                continue
            await _set(channel, signed_in, allow=0, deny=0, mask=mask)
        except discord.HTTPException:
            logger.warning("Failed to set guest access on #%s in guild %s", channel.name, guild.id, exc_info=True)
