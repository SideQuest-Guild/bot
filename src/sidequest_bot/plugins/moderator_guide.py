"""Pinned guide in ``#moderator-only``: what a case is, how members report, and how officers handle cases.

A case is the bot's numbered record of one action a moderator took with ``/warn`` through ``/unban`` (see
:mod:`~sidequest_bot.plugins.moderation`), that automod took, or of one member's report (see
:mod:`~sidequest_bot.plugins.reports`). The guide is the one place that explains the whole flow to officers.

Every hour the bot keeps the guide in the site guild's (``WEB_GUILD_ID``) ``#moderator-only`` with
:func:`~sidequest_bot.lib.channel_sync.sync_pinned_post`: it edits the guide if the text changed (it names the
configured log channel and ``#rules``, which can move), or posts and pins one if it's missing. It never creates the
channel and never touches any other message there, such as report alerts or case logs.
"""

import logging
from functools import lru_cache
from typing import Final

import discord
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.channel_sync import find_text_channel, sync_pinned_post
from sidequest_bot.lib.embeds import Colors, make_embed
from sidequest_bot.plugins.reports import ALERT_CHANNEL_NAME, PANEL_CHANNEL_NAME
from sidequest_common.settings import WebSettings

logger = logging.getLogger(__name__)

SYNC_INTERVAL_HOURS: Final = 1
HISTORY_LIMIT: Final = 100
"""Recent messages searched for the guide when it isn't among the pins (pinning failed, or someone unpinned it)."""
GUIDE_TITLE: Final = "How moderation cases work"
"""The guide's embed title, which is also how the bot finds its own post again."""

_DESCRIPTION: Final = (
    "A case is the bot's numbered record of one moderation action or one member's report: who, what, which "
    "officer, and why. Actions and reports share one numbering."
)

_REPORTS: Final = (
    "Anyone can report privately: the **Make a report** button pinned in {panel}, `/report`, or right-click a "
    "message or a member, then Apps, **Report message** or **Report member**. Each report opens a private thread "
    "under {panel} that only the reporter and the Quest Masters and Quest Guides can see; talk with the reporter "
    "there. Its alert lands here with buttons:\n"
    "**Claim**: you're handling it.\n"
    "**Warn**, **Timeout**, **Kick**, **Ban**: acts on the member it's about, as its own case linked to the report.\n"
    "**Ask for their side**: opens a new private thread with just the named member and the officers, under "
    "{panel}. They never see the report, the reporter, or that thread. `/askside member report` does the same for "
    "anyone, such as a witness.\n"
    "**Incident**: groups this report into a new or existing incident (see below).\n"
    "**Close**: your closing note goes to the reporter in the thread, which is then locked. The reporter can close "
    "it too, with **Close report** in the thread."
)

_INCIDENTS: Final = (
    "Related cases, such as a report, the member's side, and any action taken, can share one numbered incident so "
    "officers see the whole story in one place. Click **Incident** on a report's alert, or use `/incident new "
    "title cases`, `add`, `remove`, `show`, `close` and `reopen`. Each incident keeps its own post here, listing "
    "every case oldest first, and shows with its cases and saved transcripts on the [Officers page]({url}), "
    "Moderation tab."
)

_TRANSCRIPTS: Final = (
    "Closing a report or a response thread, by anyone, saves everything said in it as a transcript. Officers can "
    "read it on the [Officers page]({url}); nobody else can."
)

_IDLE_THREADS: Final = (
    "Two days with no new messages in a report or response thread and the bot asks, right there, whether it should "
    "stay open or close; the reporter (for a report) or any officer can answer. Left unanswered for a day, it "
    "closes itself with a note saying so."
)

_COMMANDS: Final = (
    "Each of these opens a case too. Run them in any channel; only you see the reply.\n"
    "`/warn member reason`: a warning on record, nothing more.\n"
    "`/timeout member duration reason`: mutes them for `10m`, `1h30m`, `2d` and so on, up to 28 days.\n"
    "`/untimeout member [reason]`: lifts a timeout early.\n"
    "`/kick member [reason]`: removes them; they can rejoin with an invite.\n"
    "`/ban user [reason] [delete_message_days]`: works by ID even if they've left, and can delete up to 7 days of "
    "their messages.\n"
    "`/unban user_id [reason]`: lifts a ban.\n"
    "**Automod** opens one too, with the bot as moderator, whenever it deletes an invite or link, or catches "
    "mention spam or a message flood (which can also time them out)."
)

_WHAT_HAPPENS: Final = (
    "1. The bot refuses if the member is you, the bot, the server owner, or has a top role at or above yours or "
    "the bot's.\n"
    "2. It DMs the member the action and your reason, if their DMs are open (not for `/unban`).\n"
    "3. It takes the action, gives the case the next number, and posts it to {log}.\n"
    "4. It tells you the case number."
)

_TALKING: Final = (
    "The bot's DM to a member you acted on is a one-way notice: a reply to it reaches nobody. To hear them out, DM "
    "them yourself."
)

_REVIEWING: Final = (
    "`/cases [member]`: the 10 latest cases, reports included, or one member's.\n"
    "`/case number`: one case or report in full.\n"
    "`/reason number text`: rewrites a case's reason. The member isn't told.\n"
    "Cases can't be deleted.\n"
    "Quest Masters can also browse every case and edit reasons on the [Officers page]({url}), Moderation tab. "
    "A member's cases also show in their detail on the Members tab."
)

_MENUS: Final = (
    "A kick, ban or timeout through Discord's own right-click menu shows up in {log} but gets no case number, and "
    "the member gets no DM from the bot. Discord's own AutoMod alerts aren't cases either."
)


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: ``GUILD_ID`` and ``BASE_URL`` for the site link."""
    return WebSettings()


def build_guide_embed(*, log_channel_id: int | None, panel_mention: str, base_url: str) -> discord.Embed:
    """The guide, naming the configured log channel and the report panel's channel, and linking the Moderation tab."""
    log = f"<#{log_channel_id}>" if log_channel_id is not None else "the server log (none set yet: `/logging channel`)"
    url = f"{base_url.rstrip('/')}/officers/#moderation"
    embed = make_embed(GUIDE_TITLE, _DESCRIPTION, color=Colors.PURPLE, timestamp=False)
    embed.add_field(name="Reports from members", value=_REPORTS.format(panel=panel_mention), inline=False)
    embed.add_field(name="Incidents", value=_INCIDENTS.format(url=url), inline=False)
    embed.add_field(name="Acting without a report", value=_COMMANDS, inline=False)
    embed.add_field(name="What happens when you act", value=_WHAT_HAPPENS.format(log=log), inline=False)
    embed.add_field(name="Talking with the member", value=_TALKING, inline=False)
    embed.add_field(name="Transcripts", value=_TRANSCRIPTS.format(url=url), inline=False)
    embed.add_field(name="Idle threads", value=_IDLE_THREADS, inline=False)
    embed.add_field(name="Reviewing cases", value=_REVIEWING.format(url=url), inline=False)
    embed.add_field(name="Use the commands, not Discord's menus", value=_MENUS.format(log=log), inline=False)
    return embed


class ModeratorGuideCog(commands.Cog):
    """Keeps the moderation cases guide pinned and current in the site guild's ``#moderator-only``."""

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._sync_loop.start()

    async def cog_unload(self) -> None:
        """Stop the sync loop when the cog is unloaded."""
        self._sync_loop.cancel()

    @tasks.loop(hours=SYNC_INTERVAL_HOURS)
    async def _sync_loop(self) -> None:
        guild = self.bot.get_guild(_web_settings().GUILD_ID)
        me = self.bot.user
        if guild is None or me is None:
            return
        channel = find_text_channel(guild, ALERT_CHANNEL_NAME)
        if channel is None:
            return
        try:
            config = await self.bot.configs.get(guild.id)
        except APIError:
            # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
            logger.warning("Failed to fetch guild config for the moderator guide in guild %s", guild.id, exc_info=True)
            return
        panel = find_text_channel(guild, PANEL_CHANNEL_NAME)
        embed = build_guide_embed(
            log_channel_id=config.log_channel_id,
            panel_mention=panel.mention if panel is not None else f"#{PANEL_CHANNEL_NAME}",
            base_url=_web_settings().BASE_URL,
        )
        try:
            await sync_pinned_post(
                channel, me.id, embed, pin_reason="Moderation cases guide", history_limit=HISTORY_LIMIT
            )
        except discord.HTTPException:
            logger.warning(
                "Couldn't sync the moderator guide in #%s in guild %s", ALERT_CHANNEL_NAME, guild.id, exc_info=True
            )

    @_sync_loop.before_loop
    async def _before_sync_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: SideQuestBot) -> None:
    """Register the cog."""
    await bot.add_cog(ModeratorGuideCog(bot))
