"""What guests see of the server: PUG players, during a group and after, and people who signed the ledger.

The guild PUG role's own channel settings, which officers edit in Discord, are the template for the text channels in
:data:`GUEST_CHANNELS`. The voice channels in :data:`LOOK_ONLY_VOICE` are fixed here: guests see who's in them and
can't join.

Members sign the ledger too, so none of this may go on the signed-in role: a channel setting that denies something
overrides what a member's other roles allow server-wide. People who signed in but aren't members get a role of their
own instead, :data:`GUEST_ROLE_NAME`, which the bot creates, gives and takes away.
"""

import logging
from typing import TYPE_CHECKING

import discord

from sidequest_bot.lib.forums import CLASS_HALLS_FORUM, INSTANCES_FORUM
from sidequest_bot.lib.guild_ranks import RANK_ROLE_NAMES
from sidequest_bot.lib.roles import grant_block_reason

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
GUEST_ROLE_NAME = "Guest"
GUEST_ROLE_CHANNELS = frozenset({CLASS_HALLS_FORUM, INSTANCES_FORUM, "pull-reviews"})
"""The text channels the guest role opens. The signed-in role already has its own settings in the others."""
_MEMBER_ROLE_NAMES = frozenset({name.casefold() for name in RANK_ROLE_NAMES} | {"npc", "familiar"})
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
    guest: discord.Role | None = None,
) -> None:
    """Give the guest roles their channels: ``shared`` (the guild PUG role), each group's own, and ``guest``."""
    for channel in guild.channels:
        if channel.name in LOOK_ONLY_VOICE and isinstance(channel, discord.VoiceChannel):
            allow, deny, mask, roles = _VIEW, _CONNECT, _VIEW | _CONNECT, [shared, *groups]
        elif (kind := GUEST_CHANNELS.get(channel.name)) is not None and isinstance(channel, kind):
            template = channel.overwrites_for(shared).pair()
            allow, deny, mask, roles = template[0].value, template[1].value, _ACCESS, list(groups)
        else:
            continue
        if guest is not None and channel.name in GUEST_ROLE_CHANNELS | LOOK_ONLY_VOICE:
            roles.append(guest)
        try:
            for role in roles:
                await _set(channel, role, allow=allow, deny=deny, mask=mask)
        except discord.HTTPException:
            logger.warning("Failed to set guest access on #%s in guild %s", channel.name, guild.id, exc_info=True)


async def find_guest_role(guild: discord.Guild) -> discord.Role | None:
    """The guest role, created if it's missing. ``None`` if the bot can't create it or mustn't hand it out."""
    role = discord.utils.get(guild.roles, name=GUEST_ROLE_NAME)
    if role is None:
        try:
            role = await guild.create_role(
                name=GUEST_ROLE_NAME,
                permissions=discord.Permissions.none(),
                hoist=False,
                mentionable=False,
                reason="Guest access: for people who signed the ledger but aren't in the guild",
            )
        except discord.HTTPException:
            logger.warning("Failed to create the %s role in guild %s", GUEST_ROLE_NAME, guild.id, exc_info=True)
            return None
    if reason := grant_block_reason(role):
        logger.warning("Can't hand out the %s role in guild %s: %s", GUEST_ROLE_NAME, guild.id, reason)
        return None
    return role


def is_guest(roles: Collection[discord.Role], *, linked_role_id: int, roster_role: discord.Role | None) -> bool:
    """Whether someone signed in but isn't a member: no guild rank, not an NPC or Familiar, nothing higher."""
    if all(role.id != linked_role_id for role in roles):
        return False
    return not any(
        role.name.casefold() in _MEMBER_ROLE_NAMES
        or (roster_role is not None and not role.managed and role.position >= roster_role.position)
        for role in roles
    )


def _would_lose_access(member: discord.Member, guest: discord.Role) -> bool:
    """Whether ``member`` can do something today, in any channel, that ``guest`` is denied there."""
    for channel in member.guild.channels:
        denied = channel.overwrites_for(guest).pair()[1].value
        if denied and (now := channel.permissions_for(member)).view_channel and now.value & denied:
            return True
    return False


async def sync_guest_role(
    guild: discord.Guild, guest: discord.Role, *, linked_role_id: int, roster_role: discord.Role | None
) -> None:
    """Give ``guest`` to everyone it's for and take it from everyone else.

    Nobody gets it who would lose something by it, whatever their roles are called.
    """
    for member in list(guild.members):
        wants = not member.bot and is_guest(member.roles, linked_role_id=linked_role_id, roster_role=roster_role)
        has = guest in member.roles
        try:
            if wants and not has and not _would_lose_access(member, guest):
                await member.add_roles(guest, reason="Signed the ledger, not in the guild")
            elif has and not wants:
                await member.remove_roles(guest, reason="Not a guest anymore")
        except discord.HTTPException:
            logger.warning("Failed to update the guest role of %s in guild %s", member.id, guild.id, exc_info=True)
