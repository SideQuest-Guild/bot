"""Incidents group related moderation cases: the alert's Incident button, and the post loop in #moderator-only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from sidequest_bot.api_client import SideQuestAPI  # pytest resolves fixture annotations at runtime
from sidequest_bot.plugins import incidents
from sidequest_bot.plugins.incidents import IncidentsCog
from sidequest_common.schemas import CaseAction, IncidentCreate, IncidentUpdate, ModCaseCreate
from sidequest_common.settings import WebSettings
from tests.fakes import named, sidequest_server

GUILD_ID = 1


@pytest.fixture
def guild() -> Mock:
    return sidequest_server()


def _make_cog(guild: Mock, api: SideQuestAPI) -> IncidentsCog:
    cog = IncidentsCog.__new__(IncidentsCog)
    cog.bot = SimpleNamespace(
        api=api, user=SimpleNamespace(id=999_999_999), get_guild=lambda gid: guild if gid == guild.id else None
    )
    return cog


def _interaction(guild: Mock, user: Mock) -> Mock:
    interaction = Mock()
    interaction.guild = guild
    interaction.user = user
    interaction.followup.send = AsyncMock()
    interaction.response.send_message = AsyncMock()
    return interaction


class TestIncidentButton:
    async def test_starts_a_new_incident_from_a_report(self, guild: Mock, api: SideQuestAPI) -> None:
        report = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=204, user_id=206))
        cog = _make_cog(guild, api)
        interaction = _interaction(guild, named(guild.members, "lyra"))

        await cog.add_report_to_incident(interaction, report.case_number, incident_text="", title="Repeat offender")

        (incident,) = await api.list_incidents(GUILD_ID)
        assert incident.title == "Repeat offender"
        assert [case.case_number for case in incident.cases] == [report.case_number]
        assert f"Incident #{incident.incident_number}" in interaction.followup.send.await_args.args[0]

    async def test_a_new_incident_needs_a_title(self, guild: Mock, api: SideQuestAPI) -> None:
        report = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=204))
        cog = _make_cog(guild, api)
        interaction = _interaction(guild, named(guild.members, "lyra"))

        await cog.add_report_to_incident(interaction, report.case_number, incident_text="", title=None)

        assert await api.list_incidents(GUILD_ID) == []
        assert "needs a title" in interaction.followup.send.await_args.args[0]

    async def test_links_a_report_to_an_existing_incident(self, guild: Mock, api: SideQuestAPI) -> None:
        report1 = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=204))
        report2 = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=205))
        incident = await api.create_incident(
            GUILD_ID, IncidentCreate(title="X", case_numbers=[report1.case_number], created_by=201)
        )
        cog = _make_cog(guild, api)
        interaction = _interaction(guild, named(guild.members, "lyra"))

        await cog.add_report_to_incident(
            interaction, report2.case_number, incident_text=str(incident.incident_number), title=None
        )

        updated = await api.get_incident(GUILD_ID, incident.incident_number)
        assert {case.case_number for case in updated.cases} == {report1.case_number, report2.case_number}
        assert f"Incident #{incident.incident_number}" in interaction.followup.send.await_args.args[0]

    async def test_a_case_already_in_a_different_incident_is_refused(self, guild: Mock, api: SideQuestAPI) -> None:
        report1 = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=204))
        report2 = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=205))
        await api.create_incident(
            GUILD_ID, IncidentCreate(title="A", case_numbers=[report1.case_number], created_by=201)
        )
        other = await api.create_incident(
            GUILD_ID, IncidentCreate(title="B", case_numbers=[report2.case_number], created_by=201)
        )
        cog = _make_cog(guild, api)
        interaction = _interaction(guild, named(guild.members, "lyra"))

        await cog.add_report_to_incident(
            interaction, report1.case_number, incident_text=str(other.incident_number), title=None
        )

        assert "already in incident" in interaction.followup.send.await_args.args[0]


class TestIncidentPostLoop:
    async def test_posts_once_edits_on_change_and_acks(
        self, guild: Mock, api: SideQuestAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(incidents, "_web_settings", lambda: WebSettings(_env_file=None, GUILD_ID=guild.id))
        report = await api.create_case(GUILD_ID, ModCaseCreate(action=CaseAction.REPORT, reporter_id=204, user_id=206))
        incident = await api.create_incident(
            GUILD_ID, IncidentCreate(title="Trouble", case_numbers=[report.case_number], created_by=201)
        )
        cog = _make_cog(guild, api)
        channel = named(guild.channels, "moderator-only")

        await cog._post_loop.coro(cog)

        assert len(channel.messages) == 1
        posted = channel.messages[0]
        assert posted.embeds[0].title == f"Incident #{incident.incident_number}: Trouble"
        assert await api.stale_incident_posts(GUILD_ID) == []

        await cog._post_loop.coro(cog)

        assert len(channel.messages) == 1  # not stale, so posted only once

        channel.fetch_message = AsyncMock(return_value=posted)
        await api.update_incident(GUILD_ID, incident.incident_number, IncidentUpdate(title="Bigger Trouble"))

        await cog._post_loop.coro(cog)

        assert len(channel.messages) == 1  # edited in place, not reposted
        assert posted.embeds[0].title == f"Incident #{incident.incident_number}: Bigger Trouble"
        assert await api.stale_incident_posts(GUILD_ID) == []
