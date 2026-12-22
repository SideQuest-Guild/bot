"""The SideQuest Herald: the weekly newsletter, posted as one embed with a generated front-page image.

Every :data:`POLL_INTERVAL_SECONDS`, for each guild with a channel named ``#news`` that is also a Discord **News**
(Announcement) channel — ``discord.ChannelType.news`` *and* that exact name, never the first Announcement channel
found or a text channel merely called "announcements" — calls ``POST /weekly/dispatch``. The website decides
what's due (Monday's issue, an optional Sunday preview, and any newly-earned cosmetic-role rewards) and restricts
this to its one configured guild; the bot only renders and posts what comes back, then acks it. A guild with no
``#news`` channel is never dispatched to, polled, or posted in: Herald has no side effects there.

Posting is idempotent across restarts: before sending, the news (or officer) channel's recent history is checked
for an embed already carrying that week's footer marker. Found: just ack it again (the earlier ack may have been
the step that was lost). Missing: post it, then ack with the new message id. ``dispatch_weekly`` only offers an
issue/preview once the website sees it acked, so this never double-posts across a restart either.

Each WoW: Forever feed scan (``forever_feed.py``), the items already fetched that tick are categorized into
Professions/Classes/Raids/Dungeons/Blue posts lines and sent to ``POST /weekly/changes`` for the website's durable
weekly digest, deduped in memory by ``(category, url, text)`` so an item sitting in the feed for days (it's
reconsidered every tick until it ages out) isn't resent unless its text actually changed.

Rewards (cosmetic roles only, by a fixed safe name: ``Herald: Subscriber`` and friends) are granted as returned;
the bot compares each entitlement to the member's current roles before granting it.
"""

import asyncio
import io
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import discord
from discord.ext import commands, tasks

from sidequest_bot.api_client import (
    APIError,
    NotFoundError,
    WeeklyCategory,
    WeeklyChangeIn,
    WeeklyDispatch,
    WeeklyIssue,
    WeeklyLesson,
    WeeklyMacro,
    WeeklyQuiz,
    WeeklyReward,
    WeeklySection,
)
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.channel_sync import find_text_channel
from sidequest_bot.lib.embeds import Colors, link_button, link_view, make_embed, truncate
from sidequest_bot.lib.instances import DUNGEONS_HIGH, DUNGEONS_LOW, RAIDS
from sidequest_bot.lib.newspaper import render_newspaper
from sidequest_bot.lib.roles import dangerous_permissions, grant_block_reason
from sidequest_bot.plugins.gate_messages import OFFICER_CHANNEL_NAME
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sidequest_bot.plugins.forever_feed import FeedItem

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS: Final = 300
NOT_FOUND_RETRY: Final = timedelta(minutes=10)
"""How long a guild whose weekly routes 404'd is skipped before asking again (the site hasn't deployed them)."""
HISTORY_LIMIT: Final = 50
MAX_LINE_LENGTH: Final = 300

ROLE_PREFIX: Final = "Herald: "
COSMETIC_ROLE_TITLES: Final = frozenset(
    {
        "Subscriber",
        "Regular Reader",
        "Scholar",
        "Cartographer",
        "Correspondent",
        "Guild Photographer",
        "Loremaster",
    }
)
"""Every title ``dispatch_weekly`` may return, without the ``Herald: `` prefix the bot adds to the role name."""
ROLE_COLOR: Final = discord.Colour(0xD8AB5C)  # sidequest-guild.com's gold, matching lib/embeds.Colors.SITE_GOLD

_RAID_NAMES: Final = frozenset(RAIDS)
_DUNGEON_NAMES: Final = frozenset((*DUNGEONS_LOW, *DUNGEONS_HIGH))
_WHITESPACE_RE: Final = re.compile(r"\s+")


NEWS_CHANNEL_NAME: Final = "news"


def _news_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """``guild``'s ``#news`` channel, or ``None``.

    Matched by name *and* type: a News (Announcement) channel named anything else, or an ordinary text channel
    merely named "news", is never used — only the one Discord channel that is both.
    """
    for channel in guild.text_channels:
        if channel.type is discord.ChannelType.news and channel.name == NEWS_CHANNEL_NAME:
            return channel
    return None


def _footer_marker(week: str, *, preview: bool) -> str:
    kind = "Preview" if preview else "Issue"
    return f"SideQuest Herald {kind} \u00b7 Week of {week}"


def _concise(text: str, *, limit: int = MAX_LINE_LENGTH) -> str:
    """``text`` as one flat line, markdown bullets/emphasis stripped, cut to ``limit`` characters."""
    flat = _WHITESPACE_RE.sub(" ", text.replace("*", "").replace("\n", " ")).strip()
    return flat if len(flat) <= limit else f"{flat[: limit - 1].rstrip()}\u2026"


def _instance_category(name: str) -> WeeklyCategory | None:
    """``name``'s Herald category, or ``None`` for a general announcement with no specific dungeon or raid."""
    if name in _RAID_NAMES:
        return "Raids"
    if name in _DUNGEON_NAMES:
        return "Dungeons"
    return None


def categorize_changes(items: Sequence[FeedItem]) -> list[WeeklyChangeIn]:
    """``items`` as concise, categorized change lines for the weekly digest.

    One line per Blizzard post's own headline ("Blue posts"), plus one per class, profession, or named
    dungeon/raid section it has (a post can contribute to several categories at once).
    """
    changes: list[WeeklyChangeIn] = []
    for item in items:
        url, published_at = item.url, item.published_at
        if item.source == "blizzard":
            line = _concise(item.title)
            changes.append(WeeklyChangeIn(category="Blue posts", text=line, url=url, published_at=published_at))
        for wow_class, text in item.class_changes:
            line = _concise(f"{wow_class}: {text}")
            changes.append(WeeklyChangeIn(category="Classes", text=line, url=url, published_at=published_at))
        for profession, text in item.profession_changes:
            line = _concise(f"{profession}: {text}")
            changes.append(WeeklyChangeIn(category="Professions", text=line, url=url, published_at=published_at))
        for name, text in item.instance_changes:
            category = _instance_category(name)
            if category is None:
                continue
            line = _concise(f"{name}: {text}")
            changes.append(WeeklyChangeIn(category=category, text=line, url=url, published_at=published_at))
    return changes


def _resolve_url(base_url: str, url: str) -> str | None:
    """``url`` as an absolute link, or ``None`` if it's empty. Already-absolute ``https`` links pass through."""
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    return f"{base_url.rstrip('/')}/{url.lstrip('/')}"


EMBED_TOTAL_LIMIT: Final = 6000
"""Discord's hard cap on an embed's title + description + author name + footer text + every field's name+value."""
MAX_FIELDS: Final = 25
MAX_FIELD_LENGTH: Final = 1024


def _section_field(section: WeeklySection, base_url: str) -> tuple[str, str] | None:
    if not section.lines:
        return None
    line = section.lines[0]
    text = re.sub(r"([\\`*_\[\]~|])", r"\\\1", truncate(line.text, 125))
    resolved = _resolve_url(base_url, line.url)
    link = f"[{text}]({resolved})" if resolved else text
    value = link if len(link) <= MAX_FIELD_LENGTH else text
    return truncate(section.title, 256), value


def _lesson_field(lesson: WeeklyLesson) -> tuple[str, str] | None:
    value = lesson.tip or next(iter(lesson.body), "")
    return (f"Handbook: {lesson.title}", truncate(value, 200)) if value else None


def _macros_field(macros: Sequence[WeeklyMacro]) -> tuple[str, str] | None:
    if not macros:
        return None
    return "Macros to try", truncate("\n".join(f"{m.wow_class}: {m.title}" for m in macros), 250)


def _quiz_field(quiz: WeeklyQuiz) -> tuple[str, str] | None:
    if not quiz.question:
        return None
    return "Quiz", truncate(quiz.question, 250)


def build_issue_embed(issue: WeeklyIssue, base_url: str, *, preview: bool) -> discord.Embed:
    """A compact embed for the week's issue: only the pieces that have real content.

    One story per section. The linked issue has the full roundup, copyable macros and quiz form.
    """
    title = f"Preview: {issue.headline}" if preview else issue.headline
    author_name = f"The SideQuest Herald \u2014 No. {issue.number}"
    footer_text = _footer_marker(issue.week, preview=preview)
    description = issue.intro if issue.intro and issue.intro != issue.headline else None

    embed = make_embed(title, description, color=Colors.SITE_GOLD)
    embed.set_author(name=author_name)
    if issue.cover.startswith("https://"):
        embed.set_thumbnail(url=issue.cover)

    # Priority order: the categorized changes first, least-essential extras last; each is only added while it
    # still fits the 6000-character total, so a long issue loses its extras before it loses its news.
    candidates = [_section_field(section, base_url) for section in issue.sections]
    candidates += [
        _lesson_field(issue.lesson),
        _macros_field(issue.macros),
        _quiz_field(issue.quiz),
        (("Hunt", truncate(issue.hunt.clue, 250)) if issue.hunt is not None and issue.hunt.clue else None),
        (("Prize", truncate(issue.prize, 250)) if issue.prize else None),
        (("Cover", truncate(issue.caption, 1024)) if issue.caption and issue.caption != issue.headline else None),
    ]

    used = len(title) + len(author_name) + len(footer_text) + len(description or "")
    for field in candidates:
        if field is None or len(embed.fields) >= MAX_FIELDS:
            continue
        name, value = field
        added = len(name) + len(value)
        if used + added > EMBED_TOTAL_LIMIT:
            continue
        embed.add_field(name=name, value=value, inline=False)
        used += added

    embed.set_footer(text=footer_text)
    return embed


def _channel_override_block_reason(role: discord.Role, guild: discord.Guild) -> str | None:
    """Why ``role`` must not be granted despite passing ``grant_block_reason``.

    A channel override can grant it a moderator/admin permission the role itself doesn't carry (an officer can
    scope permissions per channel), so every channel is checked too.
    """
    for channel in guild.channels:
        allowed, _denied = channel.overwrites_for(role).pair()
        if risky := dangerous_permissions(allowed):
            return f"{role.mention} has {', '.join(risky)} via an override in {channel.mention}."
    return None


def build_issue_view(base_url: str, week: str, *, preview: bool) -> discord.ui.View:
    """Link buttons to the issue and this week's events; no callback, so no timeout concerns.

    A preview links to the live desk preview (``#desk``), never the permanent ``?week=`` page: the preview's
    week may not be published yet.
    """
    root = base_url.rstrip("/")
    read_more = f"{root}/weekly/?preview=1#desk" if preview else f"{root}/weekly/?week={week}"
    return link_view(link_button("Read the Herald", read_more), link_button("This week's events", f"{root}/events/"))


class HeraldCog(commands.Cog):
    """Weekly Herald dispatch, plus the Forever feed's change-collection hook."""

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._web = WebSettings()
        self._sent: dict[int, set[tuple[str, str, str]]] = {}
        """Per-guild ``(category, url, text)`` already posted to ``/weekly/changes``, so a change still sitting in
        the Forever feed days later isn't resent unless its text changed."""
        self._not_found_at: dict[int, datetime] = {}
        self._feed_ready = asyncio.Event()
        self._dispatch_loop.start()

    async def cog_unload(self) -> None:
        """Stop the dispatch poll."""
        self._dispatch_loop.cancel()

    # --- Forever feed integration --------------------------------------------------------------------------

    def wants_changes(self, guild_id: int) -> bool:
        """Whether ``guild_id`` has a News channel, so its Forever feed changes are worth collecting at all."""
        guild = self.bot.get_guild(guild_id)
        return guild is not None and _news_channel(guild) is not None

    async def collect_changes(self, guild: discord.Guild, items: Sequence[FeedItem]) -> None:
        """Send this tick's new, categorized change lines to the weekly digest. No-op once nothing is new."""
        sent = self._sent.setdefault(guild.id, set())
        candidates = categorize_changes(items)
        fresh = [change for change in candidates if (change.category, change.url, change.text) not in sent]
        if fresh:
            await self.bot.api.post_weekly_changes(guild.id, fresh)
            sent.update((change.category, change.url, change.text) for change in fresh)
        self._feed_ready.set()

    # --- Dispatch loop --------------------------------------------------------------------------------------

    @tasks.loop(seconds=POLL_INTERVAL_SECONDS)
    async def _dispatch_loop(self) -> None:
        for guild in list(self.bot.guilds):
            news = _news_channel(guild)
            if news is None:
                continue  # no News channel: no side effects in this guild
            skipped_at = self._not_found_at.get(guild.id)
            if skipped_at is not None and datetime.now(UTC) - skipped_at < NOT_FOUND_RETRY:
                continue
            try:
                result = await self.bot.api.dispatch_weekly(guild.id)
            except NotFoundError:
                if skipped_at is None:
                    logger.info("Guild %s has no weekly routes yet; retrying every %s", guild.id, NOT_FOUND_RETRY)
                self._not_found_at[guild.id] = datetime.now(UTC)
                continue
            except APIError:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Weekly dispatch failed for guild %s", guild.id, exc_info=True)
                continue
            self._not_found_at.pop(guild.id, None)
            await self._handle_dispatch(guild, news, result)
            # Only a successful dispatch proves this is the configured guild.
            for title in sorted(COSMETIC_ROLE_TITLES - {reward.title for reward in result.rewards}):
                await self._ensure_role(guild, title)

    @_dispatch_loop.before_loop
    async def _before_dispatch_loop(self) -> None:
        await self.bot.wait_until_ready()
        # The issue is immutable. Let the first feed pass store its changes
        # before sealing it, but never let a source outage stop publication.
        if self.bot.get_cog("ForeverFeedCog") is not None:
            try:
                await asyncio.wait_for(self._feed_ready.wait(), timeout=90)
            except TimeoutError:
                logger.warning("Publishing the Herald with stored changes; first feed pass timed out")

    async def _handle_dispatch(self, guild: discord.Guild, news: discord.TextChannel, result: WeeklyDispatch) -> None:
        if result.issue is not None:
            await self._publish(guild, news, result.issue, preview=False)
        if result.correction is not None:
            await self._correct(guild, news, result.correction.issue, result.correction.message_id)
        if result.preview is not None:
            officers = find_text_channel(guild, OFFICER_CHANNEL_NAME)
            if officers is not None:
                await self._publish(guild, officers, result.preview, preview=True)
        if result.rewards:
            await self._grant_rewards(guild, result.rewards)

    async def _correct(
        self, guild: discord.Guild, news: discord.TextChannel, issue: WeeklyIssue, message_id: int
    ) -> None:
        try:
            message = await news.fetch_message(message_id)
            marker = _footer_marker(issue.week, preview=False)
            if message.author != self.bot.user or not any(e.footer.text == marker for e in message.embeds):
                logger.warning("Refusing to replace unrelated News message %s", message_id)
                return
            embed, file = await self._front_page(issue, preview=False)
            await message.edit(embed=embed, attachments=[file])
            await self.bot.api.ack_weekly(
                guild.id, issue.week, preview=False, message_id=message_id, revision=issue.revision
            )
        except discord.HTTPException, APIError:
            logger.warning("Couldn't correct Herald message %s", message_id, exc_info=True)

    async def _front_page(self, issue: WeeklyIssue, *, preview: bool) -> tuple[discord.Embed, discord.File]:
        embed = build_issue_embed(issue, self._web.BASE_URL, preview=preview)
        embed.set_image(url="attachment://herald.png")
        image = await asyncio.to_thread(render_newspaper, issue)
        return embed, discord.File(io.BytesIO(image), filename="herald.png", description=issue.headline)

    async def _publish(
        self, guild: discord.Guild, channel: discord.TextChannel, issue: WeeklyIssue, *, preview: bool
    ) -> None:
        marker = _footer_marker(issue.week, preview=preview)
        try:
            message = await self._find_existing(channel, marker)
        except discord.HTTPException:
            # A failed history read is not evidence that we haven't already posted.
            logger.warning("Couldn't check Herald history in channel %s", channel.id, exc_info=True)
            return
        if message is None:
            embed, file = await self._front_page(issue, preview=preview)
            view = build_issue_view(self._web.BASE_URL, issue.week, preview=preview)
            try:
                message = await channel.send(embed=embed, view=view, file=file)
            except discord.HTTPException:
                logger.warning("Couldn't post the Herald in channel %s", channel.id, exc_info=True)
                return
        try:
            await self.bot.api.ack_weekly(guild.id, issue.week, preview=preview, message_id=message.id)
        except APIError:
            logger.warning("Couldn't ack the Herald for guild %s (week %s)", guild.id, issue.week, exc_info=True)

    async def _find_existing(self, channel: discord.TextChannel, marker: str) -> discord.Message | None:
        """The bot's own message in ``channel`` already carrying ``marker``'s footer, if a restart lost the ack."""
        me = self.bot.user
        if me is None:
            return None
        async for message in channel.history(limit=HISTORY_LIMIT):
            if message.author.id == me.id and any(
                embed.footer is not None and embed.footer.text == marker for embed in message.embeds
            ):
                return message
        return None

    async def _grant_rewards(self, guild: discord.Guild, rewards: Sequence[WeeklyReward]) -> None:
        for reward in rewards:
            if reward.title not in COSMETIC_ROLE_TITLES:
                logger.warning("Weekly reward for guild %s named an unknown title %r; skipping", guild.id, reward.title)
                continue
            try:
                discord_id = int(reward.discord_id)
            except ValueError:
                logger.warning(
                    "Weekly reward for guild %s had a non-numeric discord_id %r", guild.id, reward.discord_id
                )
                continue
            member = guild.get_member(discord_id)
            if member is None:
                try:
                    member = await guild.fetch_member(discord_id)
                except discord.HTTPException:
                    logger.warning("Couldn't find member %s in guild %s for a weekly reward", discord_id, guild.id)
                    continue
            await self._grant_role(guild, member, reward.title)

    async def _grant_role(self, guild: discord.Guild, member: discord.Member, title: str) -> None:
        role = await self._ensure_role(guild, title)
        if role is None:
            return
        if role in member.roles:
            return
        reason = grant_block_reason(role) or _channel_override_block_reason(role, guild)
        if reason is not None:
            logger.warning("Refusing to grant %s in guild %s: %s", role.name, guild.id, reason)
            return
        try:
            await member.add_roles(role, reason="SideQuest Herald weekly reward")
        except discord.HTTPException:
            logger.warning("Couldn't grant %s to %s in guild %s", role.name, member.id, guild.id, exc_info=True)

    async def _ensure_role(self, guild: discord.Guild, title: str) -> discord.Role | None:
        name = f"{ROLE_PREFIX}{title}"
        if (role := discord.utils.get(guild.roles, name=name)) is not None:
            return role
        try:
            return await guild.create_role(
                name=name,
                colour=ROLE_COLOR,
                hoist=False,
                mentionable=False,
                permissions=discord.Permissions.none(),
                reason="SideQuest Herald cosmetic reward role",
            )
        except discord.HTTPException:
            logger.warning("Couldn't create role %s in guild %s", name, guild.id, exc_info=True)
            return None


async def setup(bot: SideQuestBot) -> None:
    """Register the cog."""
    await bot.add_cog(HeraldCog(bot))
