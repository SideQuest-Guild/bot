"""Member reports: filing one opens a private thread and an alert; officers claim, act and close from the alert."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from sidequest_bot.api_client import APIError, SideQuestAPI  # pytest resolves fixture annotations at runtime
from sidequest_bot.plugins import reports
from sidequest_bot.plugins.moderation import ModerationCog
from sidequest_bot.plugins.reports import (
    AUTO_CLOSE_AFTER_PROMPT,
    IDLE_PROMPT_AFTER,
    IDLE_PROMPT_TITLE,
    MAKE_REPORT_CUSTOM_ID,
    PANEL_TITLE,
    AskSideButton,
    CloseReportModal,
    IdlePromptButton,
    ReportActionButton,
    ReportsCog,
    ResponseCloseButton,
    report_member,
)
from sidequest_common.models import ModCase, ModCaseAttachment, ModCaseMessage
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
    cog._tracked_threads = {}
    moderation = ModerationCog.__new__(ModerationCog)
    cog.bot = SimpleNamespace(
        api=api,
        user=SimpleNamespace(id=fakes.BOT_USER_ID),
        get_guild=lambda gid: guild if gid == guild.id else None,
        get_channel=lambda cid: next((t for t in guild.threads if t.id == cid), None),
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
        assert list(_buttons(alert)) == ["Open thread", "Incident"]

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
        assert list(_buttons(_alert(guild))) == ["Open thread", "Incident"]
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


async def _transcript_contents(database_url: str, case_number: int) -> list[str]:
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        case_id = (await conn.execute(select(ModCase.id).where(ModCase.case_number == case_number))).scalar_one()
        rows = await conn.execute(select(ModCaseMessage.content).where(ModCaseMessage.case_id == case_id))
        contents = list(rows.scalars().all())
    await engine.dispose()
    return contents


async def _case_message_row(database_url: str, case_number: int, message_id: int) -> object | None:
    """``(content, edited_at, deleted_at, edits)`` for one recorded message, or ``None`` if never recorded."""
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        case_id = (await conn.execute(select(ModCase.id).where(ModCase.case_number == case_number))).scalar_one()
        row = (
            await conn.execute(
                select(
                    ModCaseMessage.content, ModCaseMessage.edited_at, ModCaseMessage.deleted_at, ModCaseMessage.edits
                ).where(ModCaseMessage.case_id == case_id, ModCaseMessage.message_id == message_id)
            )
        ).first()
    await engine.dispose()
    return row


async def _attachment_data(database_url: str, case_number: int, message_id: int, attachment_id: int) -> bytes | None:
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:
        case_id = (await conn.execute(select(ModCase.id).where(ModCase.case_number == case_number))).scalar_one()
        message_row_id = (
            await conn.execute(
                select(ModCaseMessage.id).where(
                    ModCaseMessage.case_id == case_id, ModCaseMessage.message_id == message_id
                )
            )
        ).scalar_one()
        data = (
            await conn.execute(
                select(ModCaseAttachment.data).where(
                    ModCaseAttachment.message_row_id == message_row_id,
                    ModCaseAttachment.attachment_id == attachment_id,
                )
            )
        ).scalar_one_or_none()
    await engine.dispose()
    return data


def _fake_attachment(
    attachment_id: int,
    *,
    filename: str = "proof.png",
    content_type: str | None = "image/png",
    size: int = 1024,
    url: str = "https://cdn.discordapp.com/attachments/1/2/proof.png",
    data: bytes = b"attachment-bytes",
) -> Mock:
    attachment = MagicMock(spec=discord.Attachment)
    attachment.id = attachment_id
    attachment.filename = filename
    attachment.content_type = content_type
    attachment.size = size
    attachment.url = url
    attachment.read = AsyncMock(return_value=data)
    return attachment


def _fake_incoming_message(
    channel: Mock,
    *,
    author: Mock,
    content: str = "hello",
    attachments: list[Mock] = (),
    message_id: int | None = None,
    edited_at: object | None = None,
) -> Mock:
    """A message as received from the gateway (unlike ``channel.send``, the author isn't always the bot)."""
    message = MagicMock(spec=discord.Message)
    message.id = message_id if message_id is not None else next(fakes._ids)
    message.channel = channel
    message.author = author
    message.content = content
    message.attachments = list(attachments)
    message.created_at = discord.utils.utcnow()
    message.edited_at = edited_at
    return message


class TestAskForSide:
    async def test_opens_a_private_thread_with_the_member_and_handlers_but_not_the_reporter(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        alert = _alert(guild)
        lyra = named(guild.members, "lyra")
        interaction = _interaction(guild, lyra, cog, message=alert)

        await cog.ask_for_side(interaction, report.case_number, "Tell us what happened.", member_id=None)

        response, _ = await api.list_cases(GUILD_ID)  # newest first
        assert (response.action, response.user_id, response.moderator_id, response.report_number, response.status) == (
            CaseAction.RESPONSE,
            206,
            lyra.id,
            report.case_number,
            "open",
        )
        (report_thread, response_thread) = guild.threads
        stranger = named(guild.members, "stranger")
        alex = named(guild.members, "alex")
        assert response_thread.name == f"Your side · {stranger.display_name}"
        assert sorted(response_thread.member_ids) == [201, 202, 203, 206]
        assert alex.id not in response_thread.member_ids
        assert response.thread_id == response_thread.id
        assert response_thread.messages[0].embeds[0].description == "Tell us what happened."
        assert alex.id in report_thread.member_ids
        assert stranger.id not in report_thread.member_ids
        actions = next(field.value for field in alert.embeds[0].fields if field.name == "Actions")
        assert f"asked {stranger.mention} for their side by {lyra.mention}" in actions
        assert response_thread.mention in interaction.followup.send.await_args.args[0]

    async def test_an_already_open_response_for_the_same_member_and_report_is_reused(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        lyra = named(guild.members, "lyra")
        first = _interaction(guild, lyra, cog, message=_alert(guild))
        await cog.ask_for_side(first, report.case_number, "Tell us what happened.", member_id=None)
        second = _interaction(guild, lyra, cog, message=_alert(guild))

        await cog.ask_for_side(second, report.case_number, "Tell us again.", member_id=None)

        assert len(await api.list_cases(GUILD_ID)) == 2
        assert len(guild.threads) == 2
        assert "Already asked" in second.followup.send.await_args.args[0]

    async def test_askside_can_ask_about_anyone_even_when_the_report_names_no_one(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about=None)
        (report,) = await api.list_cases(GUILD_ID)
        wanderer = named(guild.members, "wanderer")
        interaction = _interaction(guild, named(guild.members, "lyra"), cog)

        await cog.ask_for_side(interaction, report.case_number, "What happened?", member_id=wanderer.id)

        response, _ = await api.list_cases(GUILD_ID)
        assert response.user_id == wanderer.id


class TestAskSideButtonHandlerOnly:
    async def test_only_handlers_can_use_the_ask_for_their_side_button(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        interaction = _interaction(guild, named(guild.members, "wanderer"), cog, message=_alert(guild))

        await AskSideButton(report.case_number).callback(interaction)

        assert "Only Quest Masters and Quest Guides" in interaction.response.send_message.await_args.args[0]
        assert len(await api.list_cases(GUILD_ID)) == 1


class TestResponseClose:
    @staticmethod
    async def _open_response(cog: ReportsCog, guild: Mock, api: SideQuestAPI) -> object:
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        interaction = _interaction(guild, named(guild.members, "lyra"), cog, message=_alert(guild))
        await cog.ask_for_side(interaction, report.case_number, "Tell us.", member_id=None)
        response, _ = await api.list_cases(GUILD_ID)
        return response

    async def test_only_handlers_can_close_a_response_and_the_member_cant(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        response = await self._open_response(cog, guild, api)
        (_, response_thread) = guild.threads
        stranger = named(guild.members, "stranger")
        interaction = _interaction(guild, stranger, cog, message=response_thread.messages[0])

        await ResponseCloseButton(response.case_number).callback(interaction)

        assert "Only Quest Masters and Quest Guides" in interaction.response.send_message.await_args.args[0]
        assert (await api.get_case(GUILD_ID, response.case_number)).status == "open"

    async def test_a_handler_closes_it_locks_the_thread_and_saves_the_transcript(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        response = await self._open_response(cog, guild, api)
        (_, response_thread) = guild.threads
        coffee = named(guild.members, "coffee")
        interaction = _interaction(guild, coffee, cog, message=response_thread.messages[0])

        await cog.close_response(interaction, response.case_number, "All good.")

        closed = await api.get_case(GUILD_ID, response.case_number)
        assert (closed.status, closed.resolution) == ("closed", "All good.")
        assert response_thread.locked
        assert response_thread.archived
        contents = await _transcript_contents(database_url, response.case_number)
        assert any("All good." in content for content in contents)


class TestReportClosingSavesTranscript:
    async def test_closing_a_report_saves_its_thread_as_a_transcript(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger", details="Spammed my DMs.")
        (report,) = await api.list_cases(GUILD_ID)
        lyra = named(guild.members, "lyra")

        await cog.close_report(_interaction(guild, lyra, cog, message=_alert(guild)), report.case_number, "Handled.")

        contents = await _transcript_contents(database_url, report.case_number)
        assert any("Handled." in content for content in contents)


class TestReportMemberContextMenu:
    async def test_opens_the_report_modal_with_the_member_preset(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        stranger = named(guild.members, "stranger")
        interaction = _interaction(guild, named(guild.members, "alex"), cog)

        await report_member.callback(interaction, stranger)

        modal = interaction.response.send_modal.await_args.args[0]
        assert modal.about is stranger
        assert modal.reported_message is None

    async def test_cant_report_yourself(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        alex = named(guild.members, "alex")
        interaction = _interaction(guild, alex, cog)

        await report_member.callback(interaction, alex)

        assert "yourself" in interaction.response.send_message.await_args.args[0]
        interaction.response.send_modal.assert_not_called()

    async def test_cant_report_a_bot(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        bot_member = make_member(999, "game-master-bot", [guild.roles[0]])
        bot_member.bot = True
        interaction = _interaction(guild, named(guild.members, "alex"), cog)

        await report_member.callback(interaction, bot_member)

        assert "bot" in interaction.response.send_message.await_args.args[0]
        interaction.response.send_modal.assert_not_called()


def _age(message: Mock, delta: timedelta) -> None:
    message.created_at = discord.utils.utcnow() - delta


class TestIdleThreads:
    @pytest.fixture(autouse=True)
    def _patch_web_settings(self, guild: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reports, "_web_settings", lambda: WebSettings(_env_file=None, GUILD_ID=guild.id))

    async def test_prompt_posted_once_after_two_idle_days_and_not_before(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER - timedelta(hours=1))

        await cog._idle_loop.coro(cog)

        assert len(thread.messages) == 1

        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))

        await cog._idle_loop.coro(cog)

        assert len(thread.messages) == 2
        assert thread.messages[-1].embeds[0].title == IDLE_PROMPT_TITLE

    async def test_the_prompt_isnt_reposted_on_the_next_tick(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        assert len(thread.messages) == 2

        await cog._idle_loop.coro(cog)

        assert len(thread.messages) == 2

    async def test_auto_closes_24_hours_after_the_prompt_and_saves_a_transcript(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        _age(thread.messages[-1], AUTO_CLOSE_AFTER_PROMPT + timedelta(minutes=1))

        await cog._idle_loop.coro(cog)

        closed = await api.get_case(GUILD_ID, report.case_number)
        assert closed.status == "closed"
        assert "3 days" in closed.resolution
        assert thread.locked
        assert thread.archived
        contents = await _transcript_contents(database_url, report.case_number)
        assert contents

    async def test_keep_open_removes_the_prompt_and_resets(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        prompt = thread.messages[-1]
        lyra = named(guild.members, "lyra")
        interaction = _interaction(guild, lyra, cog, message=prompt)

        await cog.handle_idle_prompt(interaction, report.case_number, "keep", lyra)

        assert prompt not in thread.messages
        assert f"{lyra.mention} kept this open." in thread.messages[-1].content
        assert (await api.get_case(GUILD_ID, report.case_number)).status == "open"

    async def test_a_new_message_after_the_prompt_prevents_auto_close(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        reply = Mock(spec=discord.Message)
        reply.author = named(guild.members, "alex")
        reply.embeds = []
        reply.created_at = discord.utils.utcnow()
        reply.content = "Still waiting to hear back."
        thread.messages.append(reply)

        await cog._idle_loop.coro(cog)

        assert (await api.get_case(GUILD_ID, report.case_number)).status == "open"
        assert thread.messages[-1] is reply

    async def test_only_the_reporter_or_a_handler_can_use_a_reports_idle_buttons(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        prompt = thread.messages[-1]
        wanderer = named(guild.members, "wanderer")
        interaction = _interaction(guild, wanderer, cog, message=prompt)

        await IdlePromptButton(report.case_number, "close").callback(interaction)

        message = interaction.response.send_message.await_args.args[0]
        assert "Only the person who made this report or the officers" in message
        assert (await api.get_case(GUILD_ID, report.case_number)).status == "open"

    async def test_only_handlers_can_use_a_responses_idle_buttons(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        lyra = named(guild.members, "lyra")
        ask_interaction = _interaction(guild, lyra, cog, message=_alert(guild))
        await cog.ask_for_side(ask_interaction, report.case_number, "Tell us.", member_id=None)
        response, _ = await api.list_cases(GUILD_ID)
        (_, response_thread) = guild.threads
        _age(response_thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        prompt = response_thread.messages[-1]
        stranger = named(guild.members, "stranger")
        interaction = _interaction(guild, stranger, cog, message=prompt)

        await cog.handle_idle_prompt(interaction, response.case_number, "close", stranger)

        assert "Only Quest Masters and Quest Guides" in interaction.response.send_message.await_args.args[0]
        assert (await api.get_case(GUILD_ID, response.case_number)).status == "open"

    async def test_the_close_button_opens_the_closing_note_modal_for_an_officer(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        _age(thread.messages[-1], IDLE_PROMPT_AFTER + timedelta(minutes=1))
        await cog._idle_loop.coro(cog)
        prompt = thread.messages[-1]
        coffee = named(guild.members, "coffee")
        interaction = _interaction(guild, coffee, cog, message=prompt)

        await cog.handle_idle_prompt(interaction, report.case_number, "close", coffee)

        assert isinstance(interaction.response.send_modal.await_args.args[0], CloseReportModal)


class TestCaseNames:
    async def test_a_report_carries_the_reporters_and_members_display_names(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)

        await _file(cog, guild, reporter="alex", about="stranger")

        (report,) = await api.list_cases(GUILD_ID)
        assert (report.reporter_name, report.user_name) == ("Alex", "Stranger")

    async def test_a_response_carries_the_members_and_officers_display_names(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        lyra = named(guild.members, "lyra")
        interaction = _interaction(guild, lyra, cog, message=_alert(guild))

        await cog.ask_for_side(interaction, report.case_number, "Tell us.", member_id=None)

        response, _ = await api.list_cases(GUILD_ID)
        assert (response.user_name, response.moderator_name) == ("Stranger", "Lyra")

    async def test_a_warning_from_a_report_carries_the_moderators_display_name(
        self, guild: Mock, api: SideQuestAPI
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        coffee = named(guild.members, "coffee")
        interaction = _interaction(guild, coffee, cog, message=_alert(guild))

        await cog.act_on_report(interaction, report.case_number, CaseAction.WARN, "Keep it civil.", None)

        warn, _ = await api.list_cases(GUILD_ID)
        assert (warn.user_name, warn.moderator_name) == ("Stranger", "Coffee")

    async def test_claiming_a_report_sends_the_claimers_display_name(self, guild: Mock, api: SideQuestAPI) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        coffee = named(guild.members, "coffee")
        interaction = _interaction(guild, coffee, cog, message=_alert(guild))

        await cog.claim_report(interaction, report.case_number)

        claimed = await api.get_case(GUILD_ID, report.case_number)
        assert claimed.moderator_name == "Coffee"


class TestLiveTranscriptCapture:
    async def test_a_message_in_a_tracked_thread_is_recorded_and_its_wanted_attachment_uploaded(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        attachment = _fake_attachment(1, data=b"here's proof")
        message = _fake_incoming_message(
            thread, author=named(guild.members, "alex"), content="here's proof", attachments=[attachment]
        )

        await cog.on_message(message)

        row = await _case_message_row(database_url, report.case_number, message.id)
        assert row is not None
        assert row.content == "here's proof"
        stored = await _attachment_data(database_url, report.case_number, message.id, attachment.id)
        assert stored == b"here's proof"

    async def test_an_edit_is_sent_with_its_edited_at(self, guild: Mock, api: SideQuestAPI, database_url: str) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        alex = named(guild.members, "alex")
        original = _fake_incoming_message(thread, author=alex, content="origianl typo")
        await cog.on_message(original)
        edited = _fake_incoming_message(thread, author=alex, content="original", message_id=original.id)
        edited.edited_at = discord.utils.utcnow()
        payload = SimpleNamespace(channel_id=thread.id, message_id=edited.id, cached_message=edited)

        await cog.on_raw_message_edit(payload)

        row = await _case_message_row(database_url, report.case_number, edited.id)
        assert row.content == "original"
        assert row.edited_at is not None
        assert row.edits
        assert row.edits[0]["content"] == "origianl typo"

    async def test_a_delete_sends_the_cached_message_then_deletes_it(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        (thread,) = guild.threads
        alex = named(guild.members, "alex")
        message = _fake_incoming_message(thread, author=alex, content="never recorded while the bot ran")
        payload = SimpleNamespace(channel_id=thread.id, message_id=message.id, cached_message=message)

        await cog.on_raw_message_delete(payload)

        row = await _case_message_row(database_url, report.case_number, message.id)
        assert row is not None
        assert row.content == "never recorded while the bot ran"
        assert row.deleted_at is not None

    async def test_a_message_in_an_untracked_channel_sends_nothing(
        self, guild: Mock, api: SideQuestAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cog = _make_cog(guild, api)
        spy = AsyncMock()
        monkeypatch.setattr(api, "upsert_case_message", spy)
        channel = named(guild.channels, "moderator-only")
        message = _fake_incoming_message(channel, author=named(guild.members, "alex"))

        await cog.on_message(message)

        spy.assert_not_called()

    async def test_an_api_failure_recording_a_message_does_not_raise(
        self, guild: Mock, api: SideQuestAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (thread,) = guild.threads
        monkeypatch.setattr(api, "upsert_case_message", AsyncMock(side_effect=APIError(500, "boom")))
        message = _fake_incoming_message(thread, author=named(guild.members, "alex"))

        await cog.on_message(message)

    async def test_closing_uploads_wanted_attachments_read_at_close(
        self, guild: Mock, api: SideQuestAPI, database_url: str
    ) -> None:
        cog = _make_cog(guild, api)
        await _file(cog, guild, reporter="alex", about="stranger")
        (report,) = await api.list_cases(GUILD_ID)
        alert = _alert(guild)
        lyra = named(guild.members, "lyra")
        (thread,) = guild.threads
        posted = await thread.send("Here's a screenshot.")
        attachment = _fake_attachment(7, data=b"screenshot bytes")
        posted.attachments = [attachment]

        await cog.close_report(_interaction(guild, lyra, cog, message=alert), report.case_number, "Handled.")

        stored = await _attachment_data(database_url, report.case_number, posted.id, attachment.id)
        assert stored == b"screenshot bytes"
