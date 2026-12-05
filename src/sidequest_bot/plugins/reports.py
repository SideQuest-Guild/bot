"""Private member reports: a numbered case, a private thread with the officers, and an alert to handle it.

Anyone can report: the **Make a report** button on the panel pinned in ``#rules``, ``/report``, or the **Report
message** context menu. Each report is a moderation case (``action = "report"``) from the API, so it shares the case
book's numbering. The bot opens a private thread ``Report #N`` under ``#rules`` (everyone can read it, so everyone
can be added to a thread there), adds the reporter and every Quest Master and Quest Guide, and posts an alert in
``#moderator-only``. The alert's persistent buttons let a handler claim the report, act on the member it's about
(each action its own case, linked by ``report_number``, through :meth:`ModerationCog.take_action`), or close it with a
note to the reporter, which locks the thread.

Every ten minutes the bot keeps the panel pinned in the site guild's (``WEB_GUILD_ID``) ``#rules``, and keeps
``#rules``' permissions letting people post in threads they're added to while nobody opens threads of their own.
"""

import logging
import re
import time
from datetime import datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, Self

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.channel_sync import find_text_channel, sync_pinned_post
from sidequest_bot.lib.embeds import Colors, make_embed, truncate
from sidequest_bot.plugins.gate_messages import RULES_CHANNEL_NAME
from sidequest_bot.plugins.incidents import IncidentButton
from sidequest_bot.plugins.moderation import (
    ALERT_CHANNEL_NAME,
    ModerationCog,
    build_report_embed,
    is_handler,
    parse_duration,
    report_about_line,
    report_handlers,
    resolve_target_member,
    resolve_violation,
    thread_url,
)
from sidequest_common.schemas import (
    ATTACHMENT_MAX_BYTES,
    NAME_MAX_LENGTH,
    THREAD_CASE_ACTIONS,
    TRANSCRIPT_CONTENT_MAX_LENGTH,
    TRANSCRIPT_MAX_ATTACHMENTS,
    TRANSCRIPT_MAX_MESSAGES,
    CaseAction,
    CaseAttachmentIn,
    CaseAttachmentsWanted,
    CaseMessageIn,
    CaseTranscript,
    ModCaseCreate,
    ModCaseUpdate,
)
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sidequest_common.schemas import ModCaseSchema

logger = logging.getLogger(__name__)

PANEL_CHANNEL_NAME: Final = RULES_CHANNEL_NAME
"""Holds the report panel and every report's private thread."""

SYNC_INTERVAL_MINUTES: Final = 10
REPORT_COOLDOWN_SECONDS: Final = 300.0
"""How long a member waits between reports; more to say goes in their report's thread."""
DETAILS_MAX_LENGTH: Final = 800
"""Leaves room in the case's 1000-character reason for the reported message's link."""
THREAD_ARCHIVE_MINUTES: Final = 10080
REPORT_MESSAGE_SEARCH_LIMIT: Final = 200
"""Recent messages searched for a report's alert in ``#moderator-only``, or its first post in its thread."""

PANEL_TITLE: Final = "Report something to the officers"
_PANEL_DESCRIPTION: Final = (
    "Someone breaking the rules, harassing you or running a scam, or anything else you'd rather tell the officers "
    "privately? Press **Make a report**. The bot opens a private thread here that only you and the officers (Quest "
    "Masters and Quest Guides) can see, where you can add screenshots and talk it through.\n\n"
    "You can also right-click a message or a member, then Apps, **Report message** or **Report member**, or type "
    "`/report`."
)
_THREAD_DESCRIPTION: Final = (
    "Only you and the officers (Quest Masters and Quest Guides) can see this thread. Add anything that helps, like "
    "screenshots or links, and an officer will reply here. If it's sorted, press **Close report**. Two quiet days "
    "and the bot asks if it should stay open; no answer in a day after that and it closes itself."
)
REPORTER_CLOSED_NOTE: Final = "Closed by the reporter."
ACTIONS_FIELD_NAME: Final = "Actions"

MAKE_REPORT_CUSTOM_ID: Final = "report:make"
_MAKE_REPORT_CUSTOM_ID_RE: Final = re.escape(MAKE_REPORT_CUSTOM_ID)
_ACTION_CUSTOM_ID_RE: Final = r"report:(?P<action>claim|warn|timeout|kick|ban|close):(?P<number>\d+)"
_THREAD_CLOSE_CUSTOM_ID_RE: Final = r"report:resolve:(?P<number>\d+):(?P<reporter>\d+)"

_MEMBER_ACTIONS: Final = {
    "warn": CaseAction.WARN,
    "timeout": CaseAction.TIMEOUT,
    "kick": CaseAction.KICK,
    "ban": CaseAction.BAN,
}

_ASK_SIDE_CUSTOM_ID_RE: Final = r"report:respond:(?P<number>\d+)"
_RESPONSE_CLOSE_CUSTOM_ID_RE: Final = r"report:respond-close:(?P<number>\d+)"
_ASK_SIDE_DEFAULT_MESSAGE: Final = (
    "The officers would like to hear your side of something that happened. Tell us what happened in your own "
    "words. Only you and the officers can see this thread."
)

IDLE_LOOP_MINUTES: Final = 30
IDLE_PROMPT_AFTER: Final = timedelta(days=2)
"""How long a report or response thread sits with no new messages before the bot asks if it should stay open."""
AUTO_CLOSE_AFTER_PROMPT: Final = timedelta(hours=24)
"""How long the idle prompt itself sits unanswered before the bot closes the case on its own."""
IDLE_CASE_PAGE_SIZE: Final = 100
IDLE_PROMPT_TITLE: Final = "Still open?"
AUTO_CLOSE_NOTE: Final = "Closed automatically after 3 days without new messages."
_IDLE_BUTTON_CUSTOM_ID_RE: Final = r"report:idle:(?P<action>close|keep):(?P<number>\d+)"
_NOT_ALLOWED_IDLE = "Only the person who made this report or the officers can do that."

_NOT_A_HANDLER = "Only Quest Masters and Quest Guides handle reports."
_ALREADY_CLOSED = "That report is already closed."


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: ``GUILD_ID`` for the site guild."""
    return WebSettings()


# --- Pure helpers ------------------------------------------------------------------------------------------------


_THREAD_POSTING: Final = {
    "send_messages_in_threads": True,
    "create_public_threads": False,
    "create_private_threads": False,
}


def thread_posting_fixes(
    overwrites: Mapping[Any, discord.PermissionOverwrite], everyone: discord.Role
) -> dict[discord.Role, discord.PermissionOverwrite]:
    """The overwrites to change so anyone added to a report thread can post in it, and nobody starts threads.

    ``@everyone`` gets :data:`_THREAD_POSTING`; a role overwrite that denies posting in threads stops denying it.
    Everything else in each overwrite stays as it was. Empty when the channel is already right.
    """
    fixes: dict[discord.Role, discord.PermissionOverwrite] = {}
    current = overwrites.get(everyone, discord.PermissionOverwrite())
    if any(getattr(current, name) != value for name, value in _THREAD_POSTING.items()):
        fixed = discord.PermissionOverwrite(**dict(current))
        fixed.update(**_THREAD_POSTING)
        fixes[everyone] = fixed
    for target, overwrite in overwrites.items():
        if isinstance(target, discord.Role) and target != everyone and overwrite.send_messages_in_threads is False:
            fixed = discord.PermissionOverwrite(**dict(overwrite))
            fixed.update(send_messages_in_threads=None)
            fixes[target] = fixed
    return fixes


def compose_reason(details: str, message: discord.Message | None) -> str:
    """The case's reason: what the reporter wrote, plus a link to the message they reported."""
    if message is None:
        return details
    return f"{details}\n\nReported message: {message.jump_url}"


def alert_actions(message: discord.Message | None) -> list[str]:
    """The action lines already on an alert's embed, oldest first."""
    if message is None or not message.embeds:
        return []
    for field in message.embeds[0].fields:
        if field.name == ACTIONS_FIELD_NAME and field.value:
            return field.value.splitlines()
    return []


def case_attachment_in(attachment: discord.Attachment) -> CaseAttachmentIn:
    """One Discord attachment, as the API's ``CaseAttachmentIn``."""
    return CaseAttachmentIn(
        attachment_id=attachment.id,
        filename=attachment.filename,
        content_type=attachment.content_type,
        size=attachment.size,
        url=attachment.url,
    )


def case_message_in(message: discord.Message, *, edited_at: datetime | None = None) -> CaseMessageIn:
    """One Discord message, as the API's ``CaseMessageIn``; ``edited_at`` overrides ``message.edited_at``."""
    return CaseMessageIn(
        message_id=message.id,
        author_id=message.author.id,
        author_name=truncate(message.author.display_name, NAME_MAX_LENGTH),
        content=truncate(message.content or "", TRANSCRIPT_CONTENT_MAX_LENGTH),
        attachments=[case_attachment_in(attachment) for attachment in message.attachments][:TRANSCRIPT_MAX_ATTACHMENTS],
        posted_at=message.created_at,
        edited_at=edited_at if edited_at is not None else message.edited_at,
    )


# --- Embeds and views --------------------------------------------------------------------------------------------


def build_panel_embed() -> discord.Embed:
    """The panel pinned in ``#rules``."""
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


def build_thread_view(case: ModCaseSchema) -> discord.ui.View:
    """**Close report** for the reporter and the officers, or nothing once the report is closed."""
    view = discord.ui.View(timeout=None)
    if case.status != "closed" and case.reporter_id is not None:
        view.add_item(ThreadCloseButton(case.case_number, case.reporter_id))
    return view


def build_response_thread_embed(case: ModCaseSchema, message: str) -> discord.Embed:
    """The first message in a response thread: the officer's message to the member, nothing about the report."""
    return make_embed(f"Response #{case.case_number}", message, color=Colors.SITE_GOLD, timestamp=False)


def build_response_thread_view(case: ModCaseSchema) -> discord.ui.View:
    """**Close** for handlers only, or nothing once the response is closed."""
    view = discord.ui.View(timeout=None)
    if case.status != "closed":
        view.add_item(ResponseCloseButton(case.case_number))
    return view


def build_alert_view(case: ModCaseSchema) -> discord.ui.View:
    """Claim and Close, the member actions, Ask for their side, Incident, and a link to the thread.

    The member actions and **Ask for their side** are disabled when the report names no one; all but **Incident**
    and the thread link go once the report is closed.
    """
    view = discord.ui.View(timeout=None)
    number = case.case_number
    no_member = case.user_id is None
    if case.status != "closed":
        view.add_item(ReportActionButton(number, "claim"))
        view.add_item(ReportActionButton(number, "close"))
        for action in _MEMBER_ACTIONS:
            view.add_item(ReportActionButton(number, action, disabled=no_member))
        view.add_item(AskSideButton(number, disabled=no_member))
    view.add_item(IncidentButton(number))
    url = thread_url(case)
    if url is not None:
        view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Open thread", url=url, row=2))
    return view


def build_idle_prompt_embed(case: ModCaseSchema) -> discord.Embed:
    """Asks whether a quiet report or response thread should stay open, and says it closes on its own otherwise."""
    noun = "this report" if case.action is CaseAction.REPORT else "this thread"
    description = (
        f"No new messages in 2 days. Close {noun}, or keep it open? It closes on its own in 24 hours if nobody answers."
    )
    return make_embed(IDLE_PROMPT_TITLE, description, color=Colors.SLATE, timestamp=False)


def build_idle_prompt_view(case: ModCaseSchema) -> discord.ui.View:
    """**Close** and **Keep open** on an idle prompt."""
    view = discord.ui.View(timeout=None)
    view.add_item(IdlePromptButton(case.case_number, "close"))
    view.add_item(IdlePromptButton(case.case_number, "keep"))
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


class AskSideModal(discord.ui.Modal, title="Ask for their side"):
    """The message to send the asked member, prefilled with a neutral default."""

    def __init__(self, cog: ReportsCog, number: int, *, member_id: int | None = None) -> None:
        super().__init__()
        self.cog = cog
        self.number = number
        self.member_id = member_id
        self.message_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=1000, default=_ASK_SIDE_DEFAULT_MESSAGE
        )
        self.add_item(
            discord.ui.Label(
                text="Message to them",
                description="Posted as the first message in their new private thread.",
                component=self.message_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then open the thread."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.ask_for_side(interaction, self.number, self.message_input.value, member_id=self.member_id)


class CloseResponseModal(discord.ui.Modal):
    """The optional closing note posted in a response thread."""

    def __init__(self, cog: ReportsCog, number: int) -> None:
        super().__init__(title=f"Close response #{number}")
        self.cog = cog
        self.number = number
        self.note_input = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=1000, required=False)
        self.add_item(
            discord.ui.Label(
                text="Closing note", description="Optional. Posted in the thread.", component=self.note_input
            )
        )

    async def on_submit(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Defer, then close the response."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.close_response(interaction, self.number, self.note_input.value or None)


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


class ThreadCloseButton(discord.ui.DynamicItem[discord.ui.Button], template=_THREAD_CLOSE_CUSTOM_ID_RE):
    """**Close report** in a report's thread: the reporter closes it at once, an officer gets the closing-note form."""

    def __init__(self, number: int, reporter_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="Close report",
                custom_id=f"report:resolve:{number}:{reporter_id}",
            )
        )
        self.number = number
        self.reporter_id = reporter_id

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], _item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["number"]), int(match["reporter"]))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Officers get the closing-note form; the reporter closes it straight away; anyone else is turned away."""
        clicker = interaction.user
        cog = _reports_cog(interaction)
        if cog is None or not isinstance(clicker, discord.Member):
            return
        if is_handler(clicker):
            await interaction.response.send_modal(CloseReportModal(cog, self.number))
        elif clicker.id == self.reporter_id:
            await interaction.response.defer(ephemeral=True, thinking=True)
            await cog.close_report(interaction, self.number, None, by_reporter=True)
        else:
            await interaction.response.send_message(
                "Only the person who made this report or the officers can close it.", ephemeral=True
            )


class AskSideButton(discord.ui.DynamicItem[discord.ui.Button], template=_ASK_SIDE_CUSTOM_ID_RE):
    """The alert's **Ask for their side** button: opens a private thread with just the asked member and handlers."""

    def __init__(self, number: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Ask for their side",
                custom_id=f"report:respond:{number}",
                disabled=disabled,
                row=2,
            )
        )
        self.number = number

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["number"]), disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Check the clicker handles reports, then open the ask-for-their-side form."""
        clicker = interaction.user
        cog = _reports_cog(interaction)
        if cog is None or not isinstance(clicker, discord.Member):
            return
        if not is_handler(clicker):
            await interaction.response.send_message(_NOT_A_HANDLER, ephemeral=True)
            return
        await interaction.response.send_modal(AskSideModal(cog, self.number))


class ResponseCloseButton(discord.ui.DynamicItem[discord.ui.Button], template=_RESPONSE_CLOSE_CUSTOM_ID_RE):
    """**Close** in a response thread; handlers only, the asked member can't close it."""

    def __init__(self, number: int) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.success, label="Close", custom_id=f"report:respond-close:{number}"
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
        """Only handlers may close a response thread."""
        clicker = interaction.user
        cog = _reports_cog(interaction)
        if cog is None or not isinstance(clicker, discord.Member):
            return
        if not is_handler(clicker):
            await interaction.response.send_message(_NOT_A_HANDLER, ephemeral=True)
            return
        await interaction.response.send_modal(CloseResponseModal(cog, self.number))


class IdlePromptButton(discord.ui.DynamicItem[discord.ui.Button], template=_IDLE_BUTTON_CUSTOM_ID_RE):
    """Either button on an idle prompt: **Close** or **Keep open**."""

    def __init__(self, number: int, action: str) -> None:
        label, style = (
            ("Close", discord.ButtonStyle.danger) if action == "close" else ("Keep open", discord.ButtonStyle.secondary)
        )
        super().__init__(discord.ui.Button(style=style, label=label, custom_id=f"report:idle:{action}:{number}"))
        self.number = number
        self.action = action

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], _item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild from a dispatched component after a restart."""
        return cls(int(match["number"]), match["action"])

    async def callback(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Check the clicker may act on this thread, then close or keep it open."""
        clicker = interaction.user
        cog = _reports_cog(interaction)
        if cog is None or not isinstance(clicker, discord.Member):
            return
        await cog.handle_idle_prompt(interaction, self.number, self.action, clicker)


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


@app_commands.context_menu(name="Report member")
@app_commands.guild_only()
async def report_member(interaction: discord.Interaction[SideQuestBot], member: discord.Member) -> None:
    """Member context-menu command: report ``member`` to the officers."""
    if member.id == interaction.user.id:
        await interaction.response.send_message("You can't report yourself.", ephemeral=True)
        return
    if member.bot:
        await interaction.response.send_message("You can't report a bot.", ephemeral=True)
        return
    if (cog := _reports_cog(interaction)) is not None:
        await interaction.response.send_modal(ReportModal(cog, about=member))


# --- Cog ---------------------------------------------------------------------------------------------------------


class ReportsCog(commands.Cog):
    """Files member reports, keeps their panel in ``#rules``, and handles the alert buttons."""

    def __init__(self, bot: SideQuestBot, *, clock: Any = time.monotonic) -> None:
        self.bot = bot
        self._clock = clock
        self._last_report_at: dict[int, float] = {}
        self._tracked_threads: dict[int, tuple[int, int]] = {}
        """``thread_id -> (guild_id, case_number)`` for every open report/response thread; seeded and refreshed by
        :meth:`_sync_loop`, kept current in between by :meth:`open_report`/:meth:`ask_for_side` and the close path."""
        self._sync_loop.start()
        self._idle_loop.start()

    async def cog_unload(self) -> None:
        """Stop the sync and idle-thread loops when the cog is unloaded."""
        self._sync_loop.cancel()
        self._idle_loop.cancel()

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

    @app_commands.command(name="askside", description="Privately ask someone for their side of a report.")
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    @app_commands.describe(member="Who to ask.", report="The report number this is about.")
    async def askside(
        self, interaction: discord.Interaction[SideQuestBot], member: discord.Member, report: int
    ) -> None:
        """Open the ask-for-their-side form for ``member`` on ``report``."""
        await interaction.response.send_modal(AskSideModal(self, report, member_id=member.id))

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
        channel = find_text_channel(guild, PANEL_CHANNEL_NAME)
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
                    reporter_name=truncate(reporter.display_name, NAME_MAX_LENGTH),
                    user_name=truncate(about.display_name, NAME_MAX_LENGTH) if about is not None else None,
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
            self._tracked_threads[thread.id] = (guild.id, case.case_number)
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
            await thread.send(
                embed=build_thread_embed(case),
                view=build_thread_view(case),
                allowed_mentions=discord.AllowedMentions.none(),
            )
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

    # --- Ask for their side -----------------------------------------------------------------------------------

    async def ask_for_side(
        self, interaction: discord.Interaction[SideQuestBot], number: int, message: str, *, member_id: int | None
    ) -> None:
        """Open a private thread with just the asked member and the handlers; replies via followup.

        ``member_id`` overrides the report's own ``user_id`` (for ``/askside``, which can ask about anyone).
        """
        guild = interaction.guild
        officer = interaction.user
        if guild is None or not isinstance(officer, discord.Member):
            return
        found = await self._ask_side_target(interaction, guild, number, member_id)
        if found is None:
            return
        report, target = found
        existing = await self._open_response_for(guild.id, target.id, number)
        if existing is not None:
            url = thread_url(existing)
            reply = f"Already asked for their side: {url}" if url else "Already asked for their side."
            await interaction.followup.send(reply, ephemeral=True)
            return
        try:
            response = await self.bot.api.create_case(
                guild.id,
                ModCaseCreate(
                    action=CaseAction.RESPONSE,
                    user_id=target.id,
                    moderator_id=officer.id,
                    report_number=number,
                    user_name=truncate(target.display_name, NAME_MAX_LENGTH),
                    moderator_name=truncate(officer.display_name, NAME_MAX_LENGTH),
                ),
            )
        except APIError:
            logger.warning("Couldn't record a response case for report #%s", number, exc_info=True)
            await interaction.followup.send("Couldn't do that right now. Try again in a minute.", ephemeral=True)
            return
        channel = find_text_channel(guild, PANEL_CHANNEL_NAME)
        thread = await self._open_response_thread(channel, response, target, message) if channel is not None else None
        if thread is not None:
            self._tracked_threads[thread.id] = (guild.id, response.case_number)
            try:
                response = await self.bot.api.update_case(
                    guild.id, response.case_number, ModCaseUpdate(thread_id=thread.id)
                )
            except APIError:
                logger.warning("Couldn't save response #%s's thread", response.case_number, exc_info=True)
                response = response.model_copy(update={"thread_id": thread.id})
        line = f"Case #{response.case_number}: asked {target.mention} for their side by {officer.mention}"
        await self._refresh_alert(guild, report, hint=interaction.message, new_action=line)
        if thread is None:
            await interaction.followup.send(
                f"Recorded as case #{response.case_number}, but the thread couldn't be opened.", ephemeral=True
            )
            return
        await interaction.followup.send(
            f"Opened {thread.mention}; only {target.display_name} and the officers can see it.", ephemeral=True
        )

    async def _ask_side_target(
        self, interaction: discord.Interaction[SideQuestBot], guild: discord.Guild, number: int, member_id: int | None
    ) -> tuple[ModCaseSchema, discord.Member] | None:
        """The report and the member to ask, after replying why not if either can't be found."""
        try:
            report = await self.bot.api.get_case(guild.id, number)
        except APIError:
            await interaction.followup.send(
                "Couldn't load that report right now. Try again in a minute.", ephemeral=True
            )
            return None
        if report.action is not CaseAction.REPORT:
            await interaction.followup.send(f"Case #{number} isn't a report.", ephemeral=True)
            return None
        target_id = member_id if member_id is not None else report.user_id
        if target_id is None:
            await interaction.followup.send(
                "That report doesn't name a member. Use `/askside` with a member to ask someone else.",
                ephemeral=True,
            )
            return None
        target = await resolve_target_member(guild, target_id)
        if target is None:
            await interaction.followup.send("They're no longer in the server.", ephemeral=True)
            return None
        return report, target

    async def _open_response_for(self, guild_id: int, member_id: int, report_number: int) -> ModCaseSchema | None:
        """An already-open response for ``member_id`` on ``report_number``, if one exists."""
        try:
            cases = await self.bot.api.list_cases(guild_id, user_id=member_id, limit=25)
        except APIError:
            return None
        for case in cases:
            if case.action is CaseAction.RESPONSE and case.report_number == report_number and case.status == "open":
                return case
        return None

    async def _open_response_thread(
        self, channel: discord.TextChannel, case: ModCaseSchema, member: discord.Member, message: str
    ) -> discord.Thread | None:
        """A private thread with just ``member`` and the handlers, named without the reporter."""
        try:
            thread = await channel.create_thread(
                name=f"Your side · {member.display_name}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=THREAD_ARCHIVE_MINUTES,
                reason=f"Response #{case.case_number}",
            )
            await thread.add_user(member)
            for officer in report_handlers(channel.guild):
                if officer.id != member.id:
                    await thread.add_user(officer)
            await thread.send(
                embed=build_response_thread_embed(case, message),
                view=build_response_thread_view(case),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Couldn't open the thread for response #%s", case.case_number, exc_info=True)
            return None
        return thread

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
            await self._refresh_alert(guild, case, hint=interaction.message)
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
            case = await self.bot.api.update_case(
                interaction.guild.id,
                number,
                ModCaseUpdate(moderator_id=clicker.id, moderator_name=truncate(clicker.display_name, NAME_MAX_LENGTH)),
            )
        except APIError:
            await interaction.followup.send("Couldn't claim it right now. Try again in a minute.", ephemeral=True)
            return
        await self._refresh_alert(interaction.guild, case, hint=interaction.message)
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
                case = await self.bot.api.update_case(
                    guild.id,
                    number,
                    ModCaseUpdate(moderator_id=actor.id, moderator_name=truncate(actor.display_name, NAME_MAX_LENGTH)),
                )
            except APIError:
                logger.warning("Couldn't claim report #%s for %s", number, actor.id, exc_info=True)
        line = f"Case #{action_case.case_number}: {action.value} by {actor.mention}"
        await self._refresh_alert(guild, case, hint=interaction.message, new_action=line)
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

    async def close_report(
        self,
        interaction: discord.Interaction[SideQuestBot],
        number: int,
        note: str | None,
        *,
        by_reporter: bool = False,
    ) -> None:
        """Close the report, post the note in its thread, and lock it.

        An officer closing becomes its handler if nobody had claimed it; the reporter closing leaves the handler as it
        was and records :data:`REPORTER_CLOSED_NOTE` as the closing note.
        """
        guild = interaction.guild
        clicker = interaction.user
        case = await self._open_case(interaction, number)
        if case is None or guild is None:
            return
        if by_reporter:
            changes = ModCaseUpdate(status="closed", resolution=REPORTER_CLOSED_NOTE)
            closing = f"**{clicker.mention} closed this report.**"
        else:
            moderator_id = case.moderator_id or clicker.id
            moderator_kwargs = (
                {}
                if case.moderator_id is not None
                else {"moderator_name": truncate(clicker.display_name, NAME_MAX_LENGTH)}
            )
            changes = ModCaseUpdate(status="closed", resolution=note, moderator_id=moderator_id, **moderator_kwargs)
            closing = f"**This report is closed.** {note}" if note else "**This report is closed.**"
        try:
            case = await self.bot.api.update_case(guild.id, number, changes)
        except APIError:
            await interaction.followup.send("Couldn't close it right now. Try again in a minute.", ephemeral=True)
            return
        await self._finish_closing_report(guild, case, closing, hint=interaction.message)
        await interaction.followup.send(f"Closed report #{number}.", ephemeral=True)

    async def close_response(
        self, interaction: discord.Interaction[SideQuestBot], number: int, note: str | None
    ) -> None:
        """Close a response, post the optional note in its thread, lock it and save its transcript. Handlers only."""
        guild = interaction.guild
        if guild is None:
            return
        try:
            case = await self.bot.api.get_case(guild.id, number)
        except APIError:
            await interaction.followup.send("Couldn't close it right now. Try again in a minute.", ephemeral=True)
            return
        if case.status == "closed":
            await interaction.followup.send("That's already closed.", ephemeral=True)
            return
        try:
            case = await self.bot.api.update_case(guild.id, number, ModCaseUpdate(status="closed", resolution=note))
        except APIError:
            await interaction.followup.send("Couldn't close it right now. Try again in a minute.", ephemeral=True)
            return
        closing = f"**This is closed.** {note}" if note else "**This is closed.**"
        await self._finish_closing_response(guild, case, closing)
        await interaction.followup.send(f"Closed response #{number}.", ephemeral=True)

    async def _finish_closing_report(
        self, guild: discord.Guild, case: ModCaseSchema, closing_text: str, *, hint: discord.Message | None
    ) -> None:
        """Post the closing note, lock the thread, save its transcript, and refresh the report's alert."""
        thread = await self._post_in_thread(guild, case, closing_text)
        if thread is not None:
            await self._refresh_thread_panel(
                thread, case, title=f"Report #{case.case_number}", view=build_thread_view(case)
            )
            await self._save_transcript(guild, case, thread)
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                logger.warning("Couldn't lock the thread for report #%s", case.case_number, exc_info=True)
        await self._refresh_alert(guild, case, hint=hint)

    async def _finish_closing_response(self, guild: discord.Guild, case: ModCaseSchema, closing_text: str) -> None:
        """Post the closing note, lock the thread, and save its transcript."""
        thread = await self._post_in_thread(guild, case, closing_text)
        if thread is not None:
            await self._refresh_thread_panel(
                thread, case, title=f"Response #{case.case_number}", view=build_response_thread_view(case)
            )
            await self._save_transcript(guild, case, thread)
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                logger.warning("Couldn't lock the thread for response #%s", case.case_number, exc_info=True)

    async def _save_transcript(self, guild: discord.Guild, case: ModCaseSchema, thread: discord.Thread) -> None:
        """Read the whole thread oldest first (cap 2000) and merge it into the case's saved transcript.

        Uploads every attachment the site doesn't have a copy of yet. A failure logs a warning; the caller's close
        still completes.
        """
        self._tracked_threads.pop(thread.id, None)
        try:
            messages = [message async for message in thread.history(limit=TRANSCRIPT_MAX_MESSAGES, oldest_first=True)]
            wanted = await self.bot.api.save_case_transcript(
                guild.id,
                case.case_number,
                CaseTranscript(messages=[case_message_in(message) for message in messages]),
            )
        except discord.HTTPException, APIError:
            logger.warning("Couldn't save the transcript for case #%s", case.case_number, exc_info=True)
            return
        await self._upload_wanted_attachments(guild.id, case.case_number, messages, wanted)

    async def _upload_wanted_attachments(
        self, guild_id: int, case_number: int, messages: list[discord.Message], wanted: CaseAttachmentsWanted
    ) -> None:
        """Upload every attachment the site asked for, reading bytes only for ones within the size cap."""
        if not wanted.wanted:
            return
        messages_by_id = {message.id: message for message in messages}
        for ref in wanted.wanted:
            message = messages_by_id.get(ref.message_id)
            if message is None:
                continue
            attachment = discord.utils.get(message.attachments, id=ref.attachment_id)
            if attachment is None or attachment.size > ATTACHMENT_MAX_BYTES:
                continue
            try:
                data = await attachment.read()
                await self.bot.api.upload_case_message_attachment(
                    guild_id, case_number, ref.message_id, ref.attachment_id, data, attachment.content_type
                )
            except discord.HTTPException, APIError:
                logger.warning(
                    "Couldn't upload attachment %s on message %s for case #%s",
                    ref.attachment_id,
                    ref.message_id,
                    case_number,
                    exc_info=True,
                )

    # --- Live transcript capture ------------------------------------------------------------------------------

    async def _record_message(
        self, guild_id: int, case_number: int, message: discord.Message, *, edited_at: datetime | None = None
    ) -> None:
        """PUT one message to its case's live transcript, then upload any attachment the site wants. Never raises."""
        try:
            wanted = await self.bot.api.upsert_case_message(
                guild_id, case_number, message.id, case_message_in(message, edited_at=edited_at)
            )
        except APIError:
            logger.warning("Couldn't record message %s for case #%s", message.id, case_number, exc_info=True)
            return
        await self._upload_wanted_attachments(guild_id, case_number, [message], wanted)

    async def _forget_message(self, guild_id: int, case_number: int, message_id: int) -> None:
        """Mark a thread message deleted; a 404 (it was never recorded) is fine, anything else is just logged."""
        try:
            await self.bot.api.delete_case_message(guild_id, case_number, message_id)
        except NotFoundError:
            pass
        except APIError:
            logger.warning(
                "Couldn't record the deletion of message %s for case #%s", message_id, case_number, exc_info=True
            )

    async def _fetch_tracked_message(self, channel_id: int, message_id: int) -> discord.Message | None:
        """Re-fetch an edited message that wasn't in the gateway cache."""
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, discord.Thread):
            return None
        try:
            return await channel.fetch_message(message_id)
        except discord.HTTPException:
            return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Record every message posted in a tracked report/response thread, including the bot's own."""
        tracked = self._tracked_threads.get(message.channel.id)
        if tracked is None:
            return
        guild_id, case_number = tracked
        await self._record_message(guild_id, case_number, message)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Record an edited message in a tracked thread, with its new ``edited_at``."""
        tracked = self._tracked_threads.get(payload.channel_id)
        if tracked is None:
            return
        message = payload.cached_message or await self._fetch_tracked_message(payload.channel_id, payload.message_id)
        if message is None:
            return
        guild_id, case_number = tracked
        edited_at = message.edited_at or discord.utils.utcnow()
        await self._record_message(guild_id, case_number, message, edited_at=edited_at)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Record a deleted message's last known text if cached, then mark it deleted in a tracked thread."""
        tracked = self._tracked_threads.get(payload.channel_id)
        if tracked is None:
            return
        guild_id, case_number = tracked
        if payload.cached_message is not None:
            await self._record_message(guild_id, case_number, payload.cached_message)
        await self._forget_message(guild_id, case_number, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        """:meth:`on_raw_message_delete`, for every message in one bulk delete."""
        tracked = self._tracked_threads.get(payload.channel_id)
        if tracked is None:
            return
        guild_id, case_number = tracked
        for message in payload.cached_messages:
            await self._record_message(guild_id, case_number, message)
        for message_id in payload.message_ids:
            await self._forget_message(guild_id, case_number, message_id)

    # --- Idle report/response threads -------------------------------------------------------------------------

    async def handle_idle_prompt(
        self, interaction: discord.Interaction[SideQuestBot], number: int, action: str, clicker: discord.Member
    ) -> None:
        """**Close** or **Keep open** on an idle prompt; replies via response or followup depending on ``action``."""
        guild = interaction.guild
        if guild is None:
            return
        try:
            case = await self.bot.api.get_case(guild.id, number)
        except APIError:
            await interaction.response.send_message(
                "Couldn't load that right now. Try again in a minute.", ephemeral=True
            )
            return
        is_report = case.action is CaseAction.REPORT
        handler = is_handler(clicker)
        if not handler and not (is_report and clicker.id == case.reporter_id):
            message = _NOT_ALLOWED_IDLE if is_report else _NOT_A_HANDLER
            await interaction.response.send_message(message, ephemeral=True)
            return
        if action == "keep":
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._keep_thread_open(guild, case, clicker, interaction.message)
            return
        if handler:
            modal = CloseReportModal(self, number) if is_report else CloseResponseModal(self, number)
            await interaction.response.send_modal(modal)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.close_report(interaction, number, None, by_reporter=True)

    async def _keep_thread_open(
        self, guild: discord.Guild, case: ModCaseSchema, clicker: discord.Member, prompt_message: discord.Message | None
    ) -> None:
        """Delete the idle prompt and say who kept the thread open, which resets its inactivity clock."""
        if prompt_message is not None:
            try:
                await prompt_message.delete()
            except discord.HTTPException:
                logger.warning("Couldn't delete the idle prompt for case #%s", case.case_number, exc_info=True)
        await self._post_in_thread(guild, case, f"{clicker.mention} kept this open.")

    @tasks.loop(minutes=IDLE_LOOP_MINUTES)
    async def _idle_loop(self) -> None:
        guild = self.bot.get_guild(_web_settings().GUILD_ID)
        me = self.bot.user
        if guild is None or me is None:
            return
        offset = 0
        while True:
            try:
                page = await self.bot.api.list_cases(guild.id, limit=IDLE_CASE_PAGE_SIZE, offset=offset)
            except APIError:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Couldn't list cases for the idle-thread check in guild %s", guild.id, exc_info=True)
                return
            for case in page:
                if case.action in THREAD_CASE_ACTIONS and case.status == "open" and case.thread_id is not None:
                    await self._check_idle_case(guild, case, me.id)
            if len(page) < IDLE_CASE_PAGE_SIZE:
                return
            offset += IDLE_CASE_PAGE_SIZE

    async def _check_idle_case(self, guild: discord.Guild, case: ModCaseSchema, bot_user_id: int) -> None:
        if case.thread_id is None:
            return
        thread = await self._resolve_thread(guild, case.thread_id)
        if thread is None:
            return
        last_message = await self._last_message(thread)
        idle_since = last_message.created_at if last_message is not None else thread.created_at
        if idle_since is None:
            return
        idle_for = discord.utils.utcnow() - idle_since
        is_prompt = (
            last_message is not None
            and last_message.author.id == bot_user_id
            and bool(last_message.embeds)
            and last_message.embeds[0].title == IDLE_PROMPT_TITLE
        )
        if is_prompt:
            if idle_for >= AUTO_CLOSE_AFTER_PROMPT:
                await self._auto_close(guild, case)
            return
        if idle_for >= IDLE_PROMPT_AFTER:
            await self._post_idle_prompt(thread, case)

    @staticmethod
    async def _resolve_thread(guild: discord.Guild, thread_id: int) -> discord.Thread | None:
        """The case's thread from cache, then a fetch; ``None`` (with a debug log) if it's gone or hidden."""
        thread = guild.get_thread(thread_id)
        if thread is not None:
            return thread
        try:
            fetched = await guild.fetch_channel(thread_id)
        except discord.NotFound, discord.Forbidden:
            logger.debug("Thread %s for an idle-check case is gone", thread_id)
            return None
        return fetched if isinstance(fetched, discord.Thread) else None

    @staticmethod
    async def _last_message(thread: discord.Thread) -> discord.Message | None:
        try:
            async for message in thread.history(limit=1, oldest_first=False):
                return message
        except discord.HTTPException:
            return None
        return None

    async def _post_idle_prompt(self, thread: discord.Thread, case: ModCaseSchema) -> None:
        try:
            if thread.archived:
                await thread.edit(archived=False)
            await thread.send(
                embed=build_idle_prompt_embed(case),
                view=build_idle_prompt_view(case),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Couldn't post the idle prompt for case #%s", case.case_number, exc_info=True)

    async def _auto_close(self, guild: discord.Guild, case: ModCaseSchema) -> None:
        try:
            updated = await self.bot.api.update_case(
                guild.id, case.case_number, ModCaseUpdate(status="closed", resolution=AUTO_CLOSE_NOTE)
            )
        except APIError:
            logger.warning("Couldn't auto-close case #%s", case.case_number, exc_info=True)
            return
        if case.action is CaseAction.REPORT:
            closing = f"**This report is closed.** {AUTO_CLOSE_NOTE}"
            await self._finish_closing_report(guild, updated, closing, hint=None)
        else:
            closing = f"**This is closed.** {AUTO_CLOSE_NOTE}"
            await self._finish_closing_response(guild, updated, closing)

    @_idle_loop.before_loop
    async def _before_idle_loop(self) -> None:
        await self.bot.wait_until_ready()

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

    async def _refresh_thread_panel(
        self, thread: discord.Thread, case: ModCaseSchema, *, title: str, view: discord.ui.View
    ) -> None:
        """Redraw the thread's first post, so its **Close** button goes once the report or response is closed."""
        me = self.bot.user
        if me is None:
            return
        try:
            async for message in thread.history(limit=REPORT_MESSAGE_SEARCH_LIMIT, oldest_first=True):
                if message.author.id == me.id and message.embeds and message.embeds[0].title == title:
                    await message.edit(view=view)
                    return
        except discord.HTTPException:
            logger.warning("Couldn't update the thread post for case #%s", case.case_number, exc_info=True)

    async def _find_alert(
        self, guild: discord.Guild, number: int, hint: discord.Message | None
    ) -> discord.Message | None:
        """Report ``number``'s alert in ``#moderator-only``: ``hint`` if that's it, else from recent history."""
        channel = find_text_channel(guild, ALERT_CHANNEL_NAME)
        me = self.bot.user
        if channel is None or me is None:
            return None
        title = f"Report #{number}"

        def is_alert(message: discord.Message) -> bool:
            return (
                message.channel.id == channel.id
                and message.author.id == me.id
                and bool(message.embeds)
                and message.embeds[0].title == title
            )

        if hint is not None and is_alert(hint):
            return hint
        try:
            async for message in channel.history(limit=REPORT_MESSAGE_SEARCH_LIMIT):
                if is_alert(message):
                    return message
        except discord.HTTPException:
            logger.warning("Couldn't look for the alert for report #%s", number, exc_info=True)
        return None

    async def _refresh_alert(
        self,
        guild: discord.Guild,
        case: ModCaseSchema,
        *,
        hint: discord.Message | None,
        new_action: str | None = None,
    ) -> None:
        """Redraw the alert for ``case``, keeping the actions already listed on it."""
        message = await self._find_alert(guild, case.case_number, hint)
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

    # --- The panel in #rules --------------------------------------------------------------------------------------

    @tasks.loop(minutes=SYNC_INTERVAL_MINUTES)
    async def _sync_loop(self) -> None:
        guild = self.bot.get_guild(_web_settings().GUILD_ID)
        me = self.bot.user
        if guild is None or me is None:
            return
        await self._refresh_tracked_threads(guild.id)
        channel = find_text_channel(guild, PANEL_CHANNEL_NAME)
        if channel is None:
            return
        try:
            for target, overwrite in thread_posting_fixes(channel.overwrites, guild.default_role).items():
                await channel.set_permissions(
                    target, overwrite=overwrite, reason="Let people post in their private report threads"
                )
            await sync_pinned_post(
                channel, me.id, build_panel_embed(), view=build_panel_view(), pin_reason="Report panel"
            )
        except discord.HTTPException:
            # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
            logger.warning(
                "Couldn't sync the report panel in #%s in guild %s", PANEL_CHANNEL_NAME, guild.id, exc_info=True
            )

    @_sync_loop.before_loop
    async def _before_sync_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _refresh_tracked_threads(self, guild_id: int) -> None:
        """Rebuild the open report/response thread set from the API's case list, newest cases first."""
        tracked: dict[int, tuple[int, int]] = {}
        offset = 0
        while True:
            try:
                page = await self.bot.api.list_cases(guild_id, limit=IDLE_CASE_PAGE_SIZE, offset=offset)
            except APIError:
                logger.warning("Couldn't refresh tracked report/response threads in guild %s", guild_id, exc_info=True)
                return
            for case in page:
                if case.action in THREAD_CASE_ACTIONS and case.status == "open" and case.thread_id is not None:
                    tracked[case.thread_id] = (guild_id, case.case_number)
            if len(page) < IDLE_CASE_PAGE_SIZE:
                break
            offset += IDLE_CASE_PAGE_SIZE
        self._tracked_threads = tracked


async def setup(bot: SideQuestBot) -> None:
    """Register the cog, its persistent buttons, and the Report message/member context-menu commands."""
    bot.add_dynamic_items(MakeReportButton, ReportActionButton, ThreadCloseButton, AskSideButton, ResponseCloseButton)
    bot.tree.add_command(report_message)
    bot.tree.add_command(report_member)
    await bot.add_cog(ReportsCog(bot))
