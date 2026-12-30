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

    state.http.edit_channel_permissions.side_effect = edit
    return guild


def _can(guild: discord.Guild, channel_id: int, *role_ids: int) -> discord.Permissions:
    channel = guild.get_channel(channel_id)
    assert channel is not None
    member = MagicMock(spec=discord.Member, id=999, guild=guild)
    member._roles = MagicMock(has=lambda role_id: role_id in role_ids)
    member.roles = [guild.default_role, *(guild.get_role(r) for r in role_ids)]
    member.is_timed_out.return_value = False
    return channel.permissions_for(member)


async def _sync(guild: discord.Guild) -> None:
    shared, group, signed = (guild.get_role(r) for r in (PUG, GROUP, SIGNED))
    assert shared is not None
    assert group is not None
    await sync_guest_access(guild, shared, [group], signed_in=signed)


async def test_guests_see_whos_in_the_tavern_and_only_members_can_join() -> None:
    # As servers are usually set up: hidden from everyone, opened to members, joining left to the server's default.
    hidden = {GUILD: (0, SEE), ADVENTURER: (SEE, 0), NPC: (SEE, 0)}
    guild = _guild({TAVERN: ("The Tavern", VOICE, hidden), OFFICERS: ("War Room", VOICE, hidden)})
    assert _can(guild, TAVERN, ADVENTURER, SIGNED).connect
    await _sync(guild)
    for guest in ((PUG,), (GROUP, PUG), (SIGNED,)):
        access = _can(guild, TAVERN, *guest)
        assert (access.view_channel, access.connect) == (True, False)
        assert not _can(guild, OFFICERS, *guest).view_channel
    for member in ((ADVENTURER, SIGNED), (NPC, SIGNED), (ADVENTURER,)):
        access = _can(guild, TAVERN, *member)
        assert (access.view_channel, access.connect) == (True, True)


async def test_signed_in_guests_get_what_the_pug_role_gets_and_members_keep_posting() -> None:
    read_only = (SEE | THREADS, POST)
    hidden = {GUILD: (0, SEE), ADVENTURER: (SEE, 0), PUG: read_only}
    guild = _guild({HALLS: ("class-halls", FORUM, hidden), REVIEWS: ("pull-reviews", TEXT, hidden)})
    for channel in (HALLS, REVIEWS):
        assert _can(guild, channel, ADVENTURER, SIGNED).send_messages
        assert not _can(guild, channel, SIGNED).view_channel
    await _sync(guild)
    for channel in (HALLS, REVIEWS):
        assert _can(guild, channel, SIGNED) == _can(guild, channel, PUG) == _can(guild, channel, GROUP)
        access = _can(guild, channel, SIGNED)
        assert (access.view_channel, access.send_messages) == (True, False)
        assert _can(guild, channel, ADVENTURER, SIGNED).send_messages


async def test_a_member_role_that_cant_join_isnt_given_the_right_to() -> None:
    guild = _guild(
        {TAVERN: ("The Tavern", VOICE, {GUILD: (0, SEE | JOIN), ADVENTURER: (SEE | JOIN, 0), NPC: (SEE, 0)})}
    )
    await _sync(guild)
    assert _can(guild, TAVERN, ADVENTURER, SIGNED).connect
    assert not _can(guild, TAVERN, NPC, SIGNED).connect


async def test_a_channel_everyone_sees_is_left_alone_for_signed_in_people() -> None:
    guild = _guild({TAVERN: ("The Tavern", VOICE, {})}, everyone=SEE | JOIN)
    await _sync(guild)
    assert _can(guild, TAVERN, SIGNED).connect
    assert _can(guild, TAVERN, ADVENTURER, SIGNED).connect


@pytest.mark.parametrize("name", ["The Tavern", "Goldshire Basement"])
async def test_a_second_run_changes_nothing(name: str) -> None:
    guild = _guild({TAVERN: (name, VOICE, {GUILD: (0, SEE), ADVENTURER: (SEE, 0)})})
    await _sync(guild)
    edits = guild._state.http.edit_channel_permissions
    assert edits.await_count == 4  # the member role, then the PUG, group and signed-in roles
    await _sync(guild)
    assert edits.await_count == 4
