"""What guests see of the server: PUG players, during a group and after, and everyone who signed the ledger.

The guild PUG role's own channel settings, which officers edit in Discord, are the template for the text channels in
:data:`GUEST_CHANNELS`. The voice channels in :data:`LOOK_ONLY_VOICE` are fixed here: guests see who's in them and
can't join.

Members hold the signed-in role too, and a role that denies something beats a member's server-wide permissions. So
before it denies anything, every other role that opens the channel is given what it already had there by name.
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
"""The guest channels the signed-in role gets as well. It has its own settings in the others."""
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


async def _secure_members(channel: discord.abc.GuildChannel, guests: Collection[discord.Role], deny: int) -> bool:
    """Keep ``deny`` on a role members also hold from reaching them. ``False`` if that can't be promised."""
    if not deny:
        return True
    if channel.permissions_for(channel.guild.default_role).view_channel:
        return False  # members see it without a role of their own here, so there's nothing to write it on
    for role, overwrite in list(channel.overwrites.items()):
        if not isinstance(role, discord.Role) or role in guests or not overwrite.view_channel:
            continue
        allowed, _ = overwrite.pair()
        if implied := channel.permissions_for(role).value & deny & ~allowed.value:
            await _set(channel, role, allow=implied, deny=0, mask=implied)
    return True


async def sync_guest_access(
    guild: discord.Guild,
    shared: discord.Role,
    groups: Collection[discord.Role],
    *,
    signed_in: discord.Role | None = None,
    guest_role_ids: Collection[int] = (),
) -> None:
    """Give every guest role its channels: ``shared`` (the guild PUG role), each group's own, and ``signed_in``.

    ``guest_role_ids`` are other roles a guest may hold, such as the gate's; none of them marks a member.
    """
    guests = {shared, *groups, *(role for role in guild.roles if role.id in guest_role_ids)}
    if signed_in is not None:
        guests.add(signed_in)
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
            if await _secure_members(channel, guests, deny & mask):
                await _set(channel, signed_in, allow=allow, deny=deny, mask=mask)
        except discord.HTTPException:
            logger.warning("Failed to set guest access on #%s in guild %s", channel.name, guild.id, exc_info=True)
