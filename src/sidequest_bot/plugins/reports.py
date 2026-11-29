"""Private member reports: a numbered case, a private thread with the officers, and an alert to handle it.

Anyone can report: the **Make a report** button on the panel pinned in ``#reports``, ``/report``, or the **Report
message** context menu. Each report is a moderation case (``action = "report"``) from the API, so it shares the case
book's numbering. The bot opens a private thread ``Report #N`` in ``#reports`` (members can read the channel but only
post in threads they're added to), adds the reporter and every Quest Master and Quest Guide, and posts an alert in
``#moderator-only``. The alert's persistent buttons let a handler claim the report, act on the member it's about
(each action its own case, linked by ``report_number``, through :meth:`ModerationCog.take_action`), or close it with a
note to the reporter, which locks the thread.

Every ten minutes the bot keeps ``#reports`` in the site guild (``WEB_GUILD_ID``): it creates the channel below
``#roles`` with ``#roles``' visibility the first time, and keeps the panel pinned there.
"""

import logging
import re
import time
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, Self

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.channel_sync import find_text_channel, sync_pinned_post
from sidequest_bot.lib.embeds import Colors, make_embed, truncate
from sidequest_bot.plugins.moderation import (
    ModerationCog,
    build_report_embed,
    parse_duration,
    report_about_line,
    resolve_target_member,
    resolve_violation,
)
from sidequest_bot.plugins.roles_channel import CHANNEL_NAME as ROLES_CHANNEL_NAME
from sidequest_common.schemas import CaseAction, ModCaseCreate, ModCaseUpdate
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import timedelta

    from sidequest_common.schemas import ModCaseSchema

logger = logging.getLogger(__name__)

REPORTS_CHANNEL_NAME: Final = "reports"
ALERT_CHANNEL_NAME: Final = "moderator-only"
HANDLER_ROLE_NAMES: Final = ("Quest Master", "Quest Guide")
"""Roles that see every report thread and may use the alert's buttons."""

SYNC_INTERVAL_MINUTES: Final = 10
REPORT_COOLDOWN_SECONDS: Final = 300.0
"""How long a member waits between reports; more to say goes in their report's thread."""
DETAILS_MAX_LENGTH: Final = 800
"""Leaves room in the case's 1000-character reason for the reported message's link."""
THREAD_ARCHIVE_MINUTES: Final = 10080

PANEL_TITLE: Final = "Report something to the officers"
_PANEL_DESCRIPTION: Final = (
    "Someone breaking the rules, harassing you or running a scam, or anything else you'd rather tell the officers "
    "privately? Press **Make a report**. The bot opens a private thread here that only you and the officers (Quest "
    "Masters and Quest Guides) can see, where you can add screenshots and talk it through.\n\n"
    "You can also right-click a message, then Apps, **Report message**, or type `/report`."
)
_THREAD_DESCRIPTION: Final = (
    "Only you and the officers (Quest Masters and Quest Guides) can see this thread. Add anything that helps, like "
    "screenshots or links, and an officer will reply here."
)
ACTIONS_FIELD_NAME: Final = "Actions"

MAKE_REPORT_CUSTOM_ID: Final = "report:make"
_MAKE_REPORT_CUSTOM_ID_RE: Final = re.escape(MAKE_REPORT_CUSTOM_ID)
_ACTION_CUSTOM_ID_RE: Final = r"report:(?P<action>claim|warn|timeout|kick|ban|close):(?P<number>\d+)"

_MEMBER_ACTIONS: Final = {
    "warn": CaseAction.WARN,
    "timeout": CaseAction.TIMEOUT,
    "kick": CaseAction.KICK,
    "ban": CaseAction.BAN,
}

_NOT_A_HANDLER = "Only Quest Masters and Quest Guides handle reports."
_ALREADY_CLOSED = "That report is already closed."


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: ``GUILD_ID`` for the site guild."""
    return WebSettings()


# --- Pure helpers ------------------------------------------------------------------------------------------------


def is_handler(member: discord.Member) -> bool:
    """Whether ``member`` holds a role that handles reports."""
    names = {name.casefold() for name in HANDLER_ROLE_NAMES}
    return any(role.name.casefold() in names for role in member.roles)


def report_handlers(guild: discord.Guild) -> list[discord.Member]:
    """Every human holding a handler role, each once."""
    names = {name.casefold() for name in HANDLER_ROLE_NAMES}
    found: dict[int, discord.Member] = {}
    for role in guild.roles:
        if role.name.casefold() in names:
            found.update({member.id: member for member in role.members if not member.bot})
    return list(found.values())


def reports_channel_overwrites(
    anchor_overwrites: Mapping[Any, discord.PermissionOverwrite], everyone: discord.Role
) -> dict[Any, discord.PermissionOverwrite]:
    """``anchor_overwrites``' visibility, but nobody posts in the channel itself: only in the threads they're in."""
    overwrites = {target: discord.PermissionOverwrite(**dict(o)) for target, o in anchor_overwrites.items()}
    overwrites.setdefault(everyone, discord.PermissionOverwrite())
    for target, overwrite in overwrites.items():
        if isinstance(target, discord.Role):
            overwrite.update(
                send_messages=False,
                send_messages_in_threads=True,
                create_public_threads=False,
                create_private_threads=False,
                add_reactions=False,
            )
    return overwrites


def compose_reason(details: str, message: discord.Message | None) -> str:
    """The case's reason: what the reporter wrote, plus a link to the message they reported."""
    if message is None:
        return details
    return f"{details}\n\nReported message: {message.jump_url}"


def thread_url(case: ModCaseSchema) -> str | None:
    """A link to the report's thread, if it has one."""
    if case.thread_id is None:
        return None
    return f"https://discord.com/channels/{case.guild_id}/{case.thread_id}"


def alert_actions(message: discord.Message | None) -> list[str]:
    """The action lines already on an alert's embed, oldest first."""
    if message is None or not message.embeds:
        return []
    for field in message.embeds[0].fields:
        if field.name == ACTIONS_FIELD_NAME and field.value:
            return field.value.splitlines()
    return []


# --- Embeds and views --------------------------------------------------------------------------------------------


def build_panel_embed() -> discord.Embed:
    """The pinned panel in ``#reports``."""
    return make_embed(PANEL_TITLE, _PANEL_DESCRIPTION, color=Colors.SITE_GOLD, timestamp=False)


def build_panel_view() -> discord.ui.View:
    """The panel's one **Make a report** button."""
    view = discord.ui.View(timeout=None)
    view.add_item(MakeReportButton())
    return view


def build_thread_embed(case: ModCaseSchema) -> discord.Embed:
    """The first message in a report's thread, for the reporter: who it's about and what they told us."""
    embed = make_embed(f"Report #{case.case_number}", _THREAD_DESCRIPTION, color=Colors.SITE_GOLD, timestamp=False)
    embed.add_field(name="About", value=report_about_line(case), inline=False)
    embed.add_field(name="What you told us", value=truncate(case.reason or ""), inline=False)
    return embed


def build_alert_view(case: ModCaseSchema) -> discord.ui.View:
    """Claim and Close, the member actions (disabled when the report names no one), and a link to the thread.

    A closed report keeps only the link.
    """
    view = discord.ui.View(timeout=None)
    number = case.case_number
    if case.status != "closed":
        view.add_item(ReportActionButton(number, "claim"))
        view.add_item(ReportActionButton(number, "close"))
    url = thread_url(case)
    if url is not None:
        view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Open thread", url=url, row=0))
    if case.status != "closed":
        no_member = case.user_id is None
        for action in _MEMBER_ACTIONS:
            view.add_item(ReportActionButton(number, action, disabled=no_member))
    return view


# --- Modals ------------------------------------------------------------------------------------------------------


class ReportModal(discord.ui.Modal, title="Report to the officers"):
    """What happened (required), plus who it's about when the reporter hasn't already picked someone."""

    def __init__(
        self,
        cog: ReportsCog,
        *,
        about: discord.Member | discord.User | None = None,
        message: discord.Message | None = None,
    ) -> None:
        super().__init__()
        self.cog = cog
        self.about = about
        self.reported_message = message
        self.about_select: discord.ui.UserSelect[Any] | None = None
        if about is None:
            self.about_select = discord.ui.UserSelect(required=False, min_values=0, max_values=1)
            self.add_item(
                discord.ui.Label(
                    text="Who is it about?",
                    description="Optional. Leave it empty if it isn't about one person.",
                    component=self.about_select,
                )
            )
        self.details_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, min_length=10, max_length=DETAILS_MAX_LENGTH
        )
        self.add_item(
            discord.ui.Label(
                text="What happened?",
                description="Only you and the officers will see this.",
                component=self.details_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then file the report."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        about = self.about
        if self.about_select is not None and self.about_select.values:
            about = self.about_select.values[0]
        await self.cog.open_report(
            interaction, about=about, details=self.details_input.value, message=self.reported_message
        )


class ReportActionModal(discord.ui.Modal):
    """The reason (and, for a timeout, the duration) for acting on a report's member."""

    def __init__(self, cog: ReportsCog, number: int, action: CaseAction) -> None:
        super().__init__(title=f"{action.value.capitalize()} from report #{number}")
        self.cog = cog
        self.number = number
        self.action = action
        self.duration_input: discord.ui.TextInput[Any] | None = None
        if action is CaseAction.TIMEOUT:
            self.duration_input = discord.ui.TextInput(max_length=20, placeholder="10m, 1h30m, 2d")
            self.add_item(discord.ui.Label(text="How long? (up to 28d)", component=self.duration_input))
        self.reason_input = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=500)
        self.add_item(
            discord.ui.Label(text="Reason", description="The member gets this in a DM.", component=self.reason_input)
        )

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then take the action."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        duration = self.duration_input.value if self.duration_input is not None else None
        await self.cog.act_on_report(interaction, self.number, self.action, self.reason_input.value, duration)


class CloseReportModal(discord.ui.Modal):
    """The closing note the reporter sees in the thread."""

    def __init__(self, cog: ReportsCog, number: int) -> None:
        super().__init__(title=f"Close report #{number}")
        self.cog = cog
        self.number = number
        self.note_input = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=1000, required=False)
        self.add_item(
            discord.ui.Label(
                text="Closing note",
                description="Optional. Posted to the reporter in the thread.",
                component=self.note_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then close the report."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.close_report(interaction, self.number, self.note_input.value or None)


# --- Persistent buttons ------------------------------------------------------------------------------------------


def _reports_cog(interaction: discord.Interaction[SideQuestBot]) -> ReportsCog | None:
    cog = interaction.client.get_cog("ReportsCog")
    return cog if isinstance(cog, ReportsCog) else None


class MakeReportButton(discord.ui.DynamicItem[discord.ui.Button], template=_MAKE_REPORT_CUSTOM_ID_RE):
    """The panel's **Make a report** button; stateless, so it survives restarts untouched."""

    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.danger, label="Make a report", emoji="🚩", custom_id=MAKE_REPORT_CUSTOM_ID
            )
        )

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], _item: discord.ui.Item[Any], _match: re.Match[str], /
    ) -> Self:
        """Rebuild after a restart; there's nothing to recover."""
        return cls()

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Open the report form."""
        if (cog := _reports_cog(interaction)) is not None:
            await interaction.response.send_modal(ReportModal(cog))


_BUTTON_LOOKS: Final[dict[str, tuple[str, discord.ButtonStyle, int]]] = {
    "claim": ("Claim", discord.ButtonStyle.primary, 0),
    "close": ("Close", discord.ButtonStyle.success, 0),
    "warn": ("Warn", discord.ButtonStyle.secondary, 1),
    "timeout": ("Timeout", discord.ButtonStyle.secondary, 1),
    "kick": ("Kick", discord.ButtonStyle.secondary, 1),
    "ban": ("Ban", discord.ButtonStyle.danger, 1),
}


class ReportActionButton(discord.ui.DynamicItem[discord.ui.Button], template=_ACTION_CUSTOM_ID_RE):
    """One of an alert's handler buttons; the report number and action live in its ``custom_id``."""

    def __init__(self, number: int, action: str, *, disabled: bool = False) -> None:
        label, style, row = _BUTTON_LOOKS[action]
        super().__init__(
            discord.ui.Button(
                style=style, label=label, custom_id=f"report:{action}:{number}", disabled=disabled, row=row
            )
        )
        self.number = number
        self.action = action

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["number"]), match["action"], disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Check the clicker handles reports, then claim, or open the action or close form."""
        clicker = interaction.user
        cog = _reports_cog(interaction)
        if cog is None or not isinstance(clicker, discord.Member):
            return
        if not is_handler(clicker):
            await interaction.response.send_message(_NOT_A_HANDLER, ephemeral=True)
            return
        if self.action == "claim":
            await interaction.response.defer(ephemeral=True, thinking=True)
            await cog.claim_report(interaction, self.number)
        elif self.action == "close":
            await interaction.response.send_modal(CloseReportModal(cog, self.number))
        else:
            await interaction.response.send_modal(ReportActionModal(cog, self.number, _MEMBER_ACTIONS[self.action]))


# --- Context menu ------------------------------------------------------------------------------------------------


@app_commands.context_menu(name="Report message")
@app_commands.guild_only()
async def report_message(interaction: discord.Interaction[SideQuestBot], message: discord.Message) -> None:
    """Message context-menu command: report ``message`` and its author to the officers."""
    if message.author.id == interaction.user.id:
        await interaction.response.send_message("You can't report your own message.", ephemeral=True)
        return
    if (cog := _reports_cog(interaction)) is not None:
        await interaction.response.send_modal(ReportModal(cog, about=message.author, message=message))


# --- Cog ---------------------------------------------------------------------------------------------------------


class ReportsCog(commands.Cog):
    """Files member reports, keeps ``#reports`` and its panel, and handles the alert buttons."""

    def __init__(self, bot: SideQuestBot, *, clock: Any = time.monotonic) -> None:
        self.bot = bot
        self._clock = clock
        self._last_report_at: dict[int, float] = {}
        self._sync_loop.start()

    async def cog_unload(self) -> None:
        """Stop the sync loop when the cog is unloaded."""
        self._sync_loop.cancel()

    @app_commands.command(name="report", description="Privately report something to the officers.")
    @app_commands.guild_only()
    @app_commands.describe(member="Who it's about, if it's about one person.")
    async def report(
        self, interaction: discord.Interaction[SideQuestBot], member: discord.Member | None = None
    ) -> None:
        """Open the report form, about ``member`` if given."""
        if member is not None and member.id == interaction.user.id:
            await interaction.response.send_message("You can't report yourself.", ephemeral=True)
            return
        await interaction.response.send_modal(ReportModal(self, about=member))

    # --- Filing ---------------------------------------------------------------------------------------------------

    async def open_report(
        self,
        interaction: discord.Interaction[SideQuestBot],
        *,
        about: discord.Member | discord.User | None,
        details: str,
        message: discord.Message | None,
    ) -> None:
        """Record the report, open its private thread with the officers, and alert them. Replies via followup."""
        guild = interaction.guild
        reporter = interaction.user
        if guild is None:
            return
        if about is not None and about.id == reporter.id:
            await interaction.followup.send("You can't report yourself.", ephemeral=True)
            return
        now = self._clock()
        last = self._last_report_at.get(reporter.id)
        if last is not None and now - last < REPORT_COOLDOWN_SECONDS:
            minutes = max(1, round((REPORT_COOLDOWN_SECONDS - (now - last)) / 60))
            await interaction.followup.send(
                f"You can send another report in {minutes} min. To add to your last one, post in its thread.",
                ephemeral=True,
            )
            return
        channel = find_text_channel(guild, REPORTS_CHANNEL_NAME)
        if channel is None:
            await interaction.followup.send(
                "Reports aren't set up on this server yet. Message an officer directly.", ephemeral=True
            )
            return
        try:
            case = await self.bot.api.create_case(
                guild.id,
                ModCaseCreate(
                    action=CaseAction.REPORT,
                    reporter_id=reporter.id,
                    user_id=about.id if about is not None else None,
                    reason=compose_reason(details, message),
                ),
            )
        except APIError:
            logger.warning("Couldn't record a report from %s in guild %s", reporter.id, guild.id, exc_info=True)
            await interaction.followup.send(
                "Couldn't send your report right now. Try again in a minute.", ephemeral=True
            )
            return
        self._last_report_at[reporter.id] = now
        thread = await self._open_thread(channel, case, reporter)
        if thread is not None:
            try:
                case = await self.bot.api.update_case(guild.id, case.case_number, ModCaseUpdate(thread_id=thread.id))
            except APIError:
                logger.warning("Couldn't save report #%s's thread", case.case_number, exc_info=True)
                case = case.model_copy(update={"thread_id": thread.id})
        await self._post_alert(guild, case)
        if thread is None:
            await interaction.followup.send(
                f"Report #{case.case_number} sent to the officers, but its private thread couldn't be opened. "
                "An officer will message you.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Report #{case.case_number} sent. Talk with the officers in {thread.mention}; only you and they can see "
            "it.",
            ephemeral=True,
        )

    async def _open_thread(
        self, channel: discord.TextChannel, case: ModCaseSchema, reporter: discord.abc.User
    ) -> discord.Thread | None:
        """The report's private thread, with the reporter and every handler in it, or ``None`` if Discord refused."""
        try:
            thread = await channel.create_thread(
                name=f"Report #{case.case_number}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=THREAD_ARCHIVE_MINUTES,
                reason=f"Report #{case.case_number}",
            )
            await thread.add_user(reporter)
            for officer in report_handlers(channel.guild):
                if officer.id != reporter.id:
                    await thread.add_user(officer)
            await thread.send(embed=build_thread_embed(case), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Couldn't open the thread for report #%s", case.case_number, exc_info=True)
            return None
        return thread

    async def _post_alert(self, guild: discord.Guild, case: ModCaseSchema) -> None:
        channel = find_text_channel(guild, ALERT_CHANNEL_NAME)
        if channel is None:
            logger.warning("No #%s in guild %s for report #%s", ALERT_CHANNEL_NAME, guild.id, case.case_number)
            return
        try:
            await channel.send(
                embed=build_report_embed(case),
                view=build_alert_view(case),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Couldn't post the alert for report #%s", case.case_number, exc_info=True)

    # --- Handling -------------------------------------------------------------------------------------------------

    async def _open_case(self, interaction: discord.Interaction[SideQuestBot], number: int) -> ModCaseSchema | None:
        """The report, still open; ``None`` (after replying why) if it's gone, closed, or the API is down."""
        guild = interaction.guild
        if guild is None:
            return None
        try:
            case = await self.bot.api.get_case(guild.id, number)
        except APIError:
            await interaction.followup.send(
                "Couldn't load that report right now. Try again in a minute.", ephemeral=True
            )
            return None
        if case.status == "closed":
            await self._refresh_alert(interaction.message, case)
            await interaction.followup.send(_ALREADY_CLOSED, ephemeral=True)
            return None
        return case

    async def claim_report(self, interaction: discord.Interaction[SideQuestBot], number: int) -> None:
        """Make the clicker the report's handler and say so in its thread."""
        clicker = interaction.user
        case = await self._open_case(interaction, number)
        if case is None or interaction.guild is None:
            return
        if case.moderator_id == clicker.id:
            await interaction.followup.send(f"You're already handling report #{number}.", ephemeral=True)
            return
        try:
            case = await self.bot.api.update_case(interaction.guild.id, number, ModCaseUpdate(moderator_id=clicker.id))
        except APIError:
            await interaction.followup.send("Couldn't claim it right now. Try again in a minute.", ephemeral=True)
            return
        await self._refresh_alert(interaction.message, case)
        await self._post_in_thread(interaction.guild, case, f"{clicker.mention} is handling this report.")
        await interaction.followup.send(f"You're handling report #{number}.", ephemeral=True)

    async def act_on_report(
        self,
        interaction: discord.Interaction[SideQuestBot],
        number: int,
        action: CaseAction,
        reason: str,
        duration_text: str | None,
    ) -> None:
        """Warn, time out, kick or ban the member a report is about, as a case linked to the report."""
        guild = interaction.guild
        actor = interaction.user
        if guild is None or not isinstance(actor, discord.Member):
            return
        duration = None
        if duration_text is not None:
            try:
                duration = parse_duration(duration_text.strip())
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
        case = await self._open_case(interaction, number)
        if case is None:
            return
        target = await self._action_target(guild, actor, case, action)
        if isinstance(target, str):
            await interaction.followup.send(target, ephemeral=True)
            return
        action_case = await self._take_action(
            interaction, actor=actor, action=action, target=target, reason=reason, duration=duration, number=number
        )
        if action_case is None:
            return
        if case.moderator_id is None:
            try:
                case = await self.bot.api.update_case(guild.id, number, ModCaseUpdate(moderator_id=actor.id))
            except APIError:
                logger.warning("Couldn't claim report #%s for %s", number, actor.id, exc_info=True)
        line = f"Case #{action_case.case_number}: {action.value} by {actor.mention}"
        await self._refresh_alert(interaction.message, case, new_action=line)
        await interaction.followup.send(f"Done: case #{action_case.case_number}.", ephemeral=True)

    async def _action_target(
        self, guild: discord.Guild, actor: discord.Member, case: ModCaseSchema, action: CaseAction
    ) -> discord.Member | discord.User | str:
        """Who ``action`` hits: the report's member (anyone, for a ban), or why it can't go ahead."""
        if case.user_id is None:
            return "This report doesn't name a member."
        target_member = await resolve_target_member(guild, case.user_id)
        target: discord.Member | discord.User | None = target_member
        if target is None and action is CaseAction.BAN:
            try:
                target = await self.bot.fetch_user(case.user_id)
            except discord.HTTPException:
                target = None
        if target is None:
            return "They're no longer in the server."
        violation = resolve_violation(
            actor=actor, target_id=target.id, target_member=target_member, bot_member=guild.me
        )
        return violation or target

    async def _take_action(
        self,
        interaction: discord.Interaction[SideQuestBot],
        *,
        actor: discord.Member,
        action: CaseAction,
        target: discord.Member | discord.User,
        reason: str,
        duration: timedelta | None,
        number: int,
    ) -> ModCaseSchema | None:
        """The new case, through :meth:`ModerationCog.take_action`; ``None`` (after replying why) if it failed."""
        guild = actor.guild
        moderation = self.bot.get_cog("ModerationCog")
        if not isinstance(moderation, ModerationCog):
            await interaction.followup.send("Moderation isn't available right now.", ephemeral=True)
            return None
        try:
            return await moderation.take_action(
                guild, actor=actor, action=action, target=target, reason=reason, duration=duration, report_number=number
            )
        except discord.HTTPException:
            logger.warning("Couldn't %s %s from report #%s", action.value, target.id, number, exc_info=True)
            await interaction.followup.send(f"Discord refused the {action.value}.", ephemeral=True)
        except APIError:
            logger.warning("Couldn't record the %s from report #%s", action.value, number, exc_info=True)
            await interaction.followup.send(
                f"The {action.value} went through, but its case couldn't be recorded.", ephemeral=True
            )
        return None

    async def close_report(self, interaction: discord.Interaction[SideQuestBot], number: int, note: str | None) -> None:
        """Close the report, post the note to the reporter, and lock its thread."""
        guild = interaction.guild
        clicker = interaction.user
        case = await self._open_case(interaction, number)
        if case is None or guild is None:
            return
        try:
            case = await self.bot.api.update_case(
                guild.id,
                number,
                ModCaseUpdate(status="closed", resolution=note, moderator_id=case.moderator_id or clicker.id),
            )
        except APIError:
            await interaction.followup.send("Couldn't close it right now. Try again in a minute.", ephemeral=True)
            return
        closing = f"**This report is closed.** {note}" if note else "**This report is closed.**"
        thread = await self._post_in_thread(guild, case, closing)
        if thread is not None:
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                logger.warning("Couldn't lock the thread for report #%s", number, exc_info=True)
        await self._refresh_alert(interaction.message, case)
        await interaction.followup.send(f"Closed report #{number}.", ephemeral=True)

    async def _post_in_thread(self, guild: discord.Guild, case: ModCaseSchema, text: str) -> discord.Thread | None:
        """Post ``text`` in the report's thread (reopening it if archived); the thread, or ``None`` if it's gone."""
        if case.thread_id is None:
            return None
        thread = guild.get_thread(case.thread_id)
        try:
            if thread is None:
                fetched = await guild.fetch_channel(case.thread_id)
                if not isinstance(fetched, discord.Thread):
                    return None
                thread = fetched
            if thread.archived:
                await thread.edit(archived=False)
            await thread.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.warning("Couldn't post in the thread for report #%s", case.case_number, exc_info=True)
            return None
        return thread

    @staticmethod
    async def _refresh_alert(
        message: discord.Message | None, case: ModCaseSchema, *, new_action: str | None = None
    ) -> None:
        """Redraw the alert for ``case``, keeping the actions already listed on it."""
        if message is None:
            return
        actions = alert_actions(message)
        if new_action is not None:
            actions.append(new_action)
        try:
            await message.edit(
                embed=build_report_embed(case, actions=actions),
                view=build_alert_view(case),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Couldn't update the alert for report #%s", case.case_number, exc_info=True)

    # --- #reports and its panel -----------------------------------------------------------------------------------

    @tasks.loop(minutes=SYNC_INTERVAL_MINUTES)
    async def _sync_loop(self) -> None:
        guild = self.bot.get_guild(_web_settings().GUILD_ID)
        me = self.bot.user
        if guild is None or me is None:
            return
        try:
            channel = await self._ensure_channel(guild)
            if channel is not None:
                await sync_pinned_post(
                    channel, me.id, build_panel_embed(), view=build_panel_view(), pin_reason="Report panel"
                )
        except discord.HTTPException:
            # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
            logger.warning("Couldn't sync #%s in guild %s", REPORTS_CHANNEL_NAME, guild.id, exc_info=True)

    @_sync_loop.before_loop
    async def _before_sync_loop(self) -> None:
        await self.bot.wait_until_ready()

    @staticmethod
    async def _ensure_channel(guild: discord.Guild) -> discord.TextChannel | None:
        """The existing ``#reports``, or a new one below ``#roles`` with its visibility, posting only in threads."""
        existing = find_text_channel(guild, REPORTS_CHANNEL_NAME)
        if existing is not None:
            return existing
        anchor = find_text_channel(guild, ROLES_CHANNEL_NAME)
        if anchor is None:
            logger.warning("No #%s in guild %s; can't place #%s", ROLES_CHANNEL_NAME, guild.id, REPORTS_CHANNEL_NAME)
            return None
        channel = await guild.create_text_channel(
            REPORTS_CHANNEL_NAME,
            overwrites=reports_channel_overwrites(anchor.overwrites, guild.default_role),
            topic="Privately report something to the officers. Each report gets a private thread.",
            reason="Auto-created for private member reports, visible like #roles",
        )
        await channel.move(after=anchor)
        return channel


async def setup(bot: SideQuestBot) -> None:
    """Register the cog, its persistent buttons, and the Report message context-menu command."""
    bot.add_dynamic_items(MakeReportButton, ReportActionButton)
    bot.tree.add_command(report_message)
    await bot.add_cog(ReportsCog(bot))
