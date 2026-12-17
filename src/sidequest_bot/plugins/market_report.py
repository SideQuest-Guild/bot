"""Daily market report: what to gather and what to craft for gold on the guild's auction house.

Every ``CHECK_INTERVAL_SECONDS``, for each guild with ``market_report_channel_id`` configured: once it's at or
after 10:00 America/Chicago and today (Central date) hasn't been posted yet (``GuildConfig.market_report_last_day``),
fetch the daily report via the bot-key ``market-report`` endpoint. No report yet, or one older than
``MARKET_STALE_HOURS``, skips this tick and retries the next one without marking the day posted. Otherwise the bot
posts one message with a market pulse, gathering, crafting and links, then marks the day posted so a
restart or a second tick that same day never double-posts.

Gathering picks are grouped by profession (Herbalism, Mining, Skinning, Fishing, Cloth) with at most one pick per
level band (``1-24``, ``25-44``, ``45-60``), lowest band first, each band's best pick being the first one in it
(sections already rank best first). Crafting picks show each profession's top two. Trim whole picks to stay
under Discord's per-field (1024) and per-message (6000) character limits.
"""

import logging
import re
from datetime import datetime, time, timedelta
from statistics import median
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.embeds import Colors, link_button, link_view, make_embed
from sidequest_bot.plugins.auctions import auction_base_url, format_price, report_house_id, terminal_url
from sidequest_common.schemas import GuildConfigUpdate

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sidequest_common.schemas import MarketCraftPick, MarketGatherPick, MarketItemRef, MarketReport

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 300

GUILD_TZ: Final = ZoneInfo("America/Chicago")
"""US guild: the market report posts on Central time."""

POST_TIME: Final = time(10, 0)
"""Local (Central) time of day the report posts."""

GATHER_PROFESSIONS: Final = ("Herbalism", "Mining", "Skinning", "Fishing", "Cloth")
LEVEL_BANDS: Final = ("1-24", "25-44", "45-60")
"""Level bands used for gathering picks, by a pick's ``min_level``."""
LEVEL_BAND_1_24_MAX = 24
LEVEL_BAND_25_44_MAX = 44
"""Highest ``min_level`` in each of the first two level bands; the rest fall in ``45-60``."""

MONEY_WHOLE_GOLD = 100 * 10000
"""From 100g, money shows whole gold."""
MONEY_GOLD = 10000
"""From 1g, money shows gold and silver."""
MONEY_WHOLE_SILVER = 10 * 100
"""From 10s, money shows whole silver; under that, silver and copper."""

MAX_CRAFT_PICKS = 2
"""Top crafting picks shown per profession."""

FIELD_VALUE_LIMIT = 1024
"""Discord's hard cap on one embed field's value."""

EMBED_TOTAL_LIMIT = 6000
"""Discord's hard cap on the combined length of every embed in one message."""


MAX_FIELDS = 25


def should_post(now: datetime, last_day: str | None) -> str | None:
    """Today's Central ISO date to post the report for, or ``None`` if it isn't time yet or today is already posted."""
    local = now.astimezone(GUILD_TZ)
    if local.time() < POST_TIME:
        return None
    today = local.date().isoformat()
    if last_day == today:
        return None
    return today


def band_for_level(min_level: int) -> str:
    """Which of :data:`LEVEL_BANDS` a gathering pick's ``min_level`` falls into."""
    if min_level <= LEVEL_BAND_1_24_MAX:
        return "1-24"
    if min_level <= LEVEL_BAND_25_44_MAX:
        return "25-44"
    return "45-60"


def band_picks(picks: Sequence[MarketGatherPick]) -> list[MarketGatherPick]:
    """At most one pick per level band, lowest band first; each band's pick is the first (best) one in it."""
    by_band: dict[str, MarketGatherPick] = {}
    for pick in picks:
        by_band.setdefault(band_for_level(pick.min_level), pick)
    return [by_band[band] for band in LEVEL_BANDS if band in by_band]


def format_change(change_pct: float | None) -> str | None:
    """``up 12%`` / ``down 8%`` / ``steady`` (under 1%), or ``None`` without enough history to compare."""
    if change_pct is None:
        return None
    rounded = round(change_pct)
    if rounded == 0:
        return "steady"
    direction = "up" if rounded > 0 else "down"
    return f"{direction} {abs(rounded)}%"


def format_money(copper: int) -> str:
    """``copper`` rounded to what a reader needs: ``128g``, ``4g 24s``, ``34s``, ``1s 90c``, ``33c``.

    Exact coppers on a 400g craft are noise; on a 2s herb they are the price.
    """
    copper = max(copper, 0)
    if copper >= MONEY_WHOLE_GOLD:
        return f"{round(copper / 10000):,}g"
    if copper >= MONEY_GOLD:
        silver = round(copper / 100)
        return format_price(silver * 100)
    if copper >= MONEY_WHOLE_SILVER:
        return f"{round(copper / 100)}s"
    return format_price(copper)


COOLDOWN_DAY_HOURS = 24
COOLDOWN_2DAY_HOURS = 48
COOLDOWN_4DAY_HOURS = 96


def format_sold_per_day(sold_per_day: float) -> str:
    """``round(sold_per_day)`` with a thousands separator, e.g. ``12,040``."""
    return f"{round(sold_per_day):,}"


def format_cooldown(cooldown_hours: float | None) -> str | None:
    """``Once a day.`` / ``Once every 2 days.`` / ``Once every 4 days.`` / ``Once every N hours.``, or ``None``."""
    if cooldown_hours is None:
        return None
    hours = round(cooldown_hours)
    if hours == COOLDOWN_DAY_HOURS:
        return "Once a day."
    if hours == COOLDOWN_2DAY_HOURS:
        return "Once every 2 days."
    if hours == COOLDOWN_4DAY_HOURS:
        return "Once every 4 days."
    return f"Once every {hours} hours."


def _item_links(item: MarketItemRef, base_url: str, house_id: int | None) -> str:
    name = re.sub(r"([\\*_~`|\[\]])", r"\\\1", item.name)
    chart = terminal_url(base_url, house_id, item_id=item.item_id)
    return f"**[{name}]({base_url}/items/detail/?id={item.item_id})** · [Chart]({chart})"


def gather_pick_lines(pick: MarketGatherPick, base_url: str, house_id: int | None) -> tuple[str, str]:
    """Level range, price and demand, followed by the gathering route."""
    item = _item_links(pick.item, base_url, house_id)
    change = format_change(pick.change_pct)
    price = f"{format_money(pick.price)} each" + (f", {change}" if change else "")
    zones = ", ".join(zone.name for zone in pick.zones[:2])
    parts = [f"{format_sold_per_day(pick.sold_per_day)} sold/day"]
    if pick.skill:
        parts.append(f"Skill {pick.skill}")
    if zones:
        parts.append(zones)
    return f"`Lvl {pick.min_level}-{pick.max_level}` {item} · {price}", " · ".join(parts)


def craft_pick_lines(pick: MarketCraftPick, base_url: str, house_id: int | None) -> tuple[str, str]:
    """Net profit per craft, material cost, unit price, demand and any cooldown."""
    item = _item_links(pick.item, base_url, house_id)
    sign = "+" if pick.profit >= 0 else "-"
    line1 = f"{item} · {sign}{format_money(abs(pick.profit))} net/craft"
    line2 = (
        f"Mats {format_money(pick.mats_cost)} · {format_money(pick.price)} each · "
        f"{format_sold_per_day(pick.sold_per_day)} sold/day"
    )
    if cooldown := format_cooldown(pick.cooldown_hours):
        line2 = f"{line2} · {cooldown}"
    return line1, line2


def _pulse(report: MarketReport, base_url: str, house_id: int | None) -> str:
    """Use only guild report figures. A material can also be a craft, so count each item once."""
    picks = {p.item.item_id: p for section in (*report.gathering, *report.crafting) for p in section.picks}
    lines = [f"**Market pulse** · {report.house_name}"]
    if picks:
        value = sum(p.price * p.sold_per_day for p in picks.values())
        noun = "item" if len(picks) == 1 else "items"
        lines.append(f"Est. sales across {len(picks)} report {noun}: **{format_money(round(value))}/day**")
    moves = []
    yesterday = report.period_end - timedelta(days=1)
    for pick in picks.values():
        if len(pick.trend) <= 1:
            continue
        before, after = pick.trend[-2], pick.trend[-1]
        if before.day == yesterday and after.day == report.period_end and before.price > 0 and after.price > 0:
            moves.append((after.price / before.price - 1) * 100)
    if moves:
        noun = "item" if len(moves) == 1 else "items"
        lines.append(
            f"Median 24h move: **{median(moves):+.1f}%** ({len(moves)} {noun}, through {report.period_end} UTC)"
        )
    if report.risers or report.fallers:
        lines.append("**Biggest moves vs. prior 7-day median**")
        for mover in (*report.risers[:2], *report.fallers[:2]):
            item = _item_links(mover.item, base_url, house_id)
            lines.append(f"`{mover.change_pct:+.1f}%` {item} · {format_money(mover.price)}")
    else:
        lines.append("No qualifying price moves.")
    pulse = terminal_url(base_url, house_id, view="pulse")
    flips = terminal_url(base_url, house_id, view="flips")
    lines.append(f"**Terminal beta** · [24h index and gold traded]({pulse}) · [Top flips]({flips})")
    lines.append("Charts and flips require the beta role. Item names open the regular item page.")
    return "\n".join(lines)


def _add_picks(embeds: list[discord.Embed], fields: list[tuple[discord.Embed, str, list[str]]]) -> None:
    """Keep each profession's best pick before spending the remaining space on additional picks."""
    remaining = EMBED_TOTAL_LIMIT - sum(map(len, embeds))
    for _, _, rows in fields:
        while rows and len("\n".join(rows)) > FIELD_VALUE_LIMIT:
            rows.pop()
    total = sum(len(name) + len("\n".join(rows)) for _, name, rows in fields if rows)
    while total > remaining:
        _, name, rows = max(fields, key=lambda field: len(field[2]))
        total -= len(rows.pop()) + (1 if rows else len(name))
    for embed, name, rows in fields:
        if rows:
            embed.add_field(name=name, value="\n".join(rows), inline=False)


def data_age(data_at: datetime, now: datetime) -> str:
    """How old the data is, such as ``Data from 1 hour ago.``."""
    hours = max(0, int((now - data_at).total_seconds() // 3600))
    if hours == 0:
        return "Data from the last hour."
    return f"Data from {hours} hour{'' if hours == 1 else 's'} ago."


def build_report_embeds(report: MarketReport, base_url: str, *, now: datetime | None = None) -> list[discord.Embed]:
    """The same guild-safe report for the scheduled post and the moderator preview."""
    now = now or discord.utils.utcnow()
    house_id = report_house_id(report.house_name)
    pulse = make_embed(
        title=f"Market report for {now.astimezone(GUILD_TZ):%A, %B %-d}",
        description=_pulse(report, base_url, house_id),
        color=Colors.SITE_GOLD,
        timestamp=False,
    )
    pulse.url = f"{base_url}/market/"
    gather = make_embed(title="Gathering", color=Colors.SITE_GOLD, timestamp=False)
    craft = make_embed(title="Crafting", color=Colors.SITE_GOLD, timestamp=False)
    craft.set_footer(text=f"{report.house_name}. {data_age(report.data_at, now)}")
    craft.timestamp = report.data_at
    embeds = [pulse, gather, craft]
    by_profession = {section.profession: section.picks for section in report.gathering}
    fields = [
        (gather, name, ["\n".join(gather_pick_lines(p, base_url, house_id)) for p in band_picks(by_profession[name])])
        for name in GATHER_PROFESSIONS
        if name in by_profession
    ]
    fields.extend(
        (
            craft,
            section.profession,
            ["\n".join(craft_pick_lines(p, base_url, house_id)) for p in section.picks[:MAX_CRAFT_PICKS]],
        )
        for section in report.crafting[:MAX_FIELDS]
    )
    _add_picks(embeds, fields)
    visible = [embed for embed in embeds if embed is pulse or embed.fields]
    if visible[-1] is not craft:
        visible[-1].set_footer(text=craft.footer.text)
        visible[-1].timestamp = report.data_at
    return visible


def build_report_view(base_url: str, house_id: int | None) -> discord.ui.View:
    """The beta terminal and both guild reports."""
    return link_view(
        link_button("Open terminal (beta)", terminal_url(base_url, house_id)),
        link_button("Full report", f"{base_url}/market/"),
        link_button("This week", f"{base_url}/market/?view=week"),
    )


class MarketReportCog(commands.Cog):
    """Daily report poll plus the ``/marketreport channel``/``/marketreport preview`` commands."""

    marketreport_group = app_commands.Group(
        name="marketreport",
        description="Configure the daily market report post.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._check_loop.start()

    async def cog_unload(self) -> None:
        """Stop the check loop when the cog is unloaded."""
        self._check_loop.cancel()

    @tasks.loop(seconds=CHECK_INTERVAL_SECONDS)
    async def _check_loop(self) -> None:
        for guild in list(self.bot.guilds):
            try:
                await self._check_guild(guild)
            except NotFoundError:
                # The market-report endpoint has no established guild-identity check to confirm this guild really
                # isn't the site guild, so a 404 here is just as likely a rolling deploy hitting an old API pod
                # that doesn't have the route yet. Never exclude; retry next tick.
                logger.info("Market report endpoint not available yet for guild %s; retrying next tick", guild.id)
            except APIError:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Market report check failed for guild %s", guild.id, exc_info=True)

    @_check_loop.before_loop
    async def _before_check_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_guild(self, guild: discord.Guild) -> None:
        config = await self.bot.configs.get(guild.id)
        if config.market_report_channel_id is None:
            return
        today = should_post(discord.utils.utcnow(), config.market_report_last_day)
        if today is None:
            return
        channel = guild.get_channel(config.market_report_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        report = await self.bot.api.get_market_report(guild.id, kind="daily")
        if report is None or report.stale:
            # No feed yet, or the feed is too old to post: skip this tick and try again next time, without
            # marking today posted.
            return
        await self._post_report(guild, channel, report, today)

    async def _post_report(
        self, guild: discord.Guild, channel: discord.TextChannel, report: MarketReport, today: str
    ) -> None:
        base_url = auction_base_url()
        try:
            await channel.send(
                embeds=build_report_embeds(report, base_url),
                view=build_report_view(base_url, report_house_id(report.house_name)),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Failed to post the market report for guild %s", guild.id, exc_info=True)
            return
        await self.bot.configs.update(guild.id, GuildConfigUpdate(market_report_last_day=today))

    @marketreport_group.command(name="channel", description="Set (or clear) the channel for the daily market report.")
    @app_commands.describe(channel="Channel to post the market report in; omit to disable.")
    async def marketreport_channel(
        self, interaction: discord.Interaction[SideQuestBot], channel: discord.TextChannel | None = None
    ) -> None:
        """Update ``market_report_channel_id``."""
        guild = interaction.guild
        if guild is None:
            return
        await interaction.client.configs.update(
            guild.id, GuildConfigUpdate(market_report_channel_id=channel.id if channel else None)
        )
        message = (
            f"The daily market report will post in {channel.mention} every day at 10:00 AM Central."
            if channel
            else "Daily market report disabled."
        )
        await interaction.response.send_message(message, ephemeral=True)

    @marketreport_group.command(name="preview", description="Preview today's market report without posting it.")
    async def marketreport_preview(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Ephemeral preview of the current daily report, regardless of whether it's been posted yet."""
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            report = await interaction.client.api.get_market_report(guild.id, kind="daily")
        except APIError:
            logger.warning("Failed to fetch market report preview for guild %s", guild.id, exc_info=True)
            await interaction.followup.send("Couldn't reach the guild records; try again shortly.", ephemeral=True)
            return
        if report is None:
            await interaction.followup.send("No market data yet.", ephemeral=True)
            return
        base_url = auction_base_url()
        await interaction.followup.send(
            embeds=build_report_embeds(report, base_url),
            view=build_report_view(base_url, report_house_id(report.house_name)),
            ephemeral=True,
        )


async def setup(bot: SideQuestBot) -> None:
    """Register the cog."""
    await bot.add_cog(MarketReportCog(bot))
