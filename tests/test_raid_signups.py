"""Raid signups in someone else's server, against the real API: posting, answering, the leader's menu, and reports."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sidequest_bot.api_client import APIUnavailableError
from sidequest_bot.lib.raid_signups import EMBED_LIMIT, FIELD_LIMIT, signup_embed
from sidequest_bot.plugins.raid_signups import (
    AssistantSelect,
    RaidSignupsCog,
    SignupButton,
    SpecSelect,
    signup_view,
)
from sidequest_common.models import Member, RaidSignup
from sidequest_common.schemas import (
    ROLE_SPECS,
    DiscordServerReport,
    RaidAnswer,
    RaidRole,
    RaidSignupAssistantView,
    RaidSignupPerson,
    RaidSignupPing,
    RaidSignupPost,
)
from sidequest_common.settings import WebSettings
from tests.fakes import make_channel, make_guild, make_member, make_role

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sidequest_bot.api_client import SideQuestAPI

pytestmark = [
    pytest.mark.filterwarnings("ignore:'count' is passed as positional argument:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:'asyncio.iscoroutinefunction':DeprecationWarning"),
]
"""Both come from inside discord.py."""

SITE_GUILD = WebSettings(_env_file=None).GUILD_ID
SERVER, CHANNEL = 777_000, 9001
LEADER, RAIDER, MANAGER = 501, 502, 503


@pytest.fixture
def server() -> MagicMock:
    everyone = make_role(1, "@everyone")
    organizers = make_role(8001, "Raid Leader")
    channel = make_channel(discord.TextChannel, CHANNEL, "signups")
    hidden = make_channel(discord.TextChannel, 9002, "officers")
    channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    hidden.permissions_for.return_value = discord.Permissions.none()
    members = [
        make_member(LEADER, "legs", [everyone, organizers]),
        make_member(RAIDER, "axel", [everyone]),
        make_member(MANAGER, "pure", [everyone], manage_guild=True),
    ]
    guild = make_guild([everyone, organizers], [channel, hidden], members)
    guild.id, guild.name, guild.icon = SERVER, "Pures Pugs", None
    guild.text_channels = [channel, hidden]
    guild.unavailable, guild.chunked = False, True
    return guild


@pytest.fixture
async def cog(api: SideQuestAPI, server: MagicMock) -> AsyncIterator[RaidSignupsCog]:
    bot = MagicMock()
    bot.api = api
    bot.all_guilds = [server]
    bot.get_guild = lambda guild_id: server if guild_id == SERVER else None
    cog = RaidSignupsCog(bot, http=AsyncMock())
    cog.guild_id = SITE_GUILD
    bot.get_cog.return_value = cog
    yield cog
    await cog.cog_unload()


@pytest.fixture
async def signup_id(api: SideQuestAPI, database_url: str) -> UUID:
    """A signup the site has queued, led by ``LEADER``."""
    report = DiscordServerReport(name="Pures Pugs", channels=[], roles=[], managers=[str(MANAGER)], organizers=[])
    await api.report_server(SERVER, report)
    engine = create_async_engine(database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        leader = Member(discord_id=LEADER, username="legs")
        session.add(leader)
        await session.flush()
        signup = RaidSignup(
            guild_id=SERVER,
            channel_id=CHANNEL,
            title="Pures Hyjal PUG",
            description="12/13 minimum",
            raid="hyjal-summit",
            loot="msos",
            starts_at=datetime.now(UTC) + timedelta(hours=4),
            duration_minutes=180,
            size=1,
            created_by=leader.id,
            leader_name="Legs",
        )
        session.add(signup)
        await session.commit()
        made = signup.id
    await engine.dispose()
    return made


def _click(cog: RaidSignupsCog, user_id: int, **permissions: bool) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = cog.bot
    interaction.user = SimpleNamespace(id=user_id, display_name=f"Raider {user_id}")
    interaction.permissions = discord.Permissions(**permissions)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _reply(interaction: MagicMock) -> tuple[str, list[Any]]:
    """What the person who clicked was told, and the controls that came with it."""
    call = interaction.followup.send.await_args
    assert call.kwargs["ephemeral"] is True
    view = call.kwargs["view"]
    return call.args[0], [] if view is discord.utils.MISSING else view.children


def _button(controls: list[Any], label: str) -> Any:
    return next(item for item in controls if getattr(item, "label", None) == label)


async def _settle(cog: RaidSignupsCog) -> None:
    while cog._showing:
        await asyncio.gather(*cog._showing.values())


async def _press(cog: RaidSignupsCog, signup_id: UUID, action: str, user_id: int = RAIDER, **perms: bool) -> MagicMock:
    interaction = _click(cog, user_id, **perms)
    await SignupButton(signup_id, action).callback(interaction)
    await _settle(cog)
    return interaction


async def _post(cog: RaidSignupsCog) -> None:
    await cog._post_loop.coro(cog)
    await _settle(cog)


def _fields(message: MagicMock) -> dict[str, str]:
    return {field.name: field.value for field in message.embeds[0].fields}


async def test_a_queued_signup_is_posted_once(cog: RaidSignupsCog, server: MagicMock, signup_id: UUID) -> None:
    await _post(cog)
    await _post(cog)
    [message] = server.get_channel(CHANNEL).messages
    assert message.embeds[0].title == "Pures Hyjal PUG"
    assert len(message.view.children) == 9
    saved = await cog.bot.api.get_signup(SITE_GUILD, signup_id)
    assert saved.message_id == str(message.id)


async def test_a_post_the_site_never_heard_about_is_not_posted_again(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(cog.bot.api, "set_signup_posted", AsyncMock(side_effect=APIUnavailableError(503, "down")))
        await _post(cog)
    await _post(cog)
    assert len(server.get_channel(CHANNEL).messages) == 1
    assert (await cog.bot.api.get_signup(SITE_GUILD, signup_id)).message_id is not None


async def test_a_post_discord_refuses_tells_the_leader_why(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID
) -> None:
    server.get_channel(CHANNEL).send.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    await _post(cog)
    saved = await cog.bot.api.get_signup(SITE_GUILD, signup_id)
    assert saved.post_error == "I'm not allowed to post in that channel."
    assert await cog.bot.api.list_pending_signups(SITE_GUILD) == []


async def test_signing_up_asks_the_spec_and_shows_on_the_post(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID
) -> None:
    await _post(cog)
    [message] = server.get_channel(CHANNEL).messages
    text, controls = _reply(await _press(cog, signup_id, "healer"))
    assert "What do you play?" in text
    [select] = [item for item in controls if isinstance(item, SpecSelect)]
    assert "`1` **Raider 502**" in _fields(message)["💚 Healer (1)"]

    select._values = ["druid:Restoration"]
    picked = _click(cog, RAIDER)
    await select.callback(picked)
    await _settle(cog)
    assert _reply(picked)[0] == "You're signed up as **Restoration Druid** (Healer)."
    [person] = (await cog.bot.api.get_signup(SITE_GUILD, signup_id)).people
    assert (person.wow_class, person.spec) == ("druid", "Restoration")


async def test_a_full_raid_says_you_are_on_the_bench(cog: RaidSignupsCog, server: MagicMock, signup_id: UUID) -> None:
    await _post(cog)
    await _press(cog, signup_id, "tank")
    text, _ = _reply(await _press(cog, signup_id, "tank", MANAGER))
    assert "on the **bench**" in text
    channel = server.get_channel(CHANNEL)
    assert "🪑 Bench (1)" in _fields(channel.messages[0])

    await _press(cog, signup_id, "absent")
    assert "`2` **Raider 503**" in _fields(channel.messages[0])["🛡️ Tank (1)"]
    for _ in range(2):
        await cog._due_loop.coro(cog)
    [ping] = [call for call in channel.send.await_args_list if call.args]
    assert ping.args[0].startswith(f"<@{MANAGER}>\nYou have a seat now")


@pytest.mark.parametrize("action", ["bench", "late", "tentative", "absent"])
async def test_every_other_answer_can_be_taken_back(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID, action: str
) -> None:
    await _post(cog)
    _, controls = _reply(await _press(cog, signup_id, action))
    [person] = (await cog.bot.api.get_signup(SITE_GUILD, signup_id)).people
    assert person.status == action

    undo = _click(cog, RAIDER)
    await _button(controls, "Take me off").callback(undo)
    await _settle(cog)
    assert _reply(undo)[0] == "You're off the signup."
    assert (await cog.bot.api.get_signup(SITE_GUILD, signup_id)).people == []


@pytest.mark.parametrize(
    ("user_id", "permissions", "leads"),
    [(LEADER, {}, True), (MANAGER, {"manage_guild": True}, True), (RAIDER, {}, False)],
)
async def test_only_the_leader_and_managers_get_leader_tools(
    cog: RaidSignupsCog, signup_id: UUID, user_id: int, permissions: dict[str, bool], *, leads: bool
) -> None:
    _, controls = _reply(await _press(cog, signup_id, "menu", user_id, **permissions))
    assert ("Close signups" in [item.label for item in controls]) is leads


async def test_the_leader_closes_and_cancels(cog: RaidSignupsCog, server: MagicMock, signup_id: UUID) -> None:
    await _post(cog)
    [message] = server.get_channel(CHANNEL).messages
    _, tools = _reply(await _press(cog, signup_id, "menu", LEADER))
    await _button(tools, "Close signups").callback(_click(cog, LEADER))
    await _settle(cog)
    assert len(message.view.children) == 1
    assert _reply(await _press(cog, signup_id, "tank"))[0] == "Signups are closed for this raid"

    asked = _click(cog, LEADER)
    await _button(tools, "Cancel the raid").callback(asked)
    assert not (await cog.bot.api.get_signup(SITE_GUILD, signup_id)).cancelled, "it asks before cancelling"
    sure = asked.response.send_message.await_args.kwargs["view"]
    await sure.children[0].callback(_click(cog, LEADER))
    await _settle(cog)
    assert message.view is None
    assert "cancelled" in message.embeds[0].description


async def test_a_ping_reaches_only_people_who_are_coming(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID
) -> None:
    await _press(cog, signup_id, "late")
    await _press(cog, signup_id, "tentative", MANAGER)
    _, tools = _reply(await _press(cog, signup_id, "menu", LEADER))
    ping = _button(tools, "Ping everyone coming")
    await ping.callback(_click(cog, LEADER))
    again = _click(cog, LEADER)
    await ping.callback(again)

    channel = server.get_channel(CHANNEL)
    pings = [call for call in channel.send.await_args_list if call.args]
    assert len(pings) == 1, "a second ping right away is refused"
    assert f"<@{RAIDER}>" in pings[0].args[0]
    assert f"<@{MANAGER}>" not in pings[0].args[0]
    allowed = pings[0].kwargs["allowed_mentions"]
    assert (allowed.everyone, allowed.roles) == (False, False)


async def _change_signup(database_url: str, **values: Any) -> None:
    engine = create_async_engine(database_url)
    async with engine.begin() as connection:
        await connection.execute(update(RaidSignup).values(**values))
    await engine.dispose()


async def test_a_full_role_says_so_and_shows_on_the_post(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID, database_url: str
) -> None:
    await _change_signup(database_url, size=10, max_tanks=1, max_dps=0)
    await _post(cog)
    [message] = server.get_channel(CHANNEL).messages
    await _press(cog, signup_id, "tank")
    assert "🛡️ **1**/1 · 💚 **0** · ⚔️ **0**/0" in message.embeds[0].description
    assert "Every tank spot is taken" in _reply(await _press(cog, signup_id, "tank", MANAGER))[0]
    assert "Every DPS spot is taken" in _reply(await _press(cog, signup_id, "ranged", LEADER))[0]
    late = _reply(await _press(cog, signup_id, "late", LEADER))[0]
    assert "If one opens up you'll get it" in late


async def test_the_leader_moves_people_from_discord(cog: RaidSignupsCog, server: MagicMock, signup_id: UUID) -> None:
    await _post(cog)
    channel = server.get_channel(CHANNEL)
    await _press(cog, signup_id, "tank")
    await _press(cog, signup_id, "late", MANAGER)

    async def move(number: int, place: str) -> str:
        _, tools = _reply(await _press(cog, signup_id, "menu", LEADER))
        asked = _click(cog, LEADER)
        await _button(tools, "Move people").callback(asked)
        [menu] = _reply(asked)[1]
        menu._values = [next(option.value for option in menu.options if option.label.startswith(f"{number}."))]
        chosen = _click(cog, LEADER)
        await menu.callback(chosen)
        places = chosen.response.send_message.await_args.kwargs["view"].children
        moved = _click(cog, LEADER)
        await _button(places, place).callback(moved)
        await _settle(cog)
        return _reply(moved)[0]

    assert await move(1, "Bench") == "**Raider 502**: Bench."
    await cog._due_loop.coro(cog)
    [ping] = [call.args[0] for call in channel.send.await_args_list if call.args]
    assert ping.startswith(f"<@{RAIDER}>\nThe raid leader moved you to the bench.")
    assert "🪑 Bench (2)" in _fields(channel.messages[0])
    assert "The raid leader put you on the **bench**" in _reply(await _press(cog, signup_id, "tank"))[0]
    assert await move(2, "Healer") == "**Raider 503**: Healer."


async def test_the_leader_picks_assistants_who_get_their_own_menu(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID
) -> None:
    await _post(cog)
    [message] = server.get_channel(CHANNEL).messages

    async def pick(*people: SimpleNamespace) -> tuple[AssistantSelect, str]:
        _, tools = _reply(await _press(cog, signup_id, "menu", LEADER))
        asked = _click(cog, LEADER)
        await _button(tools, "Assistants").callback(asked)
        [select] = _reply(asked)[1]
        select._values = list(people)
        saved = _click(cog, LEADER)
        await select.callback(saved)
        await _settle(cog)
        return select, _reply(saved)[0]

    helper = SimpleNamespace(id=RAIDER, display_name="Pure*Slav", bot=False)
    robot = SimpleNamespace(id=1, display_name="Beep", bot=True)
    assert (await pick(helper, robot))[1] == "Assistants: **Pure\\*Slav**."
    assert "🚩 Legs with Pure\\*Slav" in message.embeds[0].description

    text, tools = _reply(await _press(cog, signup_id, "menu", RAIDER))
    assert "assistant tools" in text
    labels = [item.label for item in tools]
    assert labels == ["Web view", "Move people", "Close signups", "Ping everyone coming", "Take me off"]
    closed = _click(cog, RAIDER)
    await _button(tools, "Close signups").callback(closed)
    assert _reply(closed)[0] == "Signups are closed."

    select, said = await pick()
    assert [value.id for value in select.default_values] == [RAIDER], "who helps now is already picked"
    assert said == "This raid has no assistants now."


async def test_the_biggest_signup_fits_the_leaders_menus(cog: RaidSignupsCog, signup_id: UUID) -> None:
    cog.bot.api = SimpleNamespace(get_signup=AsyncMock(return_value=_big_raid(100)))
    asked = _click(cog, LEADER)
    await cog._ask_who(asked, signup_id)
    menus = _reply(asked)[1]
    assert len(menus) <= 5
    options = [option for menu in menus for option in menu.options]
    assert all(len(menu.options) <= 25 and len(menu.placeholder) <= 150 for menu in menus)
    assert all(len(option.label) <= 100 for option in options)
    assert len({option.value for option in options}) == len(options)


async def test_a_reminder_pings_everyone_coming_once(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID, database_url: str
) -> None:
    await _post(cog)
    await _press(cog, signup_id, "healer")
    now = datetime.now(UTC)
    await _change_signup(database_url, starts_at=now + timedelta(minutes=30), remind_at=now)
    for _ in range(2):
        await cog._due_loop.coro(cog)
    channel = server.get_channel(CHANNEL)
    [ping] = [call for call in channel.send.await_args_list if call.args]
    assert ping.args[0].startswith(f"<@{RAIDER}>\n**Pures Hyjal PUG** starts <t:")
    assert (ping.kwargs["allowed_mentions"].everyone, ping.kwargs["allowed_mentions"].roles) == (False, False)
    [link] = ping.kwargs["view"].children
    assert link.url.endswith(f"/{SERVER}/{CHANNEL}/{channel.messages[0].id}")


async def test_a_channel_that_refuses_a_ping_does_not_hold_up_the_others(cog: RaidSignupsCog) -> None:
    def ping(channel_id: str) -> RaidSignupPing:
        signup = _big_raid(1).model_copy(update={"server_id": str(SERVER), "channel_id": channel_id})
        return RaidSignupPing(kind="reminder", signup=signup, discord_ids=[str(number) for number in range(100)])

    refused, fine = MagicMock(), MagicMock()
    refused.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    fine.send = AsyncMock()
    cog._channel = lambda _server, channel: {"1": refused, "2": None, "3": fine}[channel]
    cog.bot.api = SimpleNamespace(take_signup_pings=AsyncMock(return_value=[ping("1"), ping("2"), ping("3")]))
    await cog._due_loop.coro(cog)
    sent = [call.args[0] for call in fine.send.await_args_list]
    assert sum(text.count("<@") for text in sent) == 100
    assert all(len(text) <= 2000 for text in sent)


@pytest.mark.parametrize(("label", "left"), [("Cancel just this one", 7), ("Cancel and stop repeating", 0)])
async def test_cancelling_a_repeating_raid_asks_about_the_next_ones(
    cog: RaidSignupsCog, server: MagicMock, signup_id: UUID, database_url: str, label: str, left: int
) -> None:
    await _change_signup(database_url, repeat_days=7, timezone="America/Chicago")
    await _post(cog)
    assert "🔁 Every week" in server.get_channel(CHANNEL).messages[0].embeds[0].description
    _, tools = _reply(await _press(cog, signup_id, "menu", LEADER))
    asked = _click(cog, LEADER)
    await _button(tools, "Cancel the raid").callback(asked)
    choices = asked.response.send_message.await_args.kwargs["view"].children
    await _button(choices, label).callback(_click(cog, LEADER))
    await _settle(cog)
    saved = await cog.bot.api.get_signup(SITE_GUILD, signup_id)
    assert (saved.cancelled, saved.repeat_days) == (True, left)


async def test_the_site_learns_who_may_post_and_where(cog: RaidSignupsCog, server: MagicMock) -> None:
    sent: list[DiscordServerReport] = []
    settings = SimpleNamespace(organizer_role_ids=["8001"])

    async def report_server(_guild_id: int, report: DiscordServerReport) -> Any:
        sent.append(report)
        return settings

    cog.bot.api = SimpleNamespace(report_server=report_server)
    await cog.report(server)
    assert [channel.name for channel in sent[-1].channels] == ["signups"]
    assert [role.name for role in sent[-1].roles] == ["Raid Leader"]
    assert (sent[-1].managers, sent[-1].organizers) == ([str(MANAGER)], [str(LEADER)])

    count = len(sent)
    await cog.report(server)
    assert len(sent) == count + 1, "with the roles known, one report is enough"


def _big_raid(people: int) -> RaidSignupPost:
    now = datetime.now(UTC)
    choices = [(role, *pick) for role, picks in ROLE_SPECS.items() for pick in picks]
    everyone = []
    for number in range(people):
        role, wow_class, spec = choices[number % len(choices)]
        status = RaidAnswer.GOING if number < 40 else RaidAnswer.BENCH
        person = RaidSignupPerson(
            id=uuid4(), number=number + 1, name="W" * 32, status=status, role=role, wow_class=wow_class, spec=spec
        )
        everyone.append(person)
    return RaidSignupPost(
        id=uuid4(),
        server_id="1",
        server_name="x",
        title="T" * 100,
        description="d" * 1000,
        raid="onyxias-lair",
        raid_name="Onyxia's Lair",
        loot="softres",
        softres_code="abcdefgh",
        starts_at=now,
        ends_at=now + timedelta(hours=3),
        size=40,
        max_tanks=2,
        max_healers=10,
        max_dps=28,
        pull_reviews=False,
        leader_name="Legs",
        assistants=[RaidSignupAssistantView(id=uuid4(), name="W" * 32, person_id=None) for _ in range(10)],
        closed=False,
        cancelled=False,
        message_url=None,
        post_error=None,
        people=everyone,
        channel_id="1",
        message_id=None,
        version=1,
        leader_id="1",
        attending_ids=[],
        url="https://sidequest-guild.com/signups/?id=" + "x" * 36,
        softres_url="https://sidequest-guild.com/softres/sheet/?id=abcdefgh",
        raids_url="https://sidequest-guild.com/servers/raids/?id=" + "x" * 36,
    )


@pytest.mark.parametrize("people", [0, 40, 100])
def test_the_biggest_signup_fits_discords_limits(people: int) -> None:
    signup = _big_raid(people)
    names = {f"spec_{c}_{s.lower().replace(' ', '_')}" for picks in ROLE_SPECS.values() for c, s in picks}
    icons = {name: _Icon(name) for name in names}
    embed = signup_embed(signup, icons)  # ty: ignore[invalid-argument-type]
    assert len(embed) <= EMBED_LIMIT
    assert len(embed.fields) <= 25
    assert all(1 <= len(field.value or "") <= FIELD_LIMIT for field in embed.fields)
    assert f"[All raids]({signup.raids_url})" in (embed.fields[-1].value or "")
    no_page = signup_embed(signup.model_copy(update={"raids_url": None}), icons)  # ty: ignore[invalid-argument-type]
    assert "All raids" not in (no_page.fields[-1].value or "")
    assert len({item.custom_id for item in signup_view(signup).children}) == 9  # ty: ignore[possibly-unbound-attribute]


async def test_missing_icons_are_made_once_and_a_bad_one_is_skipped(cog: RaidSignupsCog) -> None:
    fury, arms = "spec_warrior_fury", "spec_warrior_arms"
    cog.bot.fetch_application_emojis = AsyncMock(return_value=[_Icon(fury)])

    async def create(*, name: str, image: bytes) -> _Icon:
        if name == "class_mage":
            raise discord.HTTPException(MagicMock(status=400), "Invalid image")
        assert image
        return _Icon(name)

    cog.bot.create_application_emoji = AsyncMock(side_effect=create)
    specs = [{"name": "Fury", "icon_url": "https://x/fury.jpg"}, {"name": "Arms", "icon_url": "https://x/arms.jpg"}]
    catalog = MagicMock(json=lambda: [{"class": "warrior", "specs": specs}])
    picture = MagicMock(is_success=True, content=b"jpg")
    cog._http.get = AsyncMock(side_effect=lambda url: catalog if url.endswith("/classes") else picture)

    await cog.load_emoji()
    made = [call.kwargs["name"] for call in cog.bot.create_application_emoji.await_args_list]
    assert fury not in made
    assert made.count(arms) == 1
    assert len([name for name in made if name.startswith("class_")]) == 9
    assert {fury, arms, "class_warrior"} <= cog.emoji.keys()
    assert "class_mage" not in cog.emoji


class _Icon:
    """A custom emoji as it's written in a message."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return f"<:{self.name}:1564671275316543508>"


def test_every_role_has_a_picker_discord_accepts() -> None:
    for role in RaidRole:
        assert 1 <= len(ROLE_SPECS[role]) <= 25
