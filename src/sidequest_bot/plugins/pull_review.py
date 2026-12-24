"""After-pull review: seconds after a wipe or kill, posts a stats embed and asks the AI helper for coaching notes.

Every :data:`PULL_POLL_INTERVAL_SECONDS`, polls ``GET /api/guilds/{id}/pulls/pending`` (a pull the site has seen but
hasn't fully handled yet). For each pull:

- Announces a new pull in its configured channel before fetching the guide or waiting for coaching. Saves the
  message id so the same post becomes the recap, even if the bot restarts during analysis.
- If its review is still ``"pending"``, builds a compact aggregate prompt (never raw position tracks) from the
  pull's stats, the matching raid guide boss, and earlier pulls that night, asks the AI helper for a strict-JSON
  coaching review (one retry on bad JSON), and saves it. With no ``AI_API_KEY`` configured, the review is saved as
  ``"skipped"`` instead (the stats embed still posts). A model failure saves ``"failed"``. Either way, a ``"done"``
  review edits the posted message to add the AI headline and its next-pull bullets.

Off unless the site has deployed the ``pulls`` routes; a 404 is treated like ``group_finder``'s softres poll (skip
the guild for a while, retry later), so the bot works before that deploy lands.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError, PendingPull, PullDiscordLink, PullReview
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.embeds import link_button, link_view, make_embed
from sidequest_bot.lib.llm import ChatClient, LLMError
from sidequest_bot.lib.pull_review import (
    RaidGuideCache,
    apply_review_to_embed,
    build_coach_embed,
    build_prompt,
    build_stats_embed,
    compute_analysis,
    match_boss,
    parse_review_json,
    pull_title,
)
from sidequest_bot.plugins.assistant import AssistantSettings
from sidequest_common.settings import WebSettings

logger = logging.getLogger(__name__)

PULL_POLL_INTERVAL_SECONDS = 3
PULL_NOT_FOUND_RETRY = timedelta(minutes=10)
"""How long a guild whose pending-pulls route 404'd is skipped before asking again (the site hasn't deployed it)."""
MAX_JSON_ATTEMPTS = 2
"""One request plus one retry if the model's first reply isn't valid JSON matching the review shape."""
BAD_JSON_RETRY_MESSAGE = (
    "That wasn't valid JSON matching the requested shape. Reply again with only the JSON object, nothing else."
)


class PullReviewCog(commands.Cog):
    """Polls pending pulls, posts stats embeds, and generates AI coaching reviews."""

    pulls_group = app_commands.Group(
        name="pulls",
        description="Configure after-pull reviews.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: SideQuestBot, *, llm: ChatClient | None, http: httpx.AsyncClient | None = None) -> None:
        self.bot = bot
        self.llm = llm
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._guide = RaidGuideCache(self._http, WebSettings().BASE_URL)
        self._not_found_guild_ids: dict[int, datetime] = {}
        """Guild id -> when ``pulls/pending`` last 404'd, mirroring ``group_finder``'s softres poll skip."""
        self._in_flight: dict[str, asyncio.Task[None]] = {}
        self._analysis_lock = asyncio.Lock()
        self._poll_loop.start()

    async def cog_unload(self) -> None:
        """Stop the poll and close the model API and HTTP clients."""
        self._poll_loop.cancel()
        jobs = list(self._in_flight.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if self.llm is not None:
            await self.llm.aclose()
        await self._http.aclose()

    @pulls_group.command(name="channel", description="Set (or clear) the channel after-pull reviews post in.")
    @app_commands.describe(channel="Channel to post after-pull reviews in; omit to clear.")
    async def pulls_channel(
        self, interaction: discord.Interaction[SideQuestBot], channel: discord.TextChannel | None = None
    ) -> None:
        """Set ``pulls/channel``, which ``pulls/pending`` falls back to when a pull has no linked softres sheet."""
        guild = interaction.guild
        if guild is None:
            return
        try:
            await interaction.client.api.set_pull_channel(guild.id, channel.id if channel else None)
        except APIError:
            logger.warning("Couldn't set the pull-review channel for guild %s", guild.id, exc_info=True)
            await interaction.response.send_message("Couldn't save that; try again in a bit.", ephemeral=True)
            return
        message = (
            f"After-pull reviews will post in {channel.mention}." if channel else "After-pull reviews channel cleared."
        )
        await interaction.response.send_message(message, ephemeral=True)

    # --- Poll loop -------------------------------------------------------------------------------------------

    @tasks.loop(seconds=PULL_POLL_INTERVAL_SECONDS)
    async def _poll_loop(self) -> None:
        for guild in list(self.bot.guilds):
            skipped_at = self._not_found_guild_ids.get(guild.id)
            if skipped_at is not None and datetime.now(UTC) - skipped_at < PULL_NOT_FOUND_RETRY:
                continue
            try:
                # A job may finish while this request is returning an older pending snapshot.
                active = set(self._in_flight)
                pending = await self.bot.api.list_pending_pulls(guild.id)
            except NotFoundError:
                if skipped_at is None:
                    logger.info("Guild %s has no pending-pulls route yet; retrying every 10 minutes", guild.id)
                self._not_found_guild_ids[guild.id] = datetime.now(UTC)
                continue
            except APIError:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Pending pull poll failed for guild %s", guild.id, exc_info=True)
                continue
            self._not_found_guild_ids.pop(guild.id, None)
            for pull in pending:
                if pull.id not in active and pull.id not in self._in_flight:
                    self._in_flight[pull.id] = asyncio.create_task(self._handle_pull(guild, pull))

    @_poll_loop.before_loop
    async def _before_poll_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _handle_pull(self, guild: discord.Guild, pull: PendingPull) -> None:
        try:
            message = await self._announce(guild, pull)
            if pull.review_status == "pending":
                # Keep model calls serial without blocking notifications for the next pull.
                async with self._analysis_lock:
                    await self._generate_review(guild, pull, message)
        except Exception:
            logger.exception("Failed handling pull %s for guild %s", pull.id, guild.id)
        finally:
            self._in_flight.pop(pull.id, None)

    async def _announce(
        self, guild: discord.Guild, pull: PendingPull
    ) -> discord.Message | discord.PartialMessage | None:
        if pull.channel_id is None or pull.summary.pug:
            # The API sends no channel for a PUG pull; this is belt-and-suspenders against ever leaking one.
            return None
        channel = guild.get_channel(int(pull.channel_id))
        if not isinstance(channel, discord.TextChannel):
            return None
        if pull.discord_message_id is not None:
            return channel.get_partial_message(int(pull.discord_message_id))
        if pull.review_status == "pending":
            embed = make_embed(
                pull_title(pull.summary.encounter, pull.attempt, pull.summary.boss_hp_pct_end),
                "New pull found. Analyzing…",
            )
        else:
            # A channel may have been configured after the review finished.
            guide = await self._guide.get()
            boss = match_boss(guide, pull.summary.encounter.name) if guide is not None else None
            analysis = compute_analysis(pull.summary, boss)
            embed = build_stats_embed(pull, guide_boss=boss, tanks=analysis.tanks)
        view = link_view(link_button("Open review", pull.url))
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.HTTPException:
            logger.warning("Couldn't announce pull %s", pull.id, exc_info=True)
            return None
        try:
            await self.bot.api.set_pull_discord(
                guild.id, pull.id, PullDiscordLink(message_id=str(message.id), channel_id=str(channel.id))
            )
        except APIError:
            logger.warning("Couldn't record the Discord link for pull %s", pull.id, exc_info=True)
        return message

    async def _generate_review(
        self, guild: discord.Guild, pull: PendingPull, message: discord.Message | discord.PartialMessage | None
    ) -> None:
        guide = await self._guide.get()
        boss = match_boss(guide, pull.summary.encounter.name) if guide is not None else None
        analysis = compute_analysis(pull.summary, boss)
        if self.llm is None:
            review = PullReview(status="skipped")
        else:
            review = await self._ask_llm(self.llm, build_prompt(pull, boss, analysis)) or PullReview(status="failed")
        # A kill has no next attempt: the page and Discord show the kill instead of a plan.
        update: dict[str, object] = {"analysis": analysis}
        if pull.summary.encounter.success:
            update["next_pull"] = []
        review = review.model_copy(update=update)
        try:
            await self.bot.api.set_pull_review(guild.id, pull.id, review)
        except APIError:
            logger.warning("Couldn't save the review for pull %s", pull.id, exc_info=True)
            return
        if message is not None:
            embed = build_stats_embed(pull, guide_boss=boss, tanks=analysis.tanks)
            if review.status == "done":
                apply_review_to_embed(embed, review)
            elif review.status == "failed":
                embed.description = "Coaching notes unavailable. The replay and stats are ready."
            try:
                await message.edit(embed=embed)
            except discord.HTTPException:
                logger.warning("Couldn't update the announcement for pull %s", pull.id, exc_info=True)
            if review.status == "done":
                await self._post_coach_notes(message, pull, review)

    @staticmethod
    async def _ask_llm(llm: ChatClient, prompt: str) -> PullReview | None:
        """Asks the model for a review; retries once if its reply isn't valid JSON matching the shape."""
        messages = [{"role": "user", "content": prompt}]
        for attempt in range(MAX_JSON_ATTEMPTS):
            try:
                reply = await llm.complete(messages)
            except LLMError:
                logger.warning("AI pull review request failed", exc_info=True)
                return None
            review = parse_review_json(reply.text)
            if review is not None:
                return review.model_copy(update={"model": llm.model, "status": "done"})
            if attempt + 1 < MAX_JSON_ATTEMPTS:
                messages.append(reply.message)
                messages.append({"role": "user", "content": BAD_JSON_RETRY_MESSAGE})
        logger.warning("AI pull review reply wasn't valid JSON after %d attempt(s)", MAX_JSON_ATTEMPTS)
        return None

    async def _post_coach_notes(
        self, message: discord.Message | discord.PartialMessage, pull: PendingPull, review: PullReview
    ) -> None:
        """Replies under the stats message with the full coach's notes (once: the review is generated once)."""
        embed = build_coach_embed(pull, review)
        if embed is None:
            return
        try:
            await message.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            logger.warning("Couldn't post the coach's notes for pull %s", pull.id, exc_info=True)


async def setup(bot: SideQuestBot) -> None:
    """Register the cog. AI coaching is on when ``AI_API_KEY`` is set (shared with the ``assistant`` plugin)."""
    settings = AssistantSettings()
    llm = (
        ChatClient(
            settings.BASE_URL, settings.API_KEY.get_secret_value(), settings.MODEL, reasoning=settings.REASONING or None
        )
        if settings.API_KEY is not None
        else None
    )
    await bot.add_cog(PullReviewCog(bot, llm=llm))
    coaching = f", AI coaching using {settings.MODEL}" if llm is not None else " (AI coaching off)"
    logger.info("After-pull review is on%s", coaching)
