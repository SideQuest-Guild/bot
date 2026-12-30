"""Guest channel access, against discord.py's own permission arithmetic: members must never lose anything."""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from sidequest_bot.lib.guest_access import sync_guest_access

P = discord.Permissions
GUILD, PUG, GROUP, SIGNED, ADVENTURER, NPC, TAVERN, HALLS, REVIEWS, OFFICERS = range(1, 11)
VOICE, TEXT, FORUM = 2, 0, 15
SEE = P(view_channel=True).value
JOIN = P(connect=True).value
POST = P(send_messages=True, create_public_threads=True).value
THREADS = P(send_messages_in_threads=True).value


def _guild(
    channels: dict[int, tuple[str, int, dict[int, tuple[int, int]]]], everyone: int = JOIN | POST
) -> discord.Guild:
    """A real guild whose permission edits land on its channels, as Discord's would."""
    state = MagicMock()
    state.http.edit_channel_permissions = AsyncMock()
    roles = [GUILD, PUG, GROUP, SIGNED, ADVENTURER, NPC]
    guild = discord.Guild(
        state=state,
        data={
            "id": str(GUILD),
            "name": "SideQuest",
            "roles": [
                {"id": str(r), "name": str(r), "position": r, "permissions": str(everyone if r == GUILD else 0)}
                for r in roles
            ],
            "channels": [
                {
                    "id": str(cid),
                    "name": name,
                    "type": kind,
                    "position": cid,
                    "bitrate": 64000,
                    "user_limit": 0,
                    "permission_overwrites": [
                        {"id": str(role), "type": 0, "allow": str(allow), "deny": str(deny)}
                        for role, (allow, deny) in overwrites.items()
                    ],
                }
                for cid, (name, kind, overwrites) in channels.items()
            ],
        },
    )

    async def edit(channel_id: int, target_id: int, allow: str, deny: str, _kind: int, *, reason: str | None) -> None:
        channel = guild.get_channel(channel_id)
        assert channel is not None
        kept = [o for o in channel._overwrites if o.id != target_id]
        new = discord.abc._Overwrites({"id": target_id, "type": 0, "allow": allow, "deny": deny})
        channel._overwrites = [*kept, new]

    async def delete(channel_id: int, target_id: int, *, reason: str | None) -> None:
        channel = guild.get_channel(channel_id)
        assert channel is not None
        channel._overwrites = [o for o in channel._overwrites if o.id != target_id]

    state.http.edit_channel_permissions.side_effect = edit
    state.http.delete_channel_permissions = AsyncMock(side_effect=delete)
    return guild


def _can(guild: discord.Guild, channel_id: int, *role_ids: int) -> discord.Permissions:
    channel = guild.get_channel(channel_id)
    assert channel is not None
    member = MagicMock(spec=discord.Member, id=999, guild=guild)
    member._roles = discord.utils.SnowflakeList(role_ids)
    member.roles = [guild.default_role, *(guild.get_role(r) for r in role_ids)]
    member.is_timed_out.return_value = False
    return channel.permissions_for(member)


async def _sync(guild: discord.Guild) -> None:
    shared, group, signed = (guild.get_role(r) for r in (PUG, GROUP, SIGNED))
    assert shared is not None
    assert group is not None
    await sync_guest_access(guild, shared, [group], signed_in=signed)


@pytest.mark.parametrize("by_channel", [True, False])
async def test_members_keep_everything_and_old_signed_in_limits_are_removed(*, by_channel: bool) -> None:
    """Whether members see a channel through its own settings or through their role's server-wide permissions."""
    hidden = {GUILD: (0, SEE), ADVENTURER: (SEE, 0)} if by_channel else {}
    limited = {**hidden, SIGNED: (SEE, JOIN)}
    read_only = {**hidden, SIGNED: (SEE | THREADS, POST), PUG: (SEE | THREADS, POST)}
    guild = _guild({TAVERN: ("The Tavern", VOICE, limited), HALLS: ("class-halls", FORUM, read_only)})
    if not by_channel:
        guild.default_role._permissions = JOIN | POST
        adventurer = guild.get_role(ADVENTURER)
        assert adventurer is not None
        adventurer._permissions = SEE
    assert not _can(guild, TAVERN, ADVENTURER, SIGNED).connect
    await _sync(guild)
    access = _can(guild, TAVERN, ADVENTURER, SIGNED)
    assert (access.view_channel, access.connect) == (True, True)
    assert _can(guild, HALLS, ADVENTURER, SIGNED).send_messages
    assert not _can(guild, TAVERN, SIGNED).view_channel
    for guest in ((PUG,), (GROUP, PUG)):
        access = _can(guild, TAVERN, *guest)
        assert (access.view_channel, access.connect) == (True, False)
    assert _can(guild, HALLS, GROUP) == _can(guild, HALLS, PUG)


@pytest.mark.parametrize("name", ["The Tavern", "Goldshire Basement"])
async def test_a_second_run_changes_nothing(name: str) -> None:
    guild = _guild({TAVERN: (name, VOICE, {GUILD: (0, SEE), ADVENTURER: (SEE, 0)})})
    await _sync(guild)
    edits = guild._state.http.edit_channel_permissions
    assert edits.await_count == 2
    await _sync(guild)
    assert edits.await_count == 2
