"""Unit tests for the soft-reserves one-click Discord PUG group: pure logic, the poll loop, and hold_until teardown.

The site side (sheets, the discord-requests routes) comes from the uncommitted website changes this feature pairs
with; requests are seeded directly into the shared test database since the bot has no reachable route to create a
sheet itself (that's a signed-in site member action, not a guild-bot one).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from sidequest_bot.api_client import APIError, SideQuestAPI
from sidequest_bot.plugins.group_finder import (
    SOFTRES_HOLD_MAX_HOURS,
    SOFTRES_HOLD_MINUTES_AFTER_START,
    SOFTRES_HOLD_MINUTES_DEFAULT,
    SOFTRES_NOT_FOUND_RETRY,
    SOFTRES_NOT_IN_SERVER_MESSAGE,
    GroupFinderCog,
    _lfg_category_channel,
    _softres_setup_error,
    should_tear_down,
    softres_group_message,
    softres_hold_until,
)
from sidequest_common.models import Member as MemberRow
from sidequest_common.models import SoftresSheet as SoftresSheetRow
from sidequest_common.schemas import EventKind, SoftresDiscordRequest
from sidequest_common.settings import WebSettings
from tests.fakes import make_channel, make_guild, make_member, make_role

GUILD_ID = WebSettings(_env_file=None).GUILD_ID


def _request(**overrides: object) -> SoftresDiscordRequest:
    base: dict[str, object] = {
        "code": "abcd1234",
        "title": "Onyxia PUG",
        "raid_name": "Onyxia's Lair",
        "raid_size": 40,
        "reserves_per_player": 2,
        "starts_at": None,
        "sheet_url": "https://sidequest-guild.com/softres/sheet/?id=abcd1234",
        "requester_discord_id": "501",
        "requested_at": datetime.now(UTC),
    }
    base.update(overrides)
    return SoftresDiscordRequest.model_validate(base)


class TestSoftresHoldUntil:
    def test_upcoming_start_within_a_day_holds_30_minutes_past_it(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        starts_at = now + timedelta(hours=2)
        assert softres_hold_until(starts_at, now) == starts_at + timedelta(minutes=SOFTRES_HOLD_MINUTES_AFTER_START)

    def test_no_start_time_holds_the_default_hour(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        assert softres_hold_until(None, now) == now + timedelta(minutes=SOFTRES_HOLD_MINUTES_DEFAULT)

    def test_start_already_passed_holds_the_default_hour(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        got = softres_hold_until(now - timedelta(minutes=5), now)
        assert got == now + timedelta(minutes=SOFTRES_HOLD_MINUTES_DEFAULT)

    def test_start_more_than_a_day_out_holds_the_default_hour(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        starts_at = now + timedelta(hours=SOFTRES_HOLD_MAX_HOURS, minutes=1)
        assert softres_hold_until(starts_at, now) == now + timedelta(minutes=SOFTRES_HOLD_MINUTES_DEFAULT)


class TestSoftresGroupMessage:
    def test_includes_owner_raid_and_sheet_link(self) -> None:
        message = softres_group_message(_request(reserves_per_player=3), "<@501>", listen_in=False)
        assert "<@501>" in message
        assert "Onyxia's Lair" in message
        assert "Reserve up to 3 items" in message
        assert "https://sidequest-guild.com/softres/sheet/?id=abcd1234" in message

    def test_singular_reserve_count(self) -> None:
        message = softres_group_message(_request(reserves_per_player=1), "<@501>", listen_in=False)
        assert "Reserve up to 1 item:" in message

    def test_includes_start_time_when_known(self) -> None:
        starts_at = datetime(2026, 3, 1, 20, 0, tzinfo=UTC)
        message = softres_group_message(_request(starts_at=starts_at), "<@501>", listen_in=False)
        assert f"<t:{int(starts_at.timestamp())}:F>" in message

    def test_omits_start_time_when_unknown(self) -> None:
        message = softres_group_message(_request(starts_at=None), "<@501>", listen_in=False)
        assert "<t:" not in message

    def test_listen_in_adds_a_line(self) -> None:
        message = softres_group_message(_request(), "<@501>", listen_in=True)
        assert "Guildies can join to listen; the raid's players can talk." in message

    def test_no_listen_in_omits_the_line(self) -> None:
        message = softres_group_message(_request(), "<@501>", listen_in=False)
        assert "Guildies can join to listen" not in message


class TestShouldTearDownWithHoldUntil:
    def test_hold_until_in_the_future_blocks_teardown_even_long_empty(self) -> None:
        now = datetime.now(UTC)
        assert should_tear_down(now - timedelta(hours=1), now, hold_until=now + timedelta(minutes=5)) is False

    def test_hold_until_in_the_past_falls_back_to_the_grace_period(self) -> None:
        now = datetime.now(UTC)
        assert should_tear_down(now - timedelta(seconds=200), now, hold_until=now - timedelta(minutes=1)) is True

    def test_no_hold_until_behaves_as_before(self) -> None:
        now = datetime.now(UTC)
        assert should_tear_down(now - timedelta(seconds=200), now, hold_until=None) is True


class TestSoftresSetupError:
    def test_missing_category_names_the_lfg_channel(self) -> None:
        error = _softres_setup_error(None, 999)
        assert error is not None
        assert "#lfg" in error

    def test_missing_pug_role_names_the_pugrole_command(self) -> None:
        category = MagicMock(spec=discord.CategoryChannel)
        error = _softres_setup_error(category, None)
        assert error is not None
        assert "pugrole" in error

    def test_both_set_is_ready(self) -> None:
        category = MagicMock(spec=discord.CategoryChannel)
        assert _softres_setup_error(category, 999) is None


class TestLfgCategoryChannel:
    def test_returns_none_when_not_configured(self) -> None:
        guild = make_guild([make_role(1, "@everyone")], [], [])
        assert _lfg_category_channel(guild, SimpleNamespace(lfg_channel_id=None)) is None

    def test_returns_the_text_channels_category(self) -> None:
        category = make_channel(discord.CategoryChannel, 10, "lfg-category")
        lfg = make_channel(discord.TextChannel, 11, "lfg", category=category)
        guild = make_guild([make_role(1, "@everyone")], [category, lfg], [])
        assert _lfg_category_channel(guild, SimpleNamespace(lfg_channel_id=11)) is category

    def test_returns_none_when_the_lfg_channel_has_no_category(self) -> None:
        lfg = make_channel(discord.TextChannel, 11, "lfg")
        guild = make_guild([make_role(1, "@everyone")], [lfg], [])
        assert _lfg_category_channel(guild, SimpleNamespace(lfg_channel_id=11)) is None


# --- Integration: the poll loop against the real in-process API --------------------------------------------------


async def _seed_request(
    database_url: str,
    *,
    code: str = "abcd1234",
    discord_id: int = 501,
    title: str = "Onyxia PUG",
    starts_at: datetime | None = None,
    reserves_per_player: int = 2,
) -> None:
    engine = create_async_engine(database_url)
    async with AsyncSession(engine) as session:
        member = MemberRow(discord_id=discord_id, username="requester")
        session.add(member)
        await session.flush()
        session.add(
            SoftresSheetRow(
                code=code,
                raid="onyxias-lair",
                title=title,
                starts_at=starts_at,
                reserves_per_player=reserves_per_player,
                created_by=member.id,
                discord_status="requested",
                discord_requested_at=datetime.now(UTC),
                discord_requested_by=member.id,
            )
        )
        await session.commit()
    await engine.dispose()


async def _sheet_discord_fields(database_url: str, code: str) -> SimpleNamespace:
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                select(
                    SoftresSheetRow.discord_status,
                    SoftresSheetRow.discord_invite_url,
                    SoftresSheetRow.discord_channel_id,
                    SoftresSheetRow.discord_session_id,
                    SoftresSheetRow.discord_error,
                ).where(SoftresSheetRow.code == code)
            )
        ).one()
    await engine.dispose()
    return SimpleNamespace(
        status=row.discord_status,
        invite_url=row.discord_invite_url,
        channel_id=row.discord_channel_id,
        session_id=row.discord_session_id,
        error=row.discord_error,
    )


def _lfg_setup(*, pug_role_id: int | None = 777) -> tuple[MagicMock, SimpleNamespace]:
    """A guild with a PUG role and an ``#lfg`` channel in a category, plus its matching ``GuildConfig``."""
    everyone = make_role(1, "@everyone")
    roles = [everyone] + ([make_role(pug_role_id, "PUG")] if pug_role_id is not None else [])
    category = make_channel(discord.CategoryChannel, 10, "voice-channels")
    lfg = make_channel(discord.TextChannel, 11, "lfg", category=category)
    lfg.get_partial_message = MagicMock(return_value=SimpleNamespace(edit=AsyncMock(), delete=AsyncMock()))
    category.channels = [lfg]
    guild = make_guild(roles, [category, lfg], [])
    guild.id = GUILD_ID
    config = SimpleNamespace(lfg_channel_id=11, pug_role_id=pug_role_id)
    return guild, config


def _make_cog(*, api: SideQuestAPI, guild: MagicMock, config: SimpleNamespace) -> GroupFinderCog:
    cog = GroupFinderCog.__new__(GroupFinderCog)
    cog.bot = SimpleNamespace(
        api=api,
        http=SimpleNamespace(
            request=AsyncMock(return_value={"code": "invitecode"}), delete_invite=AsyncMock(return_value=None)
        ),
        configs=SimpleNamespace(get=AsyncMock(return_value=config)),
        guilds=[guild],
        get_guild=lambda gid: guild if gid == guild.id else None,
    )
    cog._groups = {}
    cog._recovered_guild_ids = set()
    cog._card_debounce = {}
    cog._spawn_lock = asyncio.Lock()
    cog._pug_orphan_since = {}
    cog._pug_kick_forbidden_warned = set()
    cog._softres_not_site_guild_ids = {}
    cog._softres_inflight = set()
    cog._softres_handled = {}
    cog._softres_group_cache = {}
    return cog


class TestSoftresPollLoop:
    async def test_request_opens_a_group_and_acks_ready(self, api: SideQuestAPI, database_url: str) -> None:
        await _seed_request(database_url, discord_id=501)
        guild, config = _lfg_setup()
        requester = make_member(501, "leader", [guild.roles[0]])
        guild.members.append(requester)
        cog = _make_cog(api=api, guild=guild, config=config)

        await cog._softres_poll_loop.coro(cog)

        fields = await _sheet_discord_fields(database_url, "abcd1234")
        assert fields.status == "ready"
        assert fields.error is None
        assert fields.invite_url == "https://discord.gg/invitecode"
        assert fields.channel_id is not None
        assert fields.session_id is not None
        (live,) = cog._groups.values()
        assert live.kind == EventKind.RAID
        assert live.display_name == "Onyxia PUG"
        assert live.owner_id == 501
        assert live.pug_role_id is not None
        assert live.pug_role_id != 777  # the group's own temporary role, not the guild's
        channel = guild.get_channel(live.channel_id)
        assert any("Onyxia's Lair" in message.content for message in channel.messages if message.content)

    async def test_requester_not_in_server_acks_failed(self, api: SideQuestAPI, database_url: str) -> None:
        await _seed_request(database_url, discord_id=999)
        guild, config = _lfg_setup()
        guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Member"))
        cog = _make_cog(api=api, guild=guild, config=config)

        await cog._softres_poll_loop.coro(cog)

        fields = await _sheet_discord_fields(database_url, "abcd1234")
        assert fields.status == "failed"
        assert fields.error == SOFTRES_NOT_IN_SERVER_MESSAGE
        assert cog._groups == {}

    async def test_missing_pug_role_config_acks_failed(self, api: SideQuestAPI, database_url: str) -> None:
        await _seed_request(database_url, discord_id=501)
        guild, config = _lfg_setup(pug_role_id=None)
        requester = make_member(501, "leader", [guild.roles[0]])
        guild.members.append(requester)
        cog = _make_cog(api=api, guild=guild, config=config)

        await cog._softres_poll_loop.coro(cog)

        fields = await _sheet_discord_fields(database_url, "abcd1234")
        assert fields.status == "failed"
        assert fields.error is not None
        assert "pugrole" in fields.error
        assert cog._groups == {}

    async def test_a_404_guild_is_skipped_for_a_while_then_asked_again(
        self, api: SideQuestAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guild, config = _lfg_setup()
        guild.id = GUILD_ID + 1  # not the site guild: the real API 404s list_discord_requests for it
        cog = _make_cog(api=api, guild=guild, config=config)
        lister = AsyncMock(wraps=api.list_softres_discord_requests)
        monkeypatch.setattr(api, "list_softres_discord_requests", lister)

        await cog._softres_poll_loop.coro(cog)
        await cog._softres_poll_loop.coro(cog)
        assert lister.await_count == 1, "skipped right after a 404"

        # A 404 can also mean the site hasn't deployed the route yet, so it's asked again later.
        cog._softres_not_site_guild_ids[guild.id] -= SOFTRES_NOT_FOUND_RETRY
        await cog._softres_poll_loop.coro(cog)
        assert lister.await_count == 2, "asked again once the retry window passes"

    async def test_a_failed_ack_never_opens_a_second_group(
        self, api: SideQuestAPI, database_url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_request(database_url, discord_id=501)
        guild, config = _lfg_setup()
        guild.members.append(make_member(501, "leader", [guild.roles[0]]))
        cog = _make_cog(api=api, guild=guild, config=config)
        monkeypatch.setattr(api, "ack_softres_discord_request", AsyncMock(side_effect=APIError(503, "down")))

        await cog._softres_poll_loop.coro(cog)
        await cog._softres_poll_loop.coro(cog)  # the site still lists it as requested

        assert len(cog._groups) == 1


class TestSoftresHoldUntilTeardown:
    async def test_hold_until_keeps_an_empty_group_past_grace_then_tears_down_after(
        self, api: SideQuestAPI, database_url: str
    ) -> None:
        now = datetime.now(UTC)
        await _seed_request(database_url, discord_id=501, starts_at=now + timedelta(minutes=10))
        guild, config = _lfg_setup()
        requester = make_member(501, "leader", [guild.roles[0]])
        guild.members.append(requester)
        cog = _make_cog(api=api, guild=guild, config=config)
        await cog._softres_poll_loop.coro(cog)
        (live,) = cog._groups.values()
        assert live.hold_until is not None
        assert live.hold_until > now

        # Sat empty well past the normal grace period, but still inside the hold: must survive.
        live.empty_since = now - timedelta(hours=1)
        await cog._teardown_tick.coro(cog)
        assert live.session_id in cog._groups

        # The hold has lapsed: the next tick tears it down like any other empty group.
        live.hold_until = now - timedelta(seconds=1)
        await cog._teardown_tick.coro(cog)
        assert live.session_id not in cog._groups
