"""Unit tests for listen-in mode on sheet-opened PUG groups, and starting soft reserves from a Discord group."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import discord

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.plugins.group_finder import (
    SOFTRES_GROUP_CACHE_SECONDS,
    SOFTRES_RAID_SLUGS,
    GroupFinderCog,
    LiveGroup,
    SoftresSheetView,
    default_softres_raid,
    is_listen_in,
    listen_in_role_targets,
    overwrite_with,
)
from sidequest_common.schemas import EventKind, SoftresDiscordSheetCreated
from tests.fakes import make_channel, make_guild, make_member, make_role


def _live_group(**overrides: object) -> LiveGroup:
    base: dict[str, object] = {
        "session_id": uuid4(),
        "guild_id": 1,
        "channel_id": 50,
        "kind": EventKind.RAID,
        "creator_id": 600,
        "owner_id": 600,
        "channel_name": "pug-raid-1",
        "name": None,
        "note": None,
        "needs": [],
        "cap": None,
        "event_id": None,
        "card_message_id": None,
        "started_at": datetime.now(UTC),
        "pug_role_id": 4,
    }
    base.update(overrides)
    return LiveGroup(**base)  # type: ignore[arg-type]


def _listen_in_setup() -> tuple[object, object, object, object, object]:
    """A guild/channel with @everyone, a member role, an officer role, and the group's own PUG role."""
    everyone = make_role(1, "@everyone")
    member_role = make_role(2, "Member")
    officer_role = make_role(3, "Officer", permissions=discord.Permissions(mute_members=True))
    pug_role = make_role(4, "PUG · pug-raid-1")
    overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=True),
        member_role: discord.PermissionOverwrite(view_channel=True),
        officer_role: discord.PermissionOverwrite(view_channel=True),
        pug_role: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True),
    }
    channel = make_channel(discord.VoiceChannel, 50, "pug-raid-1", overwrites)
    owner = make_member(600, "owner", [everyone, member_role])
    guild = make_guild([everyone, member_role, officer_role, pug_role], [channel], [owner])
    channel.guild = guild
    return guild, channel, pug_role, member_role, officer_role


def _make_cog(*, guild: object, api: AsyncMock | None = None) -> GroupFinderCog:
    cog = GroupFinderCog.__new__(GroupFinderCog)
    cog.bot = SimpleNamespace(api=api or AsyncMock(), get_guild=lambda gid: guild if gid == guild.id else None)
    cog._groups = {}
    cog._softres_group_cache = {}
    cog._listen_in_forbidden_warned = set()
    return cog


def _interaction(*, guild: object, user: object) -> Mock:
    interaction = Mock()
    interaction.guild = guild
    interaction.user = user
    interaction.response = Mock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = Mock()
    interaction.followup.send = AsyncMock()
    return interaction


async def test_new_and_recovered_pug_roles_inherit_only_guest_access() -> None:
    shared = make_role(5, "PUG")
    raid = make_channel(discord.VoiceChannel, 50, "pug-raid-1", {})
    read_only = discord.PermissionOverwrite(
        view_channel=True, send_messages=False, add_reactions=False, send_messages_in_threads=False
    )
    reviews = discord.PermissionOverwrite(
        view_channel=True, send_messages=False, create_public_threads=True, send_messages_in_threads=True
    )
    tavern = make_channel(
        discord.VoiceChannel, 51, "The Tavern", {shared: discord.PermissionOverwrite(view_channel=True, connect=False)}
    )
    roles = make_channel(discord.TextChannel, 52, "roles", {shared: discord.PermissionOverwrite(view_channel=False)})
    halls = make_channel(discord.ForumChannel, 53, "class-halls", {shared: read_only})
    dungeons = make_channel(discord.ForumChannel, 54, "dungeons-and-raids", {shared: read_only})
    pulls = make_channel(discord.TextChannel, 55, "pull-reviews", {shared: reviews})
    guest = make_channel(
        discord.TextChannel,
        56,
        "guest-chat",
        {shared: discord.PermissionOverwrite(view_channel=True, send_messages=True)},
    )
    other = make_channel(discord.VoiceChannel, 57, "pug-raid-2", {shared: discord.PermissionOverwrite(connect=True)})
    guild = make_guild(
        [make_role(1, "@everyone"), shared], [raid, other, tavern, roles, halls, dungeons, pulls, guest], []
    )
    cog = _make_cog(guild=guild)
    config = SimpleNamespace(pug_role_id=shared.id, linked_role_id=None, gate_role_id=None, battlenet_role_id=None)
    cog.bot.http = SimpleNamespace(request=AsyncMock(return_value={"code": "invite"}))
    temporary, _ = await cog._setup_pug_group(guild, raid, config)
    assert raid.overwrites[temporary].connect is True
    assert temporary not in other.overwrites
    assert halls.overwrites[temporary] == read_only
    assert dungeons.overwrites[temporary] == read_only
    assert pulls.overwrites[temporary] == reviews
    assert guest.overwrites[temporary].send_messages is True
    assert roles.overwrites[temporary].view_channel is False
    assert tavern.overwrites[temporary].view_channel is True
    assert tavern.overwrites[temporary].connect is False

    # An existing group missed provisioning, with an unrelated restriction already in place.
    existing = make_role(6, "PUG · pug-raid-2")
    guild.roles.append(existing)
    tavern.overwrites[existing] = discord.PermissionOverwrite(speak=False)
    cog.bot.guilds = [guild]
    cog.bot.configs = SimpleNamespace(get=AsyncMock(return_value=config))
    cog._recovered_guild_ids = {guild.id}
    for role in (temporary, existing):
        live = _live_group(guild_id=guild.id, pug_role_id=role.id)
        cog._groups[live.session_id] = live
    await cog._pug_sweep.coro(cog)
    await cog._pug_sweep.coro(cog)
    assert tavern.overwrites[existing].connect is False
    assert tavern.overwrites[existing].speak is False
    assert roles.overwrites[existing].view_channel is False
    assert tavern.set_permissions.await_count == 2
    assert pulls.overwrites[existing] == reviews


class TestIsListenIn:
    def test_true_when_speak_denied(self) -> None:
        assert is_listen_in(discord.PermissionOverwrite(speak=False)) is True

    def test_false_when_speak_allowed_or_unset(self) -> None:
        assert is_listen_in(discord.PermissionOverwrite()) is False
        assert is_listen_in(discord.PermissionOverwrite(speak=True)) is False


class TestListenInRoleTargets:
    def test_excludes_group_role_and_officer_roles(self) -> None:
        group_role = make_role(10, "PUG · raid-1")
        officer_role = make_role(11, "Officer", permissions=discord.Permissions(mute_members=True))
        admin_role = make_role(12, "Admin", permissions=discord.Permissions(administrator=True))
        member_role = make_role(13, "Member")
        targets = listen_in_role_targets(
            [group_role, officer_role, admin_role, member_role], exempt_role_id=group_role.id
        )
        assert targets == [member_role]


class TestOverwriteWith:
    def test_preserves_other_fields(self) -> None:
        base = discord.PermissionOverwrite(view_channel=True, connect=True)
        updated = overwrite_with(base, speak=False)
        assert updated.view_channel is True
        assert updated.connect is True
        assert updated.speak is False


class TestDefaultSoftresRaid:
    def test_unset_cap_picks_the_first_raid(self) -> None:
        assert default_softres_raid(None) == SOFTRES_RAID_SLUGS[0]

    def test_picks_the_closest_size(self) -> None:
        assert default_softres_raid(8) == "barrow-deeps"
        assert default_softres_raid(20) == "hyjal-summit"
        assert default_softres_raid(40) == "onyxias-lair"


class TestApplyListenIn:
    async def test_denies_everyone_and_member_role_keeps_group_and_officer_allows_owner(self) -> None:
        guild, channel, pug_role, member_role, officer_role = _listen_in_setup()
        cog = GroupFinderCog.__new__(GroupFinderCog)

        applied = await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)

        assert applied is True
        assert channel.overwrites[guild.default_role].speak is False
        assert channel.overwrites[member_role].speak is False
        assert channel.overwrites[pug_role].speak is True  # the group's own role is untouched
        assert channel.overwrites[officer_role].speak is None  # officers could unmute themselves anyway
        owner = guild.members[0]
        assert channel.overwrites[owner].speak is True

    async def test_open_mic_restores_speak_to_none(self) -> None:
        guild, channel, pug_role, member_role, _officer_role = _listen_in_setup()
        cog = GroupFinderCog.__new__(GroupFinderCog)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)

        applied = await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=False)

        assert applied is True
        assert channel.overwrites[guild.default_role].speak is None
        assert channel.overwrites[member_role].speak is None


class TestListenInJoin:
    async def test_speaker_gets_allowed(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        joiner = make_member(700, "joiner", [guild.roles[0]])
        cog.bot.api.get_softres_discord_group = AsyncMock(
            return_value=SimpleNamespace(code="abcd", title="x", sheet_url="https://x", speaker_discord_ids=["700"])
        )

        await cog._handle_listen_in_join(guild, channel, joiner)

        assert channel.overwrites[joiner].speak is True

    async def test_non_speaker_untouched(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        joiner = make_member(701, "joiner", [guild.roles[0]])
        cog.bot.api.get_softres_discord_group = AsyncMock(
            return_value=SimpleNamespace(code="abcd", title="x", sheet_url="https://x", speaker_discord_ids=["700"])
        )

        await cog._handle_listen_in_join(guild, channel, joiner)

        assert joiner not in channel.overwrites or channel.overwrites[joiner].speak is not True

    async def test_mute_members_allowed_without_a_sheet_lookup(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        officer = make_member(702, "officer", [guild.roles[0]], mute_members=True)

        await cog._handle_listen_in_join(guild, channel, officer)

        assert channel.overwrites[officer].speak is True
        cog.bot.api.get_softres_discord_group.assert_not_awaited()

    async def test_non_sheet_group_404_leaves_channel_untouched(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        joiner = make_member(703, "joiner", [guild.roles[0]])
        cog.bot.api.get_softres_discord_group = AsyncMock(side_effect=NotFoundError(404, "not found"))

        await cog._handle_listen_in_join(guild, channel, joiner)

        assert joiner not in channel.overwrites or channel.overwrites[joiner].speak is not True
        cog.bot.api.get_softres_discord_group.assert_awaited_once()

    async def test_api_failure_leaves_channel_as_is(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        joiner = make_member(704, "joiner", [guild.roles[0]])
        cog.bot.api.get_softres_discord_group = AsyncMock(side_effect=APIError(503, "down"))

        await cog._handle_listen_in_join(guild, channel, joiner)

        assert joiner not in channel.overwrites or channel.overwrites[joiner].speak is not True

    async def test_not_listen_in_channel_skips_the_sheet_lookup(self) -> None:
        guild, channel, _pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        joiner = make_member(705, "joiner", [guild.roles[0]])

        await cog._handle_listen_in_join(guild, channel, joiner)

        cog.bot.api.get_softres_discord_group.assert_not_awaited()


class TestSoftresGroupForChannelCache:
    async def test_found_result_is_cached_for_the_window(self) -> None:
        guild, channel, *_ = _listen_in_setup()
        cog = _make_cog(guild=guild)
        group = SimpleNamespace(code="abcd", title="x", sheet_url="https://x", speaker_discord_ids=[])
        cog.bot.api.get_softres_discord_group = AsyncMock(return_value=group)

        first = await cog._softres_group_for_channel(guild.id, channel.id)
        second = await cog._softres_group_for_channel(guild.id, channel.id)

        assert first is group
        assert second is group
        cog.bot.api.get_softres_discord_group.assert_awaited_once()

    async def test_not_found_is_cached_permanently(self) -> None:
        guild, channel, *_ = _listen_in_setup()
        cog = _make_cog(guild=guild)
        cog.bot.api.get_softres_discord_group = AsyncMock(side_effect=NotFoundError(404, "not found"))

        first = await cog._softres_group_for_channel(guild.id, channel.id)
        cog._softres_group_cache[channel.id] = (
            cog._softres_group_cache[channel.id][0],
            cog._softres_group_cache[channel.id][1] - timedelta(seconds=SOFTRES_GROUP_CACHE_SECONDS * 10),
            False,
        )
        second = await cog._softres_group_for_channel(guild.id, channel.id)

        assert first is None
        assert second is None
        cog.bot.api.get_softres_discord_group.assert_awaited_once()


class TestToggleListenIn:
    async def test_open_mic_then_back_to_listen_in(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        await cog._apply_listen_in(guild, channel, owner_id=600, exempt_role_id=pug_role.id, enable=True)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id)
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog._toggle_listen_in(interaction, live)

        assert channel.overwrites[guild.default_role].speak is None
        assert "open mic" in interaction.followup.send.await_args.args[0].lower()

        await cog._toggle_listen_in(interaction, live)

        assert channel.overwrites[guild.default_role].speak is False
        assert "listen-in" in interaction.followup.send.await_args.args[0].lower()


class TestListenInTalkSelect:
    async def test_owner_lets_a_member_talk(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog._groups[live.session_id] = live
        target = make_member(800, "target", [guild.roles[0]])
        guild.members.append(target)
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog.handle_listen_in_talk_select(interaction, session_id=live.session_id, member=target)

        assert channel.overwrites[target].speak is True
        interaction.response.send_message.assert_awaited_once()

    async def test_non_owner_refused(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog._groups[live.session_id] = live
        bystander = make_member(801, "bystander", [guild.roles[0]])
        target = make_member(802, "target", [guild.roles[0]])
        interaction = _interaction(guild=guild, user=bystander)

        await cog.handle_listen_in_talk_select(interaction, session_id=live.session_id, member=target)

        assert target not in channel.overwrites
        assert "only the group's owner" in interaction.response.send_message.await_args.args[0].lower()


class TestCanOfferSoftres:
    def test_raid_pug_without_a_sheet_offers_it(self) -> None:
        live = _live_group(kind=EventKind.RAID, pug_role_id=4, softres=False)
        assert GroupFinderCog._can_offer_softres(live) is True

    def test_non_raid_does_not_offer_it(self) -> None:
        live = _live_group(kind=EventKind.DUNGEON, pug_role_id=4, softres=False)
        assert GroupFinderCog._can_offer_softres(live) is False

    def test_non_pug_does_not_offer_it(self) -> None:
        live = _live_group(kind=EventKind.RAID, pug_role_id=None, softres=False)
        assert GroupFinderCog._can_offer_softres(live) is False

    def test_already_has_a_sheet_does_not_offer_it_again(self) -> None:
        live = _live_group(kind=EventKind.RAID, pug_role_id=4, softres=True)
        assert GroupFinderCog._can_offer_softres(live) is False


class TestHandleSoftresButton:
    async def test_existing_sheet_replies_with_its_link_instead_of_a_picker(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog.bot.api.get_softres_discord_group = AsyncMock(
            return_value=SimpleNamespace(
                code="abcd",
                title="x",
                sheet_url="https://sidequest-guild.com/softres/sheet/?id=abcd",
                speaker_discord_ids=[],
            )
        )
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog._handle_softres_button(interaction, live)

        assert live.softres is True
        assert live.sheet_url == "https://sidequest-guild.com/softres/sheet/?id=abcd"
        assert "already open" in interaction.followup.send.await_args.args[0].lower()

    async def test_no_sheet_offers_the_raid_and_reserves_picker(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog.bot.api.get_softres_discord_group = AsyncMock(side_effect=NotFoundError(404, "not found"))
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog._handle_softres_button(interaction, live)

        view = interaction.followup.send.await_args.kwargs["view"]
        assert isinstance(view, SoftresSheetView)


class TestOpenSoftresSheet:
    async def test_success_posts_switches_to_a_sheet_and_applies_listen_in(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog._groups[live.session_id] = live
        cog.bot.api.create_softres_sheet_from_discord = AsyncMock(
            return_value=SoftresDiscordSheetCreated(
                code="abcd", sheet_url="https://sidequest-guild.com/softres/sheet/?id=abcd"
            )
        )
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog.open_softres_sheet(
            interaction, session_id=live.session_id, raid="hyjal-summit", reserves_per_player=2
        )

        assert live.softres is True
        assert live.sheet_url == "https://sidequest-guild.com/softres/sheet/?id=abcd"
        assert channel.overwrites[guild.default_role].speak is False  # listen-in applied
        assert any("sidequest-guild.com/softres/sheet" in message.content for message in channel.messages)
        assert "soft reserves are open" in interaction.followup.send.await_args.args[0].lower()

    async def test_already_linked_conflict_shows_the_existing_link(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog._groups[live.session_id] = live
        cog.bot.api.create_softres_sheet_from_discord = AsyncMock(side_effect=APIError(409, "already_linked"))
        cog.bot.api.get_softres_discord_group = AsyncMock(
            return_value=SimpleNamespace(
                code="abcd",
                title="x",
                sheet_url="https://sidequest-guild.com/softres/sheet/?id=abcd",
                speaker_discord_ids=[],
            )
        )
        interaction = _interaction(guild=guild, user=guild.members[0])

        await cog.open_softres_sheet(
            interaction, session_id=live.session_id, raid="hyjal-summit", reserves_per_player=2
        )

        assert live.softres is True
        assert "already open" in interaction.followup.send.await_args.args[0].lower()

    async def test_non_owner_refused(self) -> None:
        guild, channel, pug_role, _member_role, _officer_role = _listen_in_setup()
        cog = _make_cog(guild=guild)
        live = _live_group(channel_id=channel.id, pug_role_id=pug_role.id, owner_id=600)
        cog._groups[live.session_id] = live
        bystander = make_member(803, "bystander", [guild.roles[0]])
        interaction = _interaction(guild=guild, user=bystander)

        await cog.open_softres_sheet(
            interaction, session_id=live.session_id, raid="hyjal-summit", reserves_per_player=2
        )

        cog.bot.api.create_softres_sheet_from_discord.assert_not_awaited()
        assert "only the group's owner" in interaction.followup.send.await_args.args[0].lower()
