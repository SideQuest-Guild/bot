"""Guest channel access, against discord.py's own permission arithmetic: members must never lose anything."""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from sidequest_bot.lib.guest_access import find_guest_role, sync_guest_access, sync_guest_role
from tests import fakes

P = discord.Permissions
GUILD, PUG, GROUP, SIGNED, GUEST, FRIEND, ARRIVAL, ADVENTURER, NPC, TAVERN, HALLS, REVIEWS = range(1, 13)
NAMES = {GUEST: "Guest", ARRIVAL: "New Arrival", ADVENTURER: "Adventurer", NPC: "NPC"}
VOICE, TEXT, FORUM = 2, 0, 15
SEE = P(view_channel=True).value
JOIN = P(connect=True).value
POST = P(send_messages=True, create_public_threads=True).value
THREADS = P(send_messages_in_threads=True).value


def _guild(
    channels: dict[int, tuple[str, int, dict[int, tuple[int, int]]]], server_wide: dict[int, int] | None = None
) -> discord.Guild:
    """A real guild whose permission edits land on its channels, as Discord's would."""
    state = MagicMock()
    state.http.edit_channel_permissions = AsyncMock()
    roles = [GUILD, PUG, GROUP, SIGNED, GUEST, FRIEND, ARRIVAL, ADVENTURER, NPC]
    permissions = {GUILD: JOIN | POST} | (server_wide or {})
    guild = discord.Guild(
        state=state,
        data={
            "id": str(GUILD),
            "name": "SideQuest",
            "roles": [
                {
                    "id": str(r),
                    "name": NAMES.get(r, str(r)),
                    "position": r,
                    "permissions": str(permissions.get(r, 0)),
                }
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
    member._roles = discord.utils.SnowflakeList(role_ids)
    member.roles = [guild.default_role, *(guild.get_role(r) for r in role_ids)]
    member.is_timed_out.return_value = False
    return channel.permissions_for(member)


def _role(guild: discord.Guild, role_id: int) -> discord.Role:
    role = guild.get_role(role_id)
    assert role is not None
    return role


async def _sync(guild: discord.Guild) -> None:
    await sync_guest_access(guild, _role(guild, PUG), [_role(guild, GROUP)], guest=_role(guild, GUEST))


def _member(guild: discord.Guild, *role_ids: int, bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member, id=900 + len(guild._members), guild=guild, bot=bot)
    member._roles = discord.utils.SnowflakeList(role_ids)
    member.roles = [guild.default_role, *(_role(guild, r) for r in role_ids)]
    member.is_timed_out.return_value = False
    member.add_roles, member.remove_roles = AsyncMock(), AsyncMock()
    guild._members[member.id] = member
    return member


async def _sync_role(guild: discord.Guild) -> None:
    await sync_guest_role(guild, _role(guild, GUEST), linked_role_id=SIGNED, roster_role=_role(guild, ARRIVAL))


READ_ONLY = (SEE | THREADS, POST)
# Members get in through a channel's own settings on some servers, and through server-wide permissions on others.
SETUPS = {
    "channel settings": ({GUILD: (0, SEE), ADVENTURER: (SEE, 0), ARRIVAL: (SEE, 0), NPC: (SEE, 0)}, {}),
    "server-wide permissions": ({}, {ADVENTURER: SEE, ARRIVAL: SEE, NPC: SEE, FRIEND: SEE}),
}


@pytest.fixture(params=SETUPS.values(), ids=SETUPS.keys())
def guild(request: pytest.FixtureRequest) -> discord.Guild:
    base, server_wide = request.param
    text = {**base, PUG: READ_ONLY}
    return _guild(
        {
            TAVERN: ("The Tavern", VOICE, base),
            HALLS: ("class-halls", FORUM, text),
            REVIEWS: ("pull-reviews", TEXT, text),
        },
        server_wide,
    )


async def test_every_guest_role_can_look_around_and_not_join(guild: discord.Guild) -> None:
    await _sync(guild)
    for guest in ((PUG,), (GROUP, PUG), (SIGNED, GUEST)):
        access = _can(guild, TAVERN, *guest)
        assert (access.view_channel, access.connect) == (True, False)
        for channel in (HALLS, REVIEWS):
            assert _can(guild, channel, *guest) == _can(guild, channel, PUG)
            assert _can(guild, channel, *guest).view_channel


async def test_what_members_may_do_never_changes(guild: discord.Guild) -> None:
    members = [(rank, SIGNED) for rank in (ADVENTURER, ARRIVAL, NPC)] + [(ADVENTURER,), (NPC,)]
    before = {(c, m): _can(guild, c, *m) for c in (TAVERN, HALLS, REVIEWS) for m in members}
    assert all(access.view_channel and access.connect for (c, _), access in before.items() if c == TAVERN)
    await _sync(guild)
    assert {key: _can(guild, key[0], *key[1]) for key in before} == before


async def test_only_signed_in_people_outside_the_guild_get_the_role(guild: discord.Guild) -> None:
    await _sync(guild)
    guest = _member(guild, SIGNED)
    others = [
        _member(guild, ADVENTURER, SIGNED),
        _member(guild, ARRIVAL, SIGNED),
        _member(guild, NPC, SIGNED),
        _member(guild, NPC),
        _member(guild, PUG),
        _member(guild),
        _member(guild, SIGNED, bot=True),
    ]
    await _sync_role(guild)
    guest.add_roles.assert_awaited_once()
    for other in others:
        other.add_roles.assert_not_awaited()
        other.remove_roles.assert_not_awaited()


async def test_someone_who_can_already_join_is_never_given_it_whatever_their_role() -> None:
    guild = _guild({TAVERN: ("The Tavern", VOICE, {})}, {FRIEND: SEE})
    await _sync(guild)
    friend = _member(guild, FRIEND, SIGNED)
    await _sync_role(guild)
    friend.add_roles.assert_not_awaited()


async def test_joining_the_guild_takes_the_role_away(guild: discord.Guild) -> None:
    await _sync(guild)
    joined, still = _member(guild, SIGNED, GUEST, ARRIVAL), _member(guild, SIGNED, GUEST)
    await _sync_role(guild)
    joined.remove_roles.assert_awaited_once()
    still.remove_roles.assert_not_awaited()
    still.add_roles.assert_not_awaited()


async def test_a_second_run_changes_nothing(guild: discord.Guild) -> None:
    await _sync(guild)
    edits = guild._state.http.edit_channel_permissions
    count = edits.await_count
    await _sync(guild)
    assert edits.await_count == count


async def test_a_missing_role_is_created_without_permissions() -> None:
    guild = fakes.make_guild([fakes.make_role(1, "@everyone")], [], [])
    role = await find_guest_role(guild)
    assert role is not None
    assert guild.create_role.await_args.kwargs["permissions"] == discord.Permissions.none()
    assert await find_guest_role(guild) is role
    guild.create_role.assert_awaited_once()
