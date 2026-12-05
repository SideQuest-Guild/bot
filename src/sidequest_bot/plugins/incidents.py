"""Incidents: related moderation cases grouped under one story, with a live post in ``#moderator-only``.

A report's alert gains an **Incident** button that adds it to a new or existing incident (and every case linked to
it: a report brings the responses and actions taken from it; an action or response brings its report and siblings).
``/incident`` manages incidents directly. Every minute the bot asks the API for incidents whose post is stale and
posts or edits one message per incident in ``#moderator-only``, listing every case in it oldest first. The site's
Officers page shows the same incidents with their saved transcripts.
"""

import logging
import re
from functools import lru_cache
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Self

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.channel_sync import find_text_channel
from sidequest_bot.lib.embeds import Colors, make_embed, truncate
from sidequest_bot.plugins.moderation import ALERT_CHANNEL_NAME, format_duration, is_handler, thread_url
from sidequest_common.schemas import (
    INCIDENT_TITLE_MAX_LENGTH,
    CaseAction,
    IncidentCreate,
    IncidentPostAck,
    IncidentUpdate,
)
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from sidequest_common.schemas import IncidentSchema, ModCaseSchema

logger = logging.getLogger(__name__)

POST_LOOP_SECONDS: Final = 60

_INCIDENT_BUTTON_CUSTOM_ID_RE: Final = r"report:incident:(?P<number>\d+)"

_NOT_A_HANDLER = "Only Quest Masters and Quest Guides manage incidents."
_TRY_AGAIN = "Couldn't do that right now. Try again in a minute."


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: ``GUILD_ID`` and ``BASE_URL`` for the site link."""
    return WebSettings()


# --- Pure helpers ---------------------------------------------------------------------------------------------


def parse_case_numbers(text: str) -> list[int] | None:
    """Space- or comma-separated case numbers; ``None`` if ``text`` is empty or any token isn't a positive integer."""
    tokens = [token for token in re.split(r"[,\s]+", text.strip()) if token]
    if not tokens:
        return None
    try:
        numbers = [int(token) for token in tokens]
    except ValueError:
        return None
    if any(number < 1 for number in numbers):
        return None
    return numbers


def incident_link(incident: IncidentSchema) -> str:
    """A markdown link to the incident's post, or just its number if it hasn't posted yet."""
    if incident.post_channel_id is not None and incident.post_message_id is not None:
        url = f"https://discord.com/channels/{incident.guild_id}/{incident.post_channel_id}/{incident.post_message_id}"
        return f"[Incident #{incident.incident_number}]({url})"
    return f"Incident #{incident.incident_number}"


def _incident_case_line(case: ModCaseSchema) -> str:
    """What the case is, who's involved, its status and thread, oldest-first in an incident's post."""
    status = f" · {case.status}" if case.status else ""
    url = thread_url(case)
    link = f" · [thread]({url})" if url else ""
    if case.action is CaseAction.REPORT:
        reporter = f"<@{case.reporter_id}>" if case.reporter_id is not None else "Someone"
        target = f"<@{case.user_id}>" if case.user_id is not None else "no one"
        return f"#{case.case_number} Report: {reporter} reported {target}{status}{link}"
    if case.action is CaseAction.RESPONSE:
        target = f"<@{case.user_id}>" if case.user_id is not None else "someone"
        asker = f"<@{case.moderator_id}>" if case.moderator_id is not None else "an officer"
        return f"#{case.case_number} Their side: {target}, asked by {asker}{status}{link}"
    target = f"<@{case.user_id}>" if case.user_id is not None else "unknown"
    moderator = f"<@{case.moderator_id}>" if case.moderator_id is not None else "unknown"
    duration = f", {format_duration(case.duration_seconds)}" if case.duration_seconds else ""
    return f"#{case.case_number} {case.action.value.capitalize()}: {target}{duration}, by {moderator}"


def build_incident_embed(incident: IncidentSchema, *, base_url: str) -> discord.Embed:
    """``Incident #N: <title>``: status, everyone involved, one line per case oldest first, notes, and a site link."""
    people: list[str] = []
    seen: set[int] = set()
    for case in incident.cases:
        for user_id in (case.reporter_id, case.user_id, case.moderator_id):
            if user_id is not None and user_id not in seen:
                seen.add(user_id)
                people.append(f"<@{user_id}>")
    embed = make_embed(f"Incident #{incident.incident_number}: {incident.title}", color=Colors.PURPLE, timestamp=False)
    embed.add_field(name="Status", value=incident.status.capitalize(), inline=True)
    embed.add_field(name="People involved", value=", ".join(people) or "No one named", inline=True)
    cases_text = "\n".join(_incident_case_line(case) for case in incident.cases) or "No cases yet."
    embed.add_field(name="Cases", value=truncate(cases_text, 1024), inline=False)
    if incident.notes:
        embed.add_field(name="Notes", value=truncate(incident.notes, 1024), inline=False)
    site_url = f"{base_url.rstrip('/')}/officers/#moderation"
    embed.add_field(name="Site", value=f"[View on the site]({site_url})", inline=False)
    return embed


# --- Modal -----------------------------------------------------------------------------------------------------


class IncidentModal(discord.ui.Modal, title="Add to an incident"):
    """Incident number (blank starts a new one) and, for a new incident, its title."""

    def __init__(self, report_number: int) -> None:
        super().__init__()
        self.report_number = report_number
        self.number_input = discord.ui.TextInput(required=False, max_length=10)
        self.add_item(
            discord.ui.Label(text="Incident number", description="Blank starts a new one.", component=self.number_input)
        )
        self.title_input = discord.ui.TextInput(required=False, max_length=INCIDENT_TITLE_MAX_LENGTH)
        self.add_item(discord.ui.Label(text="Title", description="For a new incident.", component=self.title_input))

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then add the report to the incident."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        cog = _incidents_cog(interaction)
        if cog is None:
            return
        await cog.add_report_to_incident(
            interaction, self.report_number, incident_text=self.number_input.value, title=self.title_input.value or None
        )


# --- Persistent button -------------------------------------------------------------------------------------------


def _incidents_cog(interaction: discord.Interaction[SideQuestBot]) -> IncidentsCog | None:
    cog = interaction.client.get_cog("IncidentsCog")
    return cog if isinstance(cog, IncidentsCog) else None


class IncidentButton(discord.ui.DynamicItem[discord.ui.Button], template=_INCIDENT_BUTTON_CUSTOM_ID_RE):
    """The alert's **Incident** button: group a report into a new or existing incident."""

    def __init__(self, number: int) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary, label="Incident", custom_id=f"report:incident:{number}", row=2
            )
        )
        self.number = number

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], _item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["number"]))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Check the clicker handles reports, then open the incident form."""
        clicker = interaction.user
        if not isinstance(clicker, discord.Member):
            return
        if not is_handler(clicker):
            await interaction.response.send_message(_NOT_A_HANDLER, ephemeral=True)
            return
        await interaction.response.send_modal(IncidentModal(self.number))


# --- Cog -----------------------------------------------------------------------------------------------------------


class IncidentsCog(commands.Cog):
    """The ``/incident`` commands, the alert's **Incident** button, and the incident post loop."""

    incident_group = app_commands.Group(
        name="incident", description="Group related moderation cases into an incident.", guild_only=True
    )

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._post_loop.start()

    async def cog_unload(self) -> None:
        """Stop the post loop when the cog is unloaded."""
        self._post_loop.cancel()

    # --- The alert's Incident button --------------------------------------------------------------------------

    async def add_report_to_incident(
        self,
        interaction: discord.Interaction[SideQuestBot],
        report_number: int,
        *,
        incident_text: str,
        title: str | None,
    ) -> None:
        """Link ``report_number`` to an existing incident, or start a new one with it. Replies via followup."""
        guild = interaction.guild
        if guild is None:
            return
        officer = interaction.user
        incident_text = incident_text.strip()
        if incident_text:
            try:
                incident_number = int(incident_text)
            except ValueError:
                await interaction.followup.send(f"`{incident_text}` isn't a valid incident number.", ephemeral=True)
                return
            incident = await self._link(interaction, guild.id, incident_number, report_number)
        else:
            if not title:
                await interaction.followup.send("A new incident needs a title.", ephemeral=True)
                return
            incident = await self._create(interaction, guild.id, title, [report_number], officer.id)
        if incident is not None:
            await interaction.followup.send(f"Added to {incident_link(incident)}.", ephemeral=True)

    # --- /incident -----------------------------------------------------------------------------------------------

    @incident_group.command(name="new", description="Start a new incident from one or more cases.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(title="A short title for the incident.", cases="Case numbers, space- or comma-separated.")
    async def new(self, interaction: discord.Interaction[SideQuestBot], title: str, cases: str) -> None:
        """Group ``cases`` (and everything linked to them) into a brand new incident."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101 — guaranteed by guild_only()
        numbers = parse_case_numbers(cases)
        if numbers is None:
            await interaction.response.send_message("List case numbers separated by spaces or commas.", ephemeral=True)
            return
        actor = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        incident = await self._create(interaction, guild.id, title, numbers, actor.id)
        if incident is not None:
            await interaction.followup.send(f"Started {incident_link(incident)}.", ephemeral=True)

    @incident_group.command(name="add", description="Add a case to an incident.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(incident="Incident number.", case="Case number to add.")
    async def add(self, interaction: discord.Interaction[SideQuestBot], incident: int, case: int) -> None:
        """Add ``case`` (and everything linked to it) to ``incident``."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101
        await interaction.response.defer(ephemeral=True, thinking=True)
        updated = await self._link(interaction, guild.id, incident, case)
        if updated is not None:
            await interaction.followup.send(f"Added case #{case} to {incident_link(updated)}.", ephemeral=True)

    @incident_group.command(name="remove", description="Remove a case from an incident.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(incident="Incident number.", case="Case number to remove.")
    async def remove(self, interaction: discord.Interaction[SideQuestBot], incident: int, case: int) -> None:
        """Remove just ``case`` from ``incident``."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            updated = await self.bot.api.unlink_incident_case(guild.id, incident, case)
        except NotFoundError as exc:
            await interaction.followup.send(exc.detail, ephemeral=True)
            return
        except APIError:
            logger.warning("Couldn't remove case #%s from incident #%s", case, incident, exc_info=True)
            await interaction.followup.send(_TRY_AGAIN, ephemeral=True)
            return
        await interaction.followup.send(f"Removed case #{case} from {incident_link(updated)}.", ephemeral=True)

    @incident_group.command(name="show", description="Show an incident and its cases.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(incident="Incident number.")
    async def show(self, interaction: discord.Interaction[SideQuestBot], incident: int) -> None:
        """Ephemeral detail embed for ``incident``."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101
        try:
            found = await self.bot.api.get_incident(guild.id, incident)
        except NotFoundError:
            await interaction.response.send_message(f"No incident #{incident}.", ephemeral=True)
            return
        except APIError:
            logger.warning("Couldn't load incident #%s", incident, exc_info=True)
            await interaction.response.send_message(
                "Couldn't load that incident right now. Try again in a minute.", ephemeral=True
            )
            return
        embed = build_incident_embed(found, base_url=_web_settings().BASE_URL)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @incident_group.command(name="close", description="Close an incident.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(incident="Incident number.", note="Optional closing note.")
    async def close(
        self, interaction: discord.Interaction[SideQuestBot], incident: int, note: str | None = None
    ) -> None:
        """Mark ``incident`` closed, optionally recording ``note``."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101
        await interaction.response.defer(ephemeral=True, thinking=True)
        changes = IncidentUpdate(status="closed", notes=note) if note is not None else IncidentUpdate(status="closed")
        updated = await self._update(interaction, guild.id, incident, changes)
        if updated is not None:
            await interaction.followup.send(f"Closed {incident_link(updated)}.", ephemeral=True)

    @incident_group.command(name="reopen", description="Reopen a closed incident.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(incident="Incident number.")
    async def reopen(self, interaction: discord.Interaction[SideQuestBot], incident: int) -> None:
        """Mark ``incident`` open again."""
        guild = interaction.guild
        assert guild is not None  # noqa: S101
        await interaction.response.defer(ephemeral=True, thinking=True)
        updated = await self._update(interaction, guild.id, incident, IncidentUpdate(status="open"))
        if updated is not None:
            await interaction.followup.send(f"Reopened {incident_link(updated)}.", ephemeral=True)

    # --- Shared API calls ------------------------------------------------------------------------------------------

    async def _create(
        self,
        interaction: discord.Interaction[SideQuestBot],
        guild_id: int,
        title: str,
        case_numbers: list[int],
        created_by: int,
    ) -> IncidentSchema | None:
        try:
            return await self.bot.api.create_incident(
                guild_id, IncidentCreate(title=title, case_numbers=case_numbers, created_by=created_by)
            )
        except NotFoundError as exc:
            await interaction.followup.send(exc.detail, ephemeral=True)
        except APIError as exc:
            if exc.status_code == HTTPStatus.CONFLICT:
                await interaction.followup.send(exc.detail, ephemeral=True)
            else:
                logger.warning("Couldn't start an incident in guild %s", guild_id, exc_info=True)
                await interaction.followup.send(_TRY_AGAIN, ephemeral=True)
        return None

    async def _link(
        self, interaction: discord.Interaction[SideQuestBot], guild_id: int, incident_number: int, case_number: int
    ) -> IncidentSchema | None:
        try:
            return await self.bot.api.link_incident_case(guild_id, incident_number, case_number)
        except NotFoundError as exc:
            await interaction.followup.send(exc.detail, ephemeral=True)
        except APIError as exc:
            if exc.status_code == HTTPStatus.CONFLICT:
                await interaction.followup.send(exc.detail, ephemeral=True)
            else:
                logger.warning("Couldn't add case #%s to incident #%s", case_number, incident_number, exc_info=True)
                await interaction.followup.send(_TRY_AGAIN, ephemeral=True)
        return None

    async def _update(
        self,
        interaction: discord.Interaction[SideQuestBot],
        guild_id: int,
        incident_number: int,
        changes: IncidentUpdate,
    ) -> IncidentSchema | None:
        try:
            return await self.bot.api.update_incident(guild_id, incident_number, changes)
        except NotFoundError:
            await interaction.followup.send(f"No incident #{incident_number}.", ephemeral=True)
        except APIError:
            logger.warning("Couldn't update incident #%s", incident_number, exc_info=True)
            await interaction.followup.send(_TRY_AGAIN, ephemeral=True)
        return None

    # --- The post loop in #moderator-only ---------------------------------------------------------------------

    @tasks.loop(seconds=POST_LOOP_SECONDS)
    async def _post_loop(self) -> None:
        guild = self.bot.get_guild(_web_settings().GUILD_ID)
        me = self.bot.user
        if guild is None or me is None:
            return
        channel = find_text_channel(guild, ALERT_CHANNEL_NAME)
        if channel is None:
            return
        try:
            stale = await self.bot.api.stale_incident_posts(guild.id)
        except NotFoundError:
            return  # The API doesn't have incidents yet; try again next tick.
        except APIError:
            # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
            logger.warning("Couldn't check for stale incident posts in guild %s", guild.id, exc_info=True)
            return
        for incident in stale:
            await self._sync_post(guild, channel, incident)

    async def _sync_post(self, guild: discord.Guild, channel: discord.TextChannel, incident: IncidentSchema) -> None:
        """Post or edit ``incident``'s message, then ack so the API clears its stale flag."""
        embed = build_incident_embed(incident, base_url=_web_settings().BASE_URL)
        message = await self._existing_post(guild, incident)
        try:
            if message is not None:
                await message.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            else:
                message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Couldn't post incident #%s in guild %s", incident.incident_number, guild.id, exc_info=True)
            return
        try:
            await self.bot.api.ack_incident_post(
                guild.id,
                incident.incident_number,
                IncidentPostAck(channel_id=message.channel.id, message_id=message.id),
            )
        except NotFoundError:
            pass
        except APIError:
            logger.warning(
                "Couldn't ack incident #%s's post in guild %s", incident.incident_number, guild.id, exc_info=True
            )

    @staticmethod
    async def _existing_post(guild: discord.Guild, incident: IncidentSchema) -> discord.Message | None:
        """The incident's already-posted message, if it has one and it's still there."""
        if incident.post_channel_id is None or incident.post_message_id is None:
            return None
        try:
            post_channel = guild.get_channel(incident.post_channel_id) or await guild.fetch_channel(
                incident.post_channel_id
            )
            if not isinstance(post_channel, discord.TextChannel):
                return None
            return await post_channel.fetch_message(incident.post_message_id)
        except discord.HTTPException:
            return None

    @_post_loop.before_loop
    async def _before_post_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: SideQuestBot) -> None:
    """Register the cog and the alert's **Incident** button."""
    bot.add_dynamic_items(IncidentButton)
    await bot.add_cog(IncidentsCog(bot))
