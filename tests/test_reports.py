"""Member reports: filing one opens a private thread and an alert; officers claim, act and close from the alert."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from sidequest_bot.api_client import SideQuestAPI  # pytest resolves fixture annotations at runtime
from sidequest_bot.plugins import reports
from sidequest_bot.plugins.moderation import ModerationCog
from sidequest_bot.plugins.reports import (
    MAKE_REPORT_CUSTOM_ID,
    PANEL_TITLE,
    CloseReportModal,
    ReportActionButton,
    ReportsCog,
)
from sidequest_common.schemas import CaseAction
from sidequest_common.settings import WebSettings
from tests import fakes
from tests.fakes import make_member, make_role, named, sidequest_server

GUILD_ID = 1


@pytest.fixture
def guild() -> Mock:
    server = sidequest_server()
    bot_role = make_role(999, "Game Master")
    server.roles.append(bot_role)
    for position, role in enumerate(server.roles):
        role.position = position
    server.me = make_member(fakes.BOT_USER_ID, "game master", [server.roles[0], bot_role])
    for member in server.members:
        member.top_role = max(member.roles, key=lambda role: role.position)
    return server


def _make_cog(guild: Mock, api: SideQuestAPI) -> ReportsCog:
    cog = ReportsCog.__new__(ReportsCog)
    now = [1000.0]
    cog._clock = lambda: now[0]
    cog._last_report_at = {}
    moderation = ModerationCog.__new__(ModerationCog)
    cog.bot = SimpleNamespace(
        api=api,
        user=SimpleNamespace(id=fakes.BOT_USER_ID),
        get_guild=lambda gid: guild if gid == guild.id else None,
        send_log=AsyncMock(),
        fetch_user=AsyncMock(),
    )
    cog.bot.get_cog = {"ModerationCog": moderation, "ReportsCog": cog}.get
    moderation.bot = cog.bot
    return cog


def _interaction(guild: Mock, user: Mock, cog: ReportsCog, *, message: object = None) -> Mock:
    interaction = Mock()
    interaction.guild = guild
    interaction.user = user
    interaction.message = message
    interaction.client = cog.bot
    interaction.followup.send = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.defer = AsyncMock()
    return interaction


async def _file(
    cog: ReportsCog, guild: Mock, *, reporter: str, about: str | None, details: str = "Spammed my DMs."
) -> Mock:
    user = named(guild.members, reporter)
    interaction = _interaction(guild, user, cog)
    await cog.open_report(
        interaction,
        about=named(guild.members, about) if about is not None else None,
        details=details,
        message=None,
    )
    return interaction


def _alert(guild: Mock) -> Mock:
    return named(guild.channels, "moderator-only").messages[-1]


def _buttons(message: Mock) -> dict[str, discord.ui.Button]:
    return {item.label: item for item in message.view.children if isinstance(item, discord.ui.Button)} | {
        item.item.label: item.item for item in message.view.children if isinstance(item, discord.ui.DynamicItem)
    }


class TestOpenReport:
    async def test_opens_a_private_thread_with_the_reporter_and_officers_and_alerts_them(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)

        interaction = await _file(cog, guild, reporter="alex", about="stranger")

        (case,) = await api.list_cases(GUILD_ID)
        assert (case.action, case.status, case.reporter_id, case.user_id) == (CaseAction.REPORT, "open", 204, 206)
        (thread,) = guild.threads
        assert thread.name == f"Report #{case.case_number}"
        assert thread.created_with["type"] is discord.ChannelType.private_thread
        assert thread.created_with["invitable"] is False
        # The reporter, both Quest Masters and the Quest Guide; never the other members.
        assert sorted(thread.member_ids) == [201, 202, 203, 204]
        assert case.thread_id == thread.id
        alert = _alert(guild)
        assert alert.embeds[0].title == f"Report #{case.case_number}"
        buttons = _buttons(alert)
        assert not any(buttons[label].disabled for label in ("Claim", "Close", "Warn", "Timeout", "Kick", "Ban"))
        assert buttons["Open thread"].url.endswith(f"/{GUILD_ID}/{thread.id}")
        assert thread.mention in interaction.followup.send.await_args.args[0]

    async def test_a_second_report_inside_the_cooldown_is_refused_without_a_case(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        interaction = _interaction(guild, named(guild.members, "alex"), cog)

        await cog.open_report(interaction, about=None, details="One more thing to add.", message=None)

        assert len(await api.list_cases(GUILD_ID)) == 1
        assert "post in its thread" in interaction.followup.send.await_args.args[0]

    async def test_a_report_naming_no_one_disables_the_member_actions(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)

        await _file(cog, guild, reporter="alex", about=None)

        (case,) = await api.list_cases(GUILD_ID)
        assert case.user_id is None
        buttons = _buttons(_alert(guild))
        assert all(buttons[label].disabled for label in ("Warn", "Timeout", "Kick", "Ban"))
        assert not buttons["Close"].disabled

    async def test_reporting_yourself_is_refused(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)

        interaction = await _file(cog, guild, reporter="alex", about="alex")

        assert await api.list_cases(GUILD_ID) == []
        assert guild.threads == []
        assert "yourself" in interaction.followup.send.await_args.args[0]


class TestHandling:
    async def test_closing_tells_the_reporter_locks_the_thread_and_leaves_only_the_thread_link(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        alert = _alert(guild)
        lyra = named(guild.members, "lyra")

        await cog.close_report(_interaction(guild, lyra, cog, message=alert), report.case_number, "We spoke to them.")

        closed = await api.get_case(GUILD_ID, report.case_number)
        assert (closed.status, closed.resolution, closed.moderator_id) == ("closed", "We spoke to them.", lyra.id)
        (thread,) = guild.threads
        assert "We spoke to them." in thread.messages[-1].content
        assert thread.archived
        assert thread.locked
        assert list(_buttons(alert)) == ["Open thread"]

    async def test_a_warning_from_a_report_is_its_own_linked_case_and_claims_the_report(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        alert = _alert(guild)
        coffee = named(guild.members, "coffee")
        interaction = _interaction(guild, coffee, cog, message=alert)

        await cog.act_on_report(interaction, report.case_number, CaseAction.WARN, "Keep it civil.", None)

        warn, _ = await api.list_cases(GUILD_ID)
        assert (warn.action, warn.user_id, warn.moderator_id, warn.report_number) == (
            CaseAction.WARN,
            206,
            coffee.id,
            report.case_number,
        )
        assert (await api.get_case(GUILD_ID, report.case_number)).moderator_id == coffee.id
        actions = next(field.value for field in alert.embeds[0].fields if field.name == "Actions")
        assert f"Case #{warn.case_number}: warn" in actions
        named(guild.members, "stranger").send.assert_awaited_once()

    async def test_someone_who_isnt_an_officer_cant_use_the_alert(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        interaction = _interaction(guild, named(guild.members, "wanderer"), cog, message=_alert(guild))

        await ReportActionButton(report.case_number, "claim").callback(interaction)

        assert "Only Quest Masters and Quest Guides" in interaction.response.send_message.await_args.args[0]
        assert (await api.get_case(GUILD_ID, report.case_number)).moderator_id is None


class TestThreadCloseButton:
    async def test_the_reporter_closes_their_own_report_from_the_thread(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        first_post = thread.messages[0]
        (button,) = first_post.view.children
        alex = named(guild.members, "alex")
        interaction = _interaction(guild, alex, cog, message=first_post)

        await button.callback(interaction)

        closed = await api.get_case(GUILD_ID, report.case_number)
        assert (closed.status, closed.resolution, closed.moderator_id) == ("closed", "Closed by the reporter.", None)
        assert f"{alex.mention} closed this report" in thread.messages[-1].content
        assert thread.locked
        assert first_post.view.children == []
        assert first_post.embeds[0].title == f"Report #{report.case_number}"
        assert list(_buttons(_alert(guild))) == ["Open thread"]
        interaction.response.send_modal.assert_not_called()

    async def test_an_officer_gets_the_closing_note_form_and_anyone_else_is_turned_away(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        (button,) = thread.messages[0].view.children
        officer = _interaction(guild, named(guild.members, "lyra"), cog, message=thread.messages[0])
        stranger = _interaction(guild, named(guild.members, "wanderer"), cog, message=thread.messages[0])

        await button.callback(officer)
        await button.callback(stranger)

        assert isinstance(officer.response.send_modal.await_args.args[0], CloseReportModal)
        assert "Only the person who made this report" in stranger.response.send_message.await_args.args[0]
        assert (await api.get_case(GUILD_ID, report.case_number)).status == "open"


class TestPanel:
    async def test_pins_the_panel_in_rules_and_lets_people_post_only_in_their_threads(
        self, guild: Mock, api: SideQuestAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(reports, "_web_settings", lambda: WebSettings(_env_file=None, GUILD_ID=guild.id))
        rules = named(guild.channels, "rules")
        gate = named(guild.roles, "At the Gate")
        rules.overwrites[guild.default_role] = discord.PermissionOverwrite(send_messages=False, add_reactions=False)
        rules.overwrites[gate] = discord.PermissionOverwrite(view_channel=True, send_messages_in_threads=False)
        channel_count = len(guild.channels)
        cog = _make_cog(guild, api)

        await cog._sync_loop.coro(cog)

        assert len(guild.channels) == channel_count
        everyone = rules.overwrites[guild.default_role]
        assert (everyone.send_messages, everyone.add_reactions) == (False, False)
        assert everyone.send_messages_in_threads is True
        assert everyone.create_public_threads is False
        assert everyone.create_private_threads is False
        assert rules.overwrites[gate].send_messages_in_threads is None
        assert rules.overwrites[gate].view_channel is True
        (panel,) = rules.messages
        assert panel.pinned
        assert panel.embeds[0].title == PANEL_TITLE
        assert [item.item.custom_id for item in panel.view.children] == [MAKE_REPORT_CUSTOM_ID]

        rules.set_permissions.reset_mock()
        await cog._sync_loop.coro(cog)

        rules.set_permissions.assert_not_called()
        assert len(rules.messages) == 1
