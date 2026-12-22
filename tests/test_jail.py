"""Voice jail permissions and lifecycle without moving real guild members."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from sidequest_bot.plugins.jail import ROOM_NAME, JailCog
from tests.fakes import BOT_USER_ID, make_channel, make_guild, make_member, make_role


@pytest.fixture
async def scene():
    bot = MagicMock(user=SimpleNamespace(id=BOT_USER_ID), wait_until_ready=AsyncMock())
    cog = JailCog(bot)
    roles = [make_role(1, "@everyone"), make_role(min(cog.staff), "Quest Guide"), make_role(3, "Game Master")]
    for index, role in enumerate(roles):
        role.position = index
    actor = make_member(10, "actor", roles[:2], move_members=True)
    target = make_member(11, "member", roles[:1])
    me = make_member(BOT_USER_ID, "bot", roles, administrator=True)
    me.bot = True
    panel = make_channel(discord.TextChannel, 4, "moderator-only")
    origin = make_channel(discord.VoiceChannel, 5, "Raid")
    panel.permissions_for.return_value = discord.Permissions(view_channel=True)
    origin.permissions_for.return_value = discord.Permissions(view_channel=True, connect=True, move_members=True)
    guild = make_guild(roles, [panel, origin], [actor, target, me])
    guild.id = cog.guild_id
    guild.me = me
    guild.voice_channels = [origin]
    guild.fetch_member.side_effect = guild.get_member
    bot.get_guild.return_value = guild
    target.voice = SimpleNamespace(channel=origin)
    interaction = MagicMock(guild=guild, user=actor, channel=panel, channel_id=panel.id, response=AsyncMock())
    await cog._recover()
    return SimpleNamespace(cog=cog, guild=guild, panel=panel, actor=actor, target=target, origin=origin, i=interaction)


async def test_panel_opens_one_member_picker_and_rechecks_permissions(scene):
    await scene.cog._sync()
    await scene.cog._sync()
    (post,) = scene.panel.messages
    assert post.pinned
    assert post.view.is_persistent()
    await post.view.children[0].callback(scene.i)
    picker = scene.i.response.send_modal.await_args.args[0]
    select = picker.to_dict()["components"][0]["component"]
    assert select["type"] == discord.ComponentType.user_select.value
    assert select["min_values"] == select["max_values"] == 1
    scene.actor.roles = [scene.guild.default_role]
    await scene.cog.jail(scene.i, scene.target.id)
    scene.guild.create_voice_channel.assert_not_awaited()


@pytest.mark.parametrize("role", ["Quest Guide", "Quest Master", "Expedition Leader", "GM", "Officer", "renamed"])
async def test_owner_cannot_jail_staff(scene, role):
    scene.guild.owner_id = scene.actor.id
    scene.target.roles.append(make_role(max(scene.cog.staff) if role == "renamed" else 101, role))
    assert "can't be jailed" in await scene.cog.jail(scene.i, scene.target.id)
    scene.guild.create_voice_channel.assert_not_awaited()


@pytest.mark.parametrize("case", ["wrong_channel", "offline", "bot", "owner", "admin", "no_move", "self"])
async def test_ineligible_selection_never_creates_a_room(scene, case):
    if case == "wrong_channel":
        scene.i.channel_id = scene.origin.id
    elif case == "offline":
        scene.target.voice = None
    elif case == "bot":
        scene.target.bot = True
    elif case == "owner":
        scene.guild.owner_id = scene.target.id
    elif case == "admin":
        scene.target.guild_permissions.administrator = True
    elif case == "no_move":
        scene.origin.permissions_for.return_value.move_members = False
    await scene.cog.jail(scene.i, scene.actor.id if case == "self" else scene.target.id)
    scene.guild.create_voice_channel.assert_not_awaited()


async def test_private_room_restart_and_return(scene):
    start = discord.utils.utcnow()
    await scene.cog.jail(scene.i, scene.target.id)
    stay = scene.cog.stays[scene.target.id]
    assert start + timedelta(seconds=60) <= stay.until <= discord.utils.utcnow() + timedelta(seconds=60)
    room = stay.room
    assert room.overwrites_for(scene.guild.default_role).view_channel is False
    assert room.overwrites_for(scene.target).connect is True
    assert scene.target.move_to.await_args.args == (room,)
    scene.target.voice.channel = room
    unrelated = make_channel(discord.VoiceChannel, 7, ROOM_NAME)
    forged = await unrelated.send(room.messages[0].content)
    forged.author.id = scene.target.id
    scene.guild.voice_channels.extend([room, unrelated])
    restarted = JailCog(scene.cog.bot)
    await restarted._recover()
    assert "already" in await restarted.jail(scene.i, scene.target.id)
    scene.guild.create_voice_channel.assert_awaited_once()
    restored = restarted.stays[scene.target.id]
    assert restored.room == room
    assert int(restored.until.timestamp()) == int(stay.until.timestamp())
    await restarted._update(restored, restored.until - timedelta(seconds=1))
    room.delete.assert_not_awaited()
    await restarted._update(restored, restored.until)
    assert scene.target.move_to.await_args.args == (scene.origin,)
    room.delete.assert_awaited_once()
    unrelated.delete.assert_not_awaited()
    assert not restarted.stays


async def test_existing_five_minute_room_releases_after_first_minute(scene):
    room = make_channel(discord.VoiceChannel, 8, "Jail · 5 minutes")
    room.guild = scene.guild
    scene.guild.channels.append(room)
    scene.guild.voice_channels.append(room)
    scene.target.voice.channel = room
    start = discord.utils.utcnow() - timedelta(seconds=65)
    release = discord.utils.format_dt(start + timedelta(minutes=5), "R")
    notice = await room.send(
        f"{scene.target.mention}, your voice break ends {release}. Return channel: {scene.origin.mention}."
    )
    notice.created_at = start
    await scene.cog._recover()
    await scene.cog._tick()
    assert scene.target.move_to.await_args.args == (scene.origin,)
    room.delete.assert_awaited_once()


async def test_cleanup_when_move_fails(scene):
    scene.target.move_to.side_effect = discord.Forbidden(MagicMock(status=403), "denied")
    with pytest.raises(discord.Forbidden):
        await scene.cog.jail(scene.i, scene.target.id)
    scene.guild.channels[-1].delete.assert_awaited_once()
    assert not scene.cog.stays


async def test_rejoin_before_expiry_and_disconnect_before_return(scene):
    await scene.cog.jail(scene.i, scene.target.id)
    stay = scene.cog.stays[scene.target.id]
    scene.target.move_to.reset_mock()
    await scene.cog.on_voice_state_update(scene.target, SimpleNamespace(channel=None), scene.target.voice)
    assert scene.target.move_to.await_args.args == (stay.room,)
    scene.target.voice = None
    await scene.cog._update(stay, stay.until)
    scene.target.move_to.assert_awaited_once()
    stay.room.delete.assert_awaited_once()


async def test_lost_access_does_not_bypass_channel_permissions(scene):
    await scene.cog.jail(scene.i, scene.target.id)
    stay = scene.cog.stays[scene.target.id]
    scene.target.voice.channel = stay.room
    scene.origin.permissions_for.return_value.connect = False
    await scene.cog._update(stay, stay.until)
    scene.target.move_to.assert_awaited_once()
    stay.room.delete.assert_awaited_once()
