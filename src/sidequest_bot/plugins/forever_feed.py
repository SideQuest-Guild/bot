"""WoW: Forever news feed: Blizzard's blue posts and Wowhead's news, one embed each, in ``forever_feed_channel_id``.

Every ``CHECK_INTERVAL_SECONDS``, if any guild has a feed channel configured, the bot reads two public sources once:

- the Blizzard forums' blue-post tracker, kept to posts in a WoW: Forever category (any category whose slug says
  ``forever``, so new Forever subforums count without a code change) or titled "WoW: Forever"/"Warcraft: Forever",
  each rendered from the post's own Markdown, read again every check because Blizzard edits hotfix posts after
  posting them (a section added later must still reach its class hall or instance post);
- Wowhead's news RSS, kept to items in its ``Forever`` category.

Then, per guild, it posts every item from the last ``MAX_AGE`` whose link isn't already on one of its recent messages
in that channel, oldest first. The channel itself is the record of what was posted, so restarts and redeploys never
double-post and the API holds no feed state. A channel the bot has never posted in gets only the newest
``FIRST_RUN_ITEMS`` items rather than days of backlog.

Blue posts also go, one named section at a time, to the class halls and the dungeon/raid posts (see ``class_halls``
and ``instance_posts``): Blizzard's hotfix posts list a class's or an instance's changes as a nested list under a
top-level ``* **<Name>**`` bullet, and each name's lists go to its own thread as their own embed, whether or not the
guild has a feed channel. A thread gets every item from the last ``MAX_AGE`` it doesn't have yet; its history is read
once per run and remembered after that.
Instance threads also receive standalone tuning announcements and Wowhead reports of changes between blue posts.
"""

import html
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Final, Literal, cast

import discord
import httpx
from defusedxml import DefusedXmlException, ElementTree
from discord import app_commands
from discord.ext import commands, tasks
from pydantic import BaseModel, ValidationError

from sidequest_bot.api_client import APIError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.class_guides import WOW_CLASSES
from sidequest_bot.lib.embeds import DESCRIPTION_LIMIT as EMBED_DESCRIPTION_LIMIT
from sidequest_bot.lib.embeds import Colors
from sidequest_bot.lib.instances import GENERAL_CHANGES, INSTANCE_NAMES, mentioned_instances, resolve_instances
from sidequest_bot.plugins.characters import class_color
from sidequest_common.schemas import GuildConfigUpdate

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence

    from sidequest_bot.plugins.class_halls import ClassHallsCog
    from sidequest_bot.plugins.herald import HeraldCog
    from sidequest_bot.plugins.instance_posts import InstancePostsCog

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 300
MAX_AGE: Final = timedelta(days=2)
"""Items older than this are never posted, so the channel-history check below only has to cover this window."""
HISTORY_LIMIT = 100
"""How many recent channel messages are read to find what was already posted (~15 items/day x 2 days fits)."""
FIRST_RUN_ITEMS = 3

FORUMS_URL: Final = "https://us.forums.blizzard.com/en/wow"
TRACKER_URL: Final = f"{FORUMS_URL}/groups/blizzard-tracker/posts.json"
WOWHEAD_RSS_URL: Final = "https://www.wowhead.com/forever/news/rss/all"
WOWHEAD_CATEGORY: Final = "Forever"
USER_AGENT: Final = "SideQuestGuildBot (+https://sidequest-guild.com)"

DESCRIPTION_LIMIT = 1500
TITLE_LIMIT = 256
AUTHOR_NAME: Final = "World of Warcraft: Forever"

FOREVER_TITLE_RE: Final = re.compile(r"\b(?:wow|warcraft):?\s+forever\b", re.IGNORECASE)
_MD_IMAGE_RE: Final = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_LINK_RE: Final = re.compile(r'<a\b[^>]*\bhref="(https?://[^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_BBCODE_RE: Final = re.compile(r"\[/?(?:quote|details|spoiler|center|left|right|size|color|wrap|grid)\b[^\]]*\]")
_HTML_TAG_RE: Final = re.compile(r"</?(?:br|small|big|sup|sub|div|span|p|u|s|del|ins|font|center|kbd)\b[^>]*>")
_HEADING_RE: Final = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$", re.MULTILINE)
_BLANK_RUN_RE: Final = re.compile(r"\n{3,}")
_SECTION_RE: Final = re.compile(r"^(?:#{1,6}[ \t]+(.+?)[ \t#]*|\*\*([^*\n]+)\*\*[ \t]*)$")
"""An unindented heading or bold-only line, like ``**Classes**``: the start of a section of a hotfix post."""
_CLASS_BULLET_RE: Final = re.compile(r"^[*-][ \t]+\*\*([^*\n]+)\*\*[ \t]*$")
"""An unindented bullet that's only a bold name, like ``* **Paladin**``: the head of a nested list."""
_IMG_TAG_RE: Final = re.compile(r"<img\b[^>]*>")
_IMG_SRC_RE: Final = re.compile(r'\bsrc="(https://[^"]+)"')
_IMG_CLASS_RE: Final = re.compile(r'\bclass="([^"]*)"')
_SKIPPED_IMG_CLASSES: Final = frozenset({"emoji", "avatar", "site-icon"})
_BR_RE: Final = re.compile(r"<br\s*/?>")
_ANY_TAG_RE: Final = re.compile(r"<[^>]+>")
_CONTINUE_READING_RE: Final = re.compile(r"\s*Continue reading\s*»?\s*$")
_MEDIA_CONTENT: Final = "{http://search.yahoo.com/mrss/}content"

Source = Literal["blizzard", "wowhead"]


@dataclass(frozen=True, slots=True)
class FeedItem:
    """One post ready to render. ``url`` is ASCII-only and doubles as the dedupe key read back from embeds."""

    source: Source
    url: str
    title: str
    published_at: datetime
    body: str
    byline: str
    image_url: str | None = None
    class_changes: tuple[tuple[str, str], ...] = ()
    """``(class, embed-ready changes)`` for each class the post has a section for, in post order."""
    instance_changes: tuple[tuple[str, str], ...] = ()
    """``(instance, embed-ready changes)`` for each dungeon or raid the post has a section for, in post order."""
    profession_changes: tuple[tuple[str, str], ...] = ()
    """``(profession, embed-ready changes)`` for each profession the post has a section for, in post order."""


class TrackerPost(BaseModel):
    """One entry of the forums' ``blizzard-tracker`` group posts feed (the fields we use)."""

    id: int
    created_at: datetime
    topic_title: str
    category_id: int
    name: str | None = None
    username: str


class TrackerPage(BaseModel):
    """``GET /groups/blizzard-tracker/posts.json``: the newest ~20 blue posts across every WoW forum."""

    posts: list[TrackerPost]


class PostDetail(BaseModel):
    """``GET /posts/{id}.json``: the post's Markdown source and its rendered HTML (for image URLs)."""

    raw: str
    cooked: str


class CategoryInfo(BaseModel):
    """The one field of a forum category we read."""

    slug: str


class CategoryShow(BaseModel):
    """``GET /c/{id}/show.json``, reduced to the slug."""

    category: CategoryInfo


def is_forever_post(post: TrackerPost, forever_category_ids: set[int]) -> bool:
    """Whether a blue post is about WoW: Forever: posted in a Forever category, or titled as Forever news."""
    return post.category_id in forever_category_ids or FOREVER_TITLE_RE.search(post.topic_title) is not None


def clip(text: str, limit: int) -> str:
    """``text`` if it fits in ``limit``; else cut at the last line break in the back half, ending in an ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 2]
    newline = cut.rfind("\n")
    if newline > limit // 2:
        cut = cut[:newline]
    return cut.rstrip() + "\n…"


def _markdown_link(match: re.Match[str]) -> str:
    text = match[2].strip()
    return f"[{text}]({html.unescape(match[1])})" if text else ""


def discourse_to_discord(raw: str, limit: int | None = DESCRIPTION_LIMIT) -> str:
    """Discourse post Markdown reshaped for an embed description, cut at a line break to fit ``limit``.

    Inline images go (an embed shows only one, set separately), HTML links become Markdown links (dropped if
    they wrapped only an image), BBCode wrappers and stray HTML tags are dropped keeping their text, and headings
    become bold lines.
    """
    text = _MD_IMAGE_RE.sub("", raw)
    text = _IMG_TAG_RE.sub("", text)
    text = _HTML_LINK_RE.sub(_markdown_link, text)
    text = _BBCODE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _HEADING_RE.sub(lambda match: f"**{match[1].strip('* ')}**", text)
    text = _BLANK_RUN_RE.sub("\n\n", text).strip()
    return clip(text, limit) if limit is not None else text


def first_image_url(cooked: str) -> str | None:
    """The first real picture in a post's rendered HTML, skipping emoji, avatars and site icons."""
    for tag in _IMG_TAG_RE.findall(cooked):
        classes = _IMG_CLASS_RE.search(tag)
        if classes and _SKIPPED_IMG_CLASSES & set(classes[1].split()):
            continue
        src = _IMG_SRC_RE.search(tag)
        if src:
            return html.unescape(src[1])
    return None


def parse_named_changes(
    raw: str,
    resolve: Callable[[str], tuple[str, ...]],
    *,
    loose_bullet: Callable[[str, str], tuple[str, ...]] | None = None,
) -> dict[str, str]:
    """Each key's changes in a hotfix post, as the lists nested under every ``* **<Name>**`` bullet ``resolve`` matches.

    A key can turn up in several sections (``**Classes**`` and ``**Items**``, or ``**Dungeons**`` and ``**Items**``,
    say); its lists are joined in post order, each under its section's bold name, children dedented one level.
    Class halls require explicit group names. Instance posts also accept individual top-level changes.
    """
    changes: dict[str, dict[str, list[str]]] = {}
    section = ""
    targets: list[list[str]] | None = None
    indent = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        # A named instance can itself be indented (Onyxia under Hyjal, Dec 16).
        bullet = _CLASS_BULLET_RE.match(line.lstrip() if loose_bullet else line)
        keys = resolve(bullet[1].strip()) if bullet else ()
        depth = len(line) - len(line.lstrip())
        if depth and not keys:
            if targets:
                indent = indent or depth
                for target in targets:
                    target.append(line[min(indent, depth) :])
            continue
        if header := _SECTION_RE.match(line):
            section = (header[1] or header[2]).strip()
        elif not bullet and loose_bullet:
            keys = loose_bullet(section, line)
        targets = [changes.setdefault(key, {}).setdefault(section, []) for key in keys]
        indent = 0
        if not bullet:
            for target in targets:
                target.append(line)
    rendered: dict[str, str] = {}
    for key, sections in changes.items():
        parts = ["\n".join([f"**{name}**", *body] if name else body) for name, body in sections.items() if body]
        if parts:
            rendered[key] = "\n\n".join(parts)
    return rendered


def parse_class_changes(raw: str) -> dict[str, str]:
    """Each class's changes in a hotfix post: :func:`parse_named_changes` kept to Blizzard's class names."""
    return parse_named_changes(raw, lambda name: (name,) if name in WOW_CLASSES else ())


PROFESSIONS: Final = (
    "Alchemy",
    "Blacksmithing",
    "Enchanting",
    "Engineering",
    "Herbalism",
    "Inscription",
    "Jewelcrafting",
    "Leatherworking",
    "Mining",
    "Skinning",
    "Tailoring",
    "Cooking",
    "Fishing",
    "First Aid",
)
"""WoW: Forever's profession names, as Blizzard's patch notes spell them."""


def parse_profession_changes(raw: str) -> dict[str, str]:
    """Each profession's changes in a hotfix post: :func:`parse_named_changes` kept to profession names."""
    return parse_named_changes(raw, lambda name: (name,) if name in PROFESSIONS else ())


_TUNING_TITLE: Final = re.compile(
    r"\b(?:nerf(?:s|ed)?|buffed|tuning|adjustments?|changes?|hotfix(?:es|ed)?|fix(?:es|ed)?|reduced|"
    r"increased|increasing|no longer|removed|items? update|grant zero experience|buffs dungeon|new prerequisites)\b",
    re.IGNORECASE,
)
_GENERAL_TITLE: Final = re.compile(r"\b(?:dungeons?|raids?)\b", re.IGNORECASE)
_HTML_INSTANCE: Final = re.compile(r"<strong>([^<]+)</strong></p>\s*<ul>(.*?)(?=<p>|$)", re.DOTALL)
_HTML_BULLET: Final = re.compile(r"<li>(.*?)(?=</li>|<ul>|\n|$)")


def _announcement_targets(title: str, body: str) -> tuple[str, ...]:
    """Route specific tuning reports, not encounter guides, loot discoveries or previews."""
    if not _TUNING_TITLE.search(title) or re.search(r"\b(?:preview|teaser|PTR|beta)\b", title, re.IGNORECASE):
        return ()
    if named := mentioned_instances(title):
        return named
    if "raid launch" in title.lower() or ("hotfixes" in title.lower() and not _GENERAL_TITLE.search(title)):
        return ()
    return mentioned_instances(body) or ((GENERAL_CHANGES,) if _GENERAL_TITLE.search(title) else ())


def _loose_instance_bullet(section: str, line: str) -> tuple[str, ...]:
    if not line.startswith(("* ", "- ")) or line.startswith(("* *", "- *")):
        return ()
    if names := mentioned_instances(line):
        return names
    return (GENERAL_CHANGES,) if section in {"Dungeons", "Raids", "Dungeons and Raids"} else ()


def _instance_changes(title: str, raw: str) -> tuple[tuple[str, str], ...]:
    """Per-instance sections, or a standalone announcement when no structured list is present."""
    changes = parse_named_changes(raw, resolve_instances, loose_bullet=_loose_instance_bullet)
    for heading, body in _HTML_INSTANCE.findall(raw):
        for name in resolve_instances(html.unescape(heading)):
            bullets = [html.unescape(_ANY_TAG_RE.sub("", line)).strip() for line in _HTML_BULLET.findall(body)]
            changes[name] = "\n".join(f"* {text}" for text in bullets if text)
    if not changes:
        changes = dict.fromkeys(_announcement_targets(title, raw), raw)
    return tuple((name, discourse_to_discord(text, None)) for name, text in changes.items() if text)


def blue_post_item(post: TrackerPost, detail: PostDetail) -> FeedItem:
    """A tracker post plus its body as a ``FeedItem``, linked by the forum's ASCII ``/p/<id>`` short link."""
    return FeedItem(
        source="blizzard",
        url=f"{FORUMS_URL}/p/{post.id}",
        title=post.topic_title,
        published_at=post.created_at,
        body=discourse_to_discord(detail.raw),
        byline=f"Blue post by {post.name or post.username}",
        image_url=first_image_url(detail.cooked),
        class_changes=tuple(
            (wow_class, discourse_to_discord(changes, EMBED_DESCRIPTION_LIMIT))
            for wow_class, changes in parse_class_changes(detail.raw).items()
        ),
        instance_changes=_instance_changes(post.topic_title, detail.raw),
        profession_changes=tuple(
            (profession, discourse_to_discord(changes, EMBED_DESCRIPTION_LIMIT))
            for profession, changes in parse_profession_changes(detail.raw).items()
        ),
    )


def wowhead_teaser(description_html: str) -> str:
    """Wowhead's RSS description as plain text, without its trailing "Continue reading »" link."""
    text = html.unescape(_ANY_TAG_RE.sub("", _BR_RE.sub("\n", description_html)))
    text = _CONTINUE_READING_RE.sub("", text)
    return clip(_BLANK_RUN_RE.sub("\n\n", text).strip(), DESCRIPTION_LIMIT)


def parse_wowhead_rss(xml_text: str) -> list[FeedItem]:
    """Wowhead news RSS items in the ``Forever`` category; items missing a title, link or date are skipped."""
    root = ElementTree.fromstring(xml_text)
    items: list[FeedItem] = []
    for node in root.iterfind("channel/item"):
        if WOWHEAD_CATEGORY not in {(category.text or "").strip() for category in node.iterfind("category")}:
            continue
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        published = node.findtext("pubDate")
        if not title or not link.startswith("https://") or not published:
            continue
        try:
            published_at = parsedate_to_datetime(published)
        except TypeError, ValueError:
            continue
        media = node.find(_MEDIA_CONTENT)
        teaser = wowhead_teaser(node.findtext("description") or "")
        items.append(
            FeedItem(
                source="wowhead",
                url=link,
                title=title,
                published_at=published_at,
                body=teaser,
                byline="Wowhead",
                instance_changes=tuple((name, teaser or title) for name in _announcement_targets(title, teaser)),
                image_url=media.get("url") if media is not None else None,
            )
        )
    return items


def select_unposted(
    items: Iterable[FeedItem], posted_urls: set[str], *, has_history: bool, now: datetime
) -> list[FeedItem]:
    """Items from the last ``MAX_AGE`` not yet posted, oldest first; only the newest few in a fresh channel."""
    fresh = sorted(
        (item for item in items if item.url not in posted_urls and now - item.published_at <= MAX_AGE),
        key=lambda item: item.published_at,
    )
    return fresh if has_history else fresh[-FIRST_RUN_ITEMS:]


def build_item_embed(item: FeedItem) -> discord.Embed:
    """Blizzard-blue embed for a blue post, Wowhead-red for a Wowhead article; the title links to the source."""
    embed = discord.Embed(
        title=clip(item.title, TITLE_LIMIT),
        url=item.url,
        description=item.body or None,
        colour=Colors.BLIZZARD_BLUE if item.source == "blizzard" else Colors.WOWHEAD_RED,
        timestamp=item.published_at,
    )
    embed.set_author(name=AUTHOR_NAME)
    embed.set_footer(text=item.byline)
    if item.image_url:
        embed.set_image(url=item.image_url)
    return embed


def build_class_change_embed(item: FeedItem, wow_class: str, changes: str) -> discord.Embed:
    """One post's changes for one class, in the class's color; the title links to the full post."""
    embed = discord.Embed(
        title=clip(item.title, TITLE_LIMIT),
        url=item.url,
        description=changes,
        colour=class_color(wow_class.lower()),
        timestamp=item.published_at,
    )
    embed.set_author(name=f"{wow_class} changes")
    embed.set_footer(text=item.byline)
    return embed


def build_instance_change_embed(item: FeedItem, instance: str, changes: str) -> discord.Embed:
    """One post's changes for one instance, in the site's gold; the title links to the full post."""
    embed = discord.Embed(
        title=clip(item.title, TITLE_LIMIT),
        url=item.url,
        description=changes,
        colour=Colors.SITE_GOLD,
        timestamp=item.published_at,
    )
    embed.set_author(name=f"{instance} changes")
    embed.set_footer(text=item.byline)
    return embed


def instance_parts(item: FeedItem) -> Iterator[FeedItem]:
    """Keep long raid notes intact, with a separate dedupe link for each continuation."""
    if all(len(text) <= EMBED_DESCRIPTION_LIMIT for _, text in item.instance_changes):
        yield item
        return
    for name, changes in item.instance_changes:
        text = changes
        part = 1
        while text:
            end = EMBED_DESCRIPTION_LIMIT
            if len(text) > end:
                # Prefer splitting before a boss, then between bullets.
                end = text.rfind("\n* **", 0, EMBED_DESCRIPTION_LIMIT)
                if end <= 0:
                    end = text.rfind("\n", 0, EMBED_DESCRIPTION_LIMIT)
                if end <= 0:
                    end = EMBED_DESCRIPTION_LIMIT
            yield replace(
                item,
                url=item.url if part == 1 else f"{item.url}#part-{part}",
                title=item.title if part == 1 else f"{item.title} (part {part})",
                instance_changes=((name, text[:end]),),
            )
            text = text[end:].lstrip("\n")
            part += 1


class ForeverFeedCog(commands.Cog):
    """Periodic WoW: Forever news poll, posting new items to each guild's ``forever_feed_channel_id``."""

    forever_feed_group = app_commands.Group(
        name="foreverfeed",
        description="Configure the WoW: Forever news feed.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: SideQuestBot, *, http: httpx.AsyncClient | None = None) -> None:
        self.bot = bot
        self._http = http or httpx.AsyncClient(timeout=15.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        self._category_is_forever: dict[int, bool] = {}
        self._blue_items: dict[int, FeedItem] = {}
        """Rendered blue posts by post id, so each body is fetched once; pruned to what the tracker still lists."""
        self._thread_posted: dict[int, set[str]] = {}
        """Links already in each hall or instance-post thread, by thread id: read from history once, kept here."""
        self._check_loop.start()

    async def cog_unload(self) -> None:
        """Stop the poll and close the HTTP client."""
        self._check_loop.cancel()
        await self._http.aclose()

    @forever_feed_group.command(name="channel", description="Set (or clear) the channel WoW: Forever news posts in.")
    @app_commands.describe(channel="Channel to post WoW: Forever news in; omit to disable.")
    async def forever_feed_channel(
        self, interaction: discord.Interaction[SideQuestBot], channel: discord.TextChannel | None = None
    ) -> None:
        """Update ``forever_feed_channel_id``."""
        guild = interaction.guild
        if guild is None:
            return
        await interaction.client.configs.update(
            guild.id, GuildConfigUpdate(forever_feed_channel_id=channel.id if channel else None)
        )
        message = (
            f"WoW: Forever news will post in {channel.mention} within {CHECK_INTERVAL_SECONDS // 60} minutes."
            if channel
            else "WoW: Forever news feed disabled."
        )
        await interaction.response.send_message(message, ephemeral=True)

    @tasks.loop(seconds=CHECK_INTERVAL_SECONDS)
    async def _check_loop(self) -> None:
        channels = await self._feed_channels()
        # load_extension executes each module afresh. A class imported before its extension
        # loads is not the registered cog's class, so use Discord's unique cog names.
        halls = cast("ClassHallsCog | None", self.bot.get_cog("ClassHallsCog"))
        posts = cast("InstancePostsCog | None", self.bot.get_cog("InstancePostsCog"))
        herald = cast("HeraldCog | None", self.bot.get_cog("HeraldCog"))
        hall_guilds = [guild for guild in self.bot.guilds if halls and halls.has_halls(guild.id)]
        post_guilds = [guild for guild in self.bot.guilds if posts and posts.has_posts(guild.id)]
        herald_guilds = [guild for guild in self.bot.guilds if herald and herald.wants_changes(guild.id)]
        if not channels and not hall_guilds and not post_guilds and not herald_guilds:
            return
        blue_items = await self._fetch_blue_items()
        needs_wowhead = channels or post_guilds or herald_guilds
        items = [*blue_items, *await self._fetch_wowhead_items()] if needs_wowhead else blue_items
        if herald is not None:
            for guild in herald_guilds:
                try:
                    await herald.collect_changes(guild, items)
                except APIError:
                    logger.warning("Herald change collection failed for guild %s", guild.id, exc_info=True)
        for channel in channels:
            try:
                await self._post_new(channel, items)
            except discord.HTTPException:
                # Must not escape: an unhandled exception stops a tasks.loop for good. Retried next tick.
                logger.warning("Forever feed post failed in channel %s", channel.id, exc_info=True)
        if halls is not None:
            for guild in hall_guilds:
                await self._post_class_changes(halls, guild, blue_items)
        if posts is not None:
            for guild in post_guilds:
                await self._post_instance_changes(posts, guild, items)

    @_check_loop.before_loop
    async def _before_check_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _feed_channels(self) -> list[discord.TextChannel]:
        channels: list[discord.TextChannel] = []
        for guild in list(self.bot.guilds):
            try:
                config = await self.bot.configs.get(guild.id)
            except APIError:
                logger.warning("Couldn't read config for guild %s; skipping its Forever feed", guild.id, exc_info=True)
                continue
            if config.forever_feed_channel_id is None:
                continue
            channel = guild.get_channel(config.forever_feed_channel_id)
            if isinstance(channel, discord.TextChannel):
                channels.append(channel)
        return channels

    async def _get_json[T: BaseModel](self, url: str, model: type[T]) -> T | None:
        try:
            response = await self._http.get(url)
            response.raise_for_status()
            return model.model_validate_json(response.content)
        except httpx.HTTPError, ValidationError:
            logger.warning("Forever feed couldn't read %s", url, exc_info=True)
            return None

    async def _is_forever_category(self, category_id: int) -> bool:
        cached = self._category_is_forever.get(category_id)
        if cached is not None:
            return cached
        show = await self._get_json(f"{FORUMS_URL}/c/{category_id}/show.json", CategoryShow)
        if show is None:
            return False  # not cached: asked again next tick
        self._category_is_forever[category_id] = "forever" in show.category.slug
        return self._category_is_forever[category_id]

    async def _fetch_blue_items(self) -> list[FeedItem]:
        page = await self._get_json(TRACKER_URL, TrackerPage)
        if page is None:
            return list(self._blue_items.values())
        listed = {post.id for post in page.posts}
        self._blue_items = {post_id: item for post_id, item in self._blue_items.items() if post_id in listed}
        forever_ids = {
            category_id
            for category_id in {post.category_id for post in page.posts}
            if await self._is_forever_category(category_id)
        }
        now = datetime.now(UTC)
        for post in page.posts:
            if now - post.created_at > MAX_AGE or not is_forever_post(post, forever_ids):
                continue
            # Read again every check, not once: Blizzard edits a hotfix post after posting it (the December 1 one
            # gained its Dungeons section 29 minutes in), and the tracker says nothing about edits. A body read
            # once kept the first version, so the instance posts never got those changes.
            detail = await self._get_json(f"{FORUMS_URL}/posts/{post.id}.json", PostDetail)
            if detail is not None:
                self._blue_items[post.id] = blue_post_item(post, detail)
        return list(self._blue_items.values())

    async def _fetch_wowhead_items(self) -> list[FeedItem]:
        try:
            response = await self._http.get(WOWHEAD_RSS_URL)
            response.raise_for_status()
            return parse_wowhead_rss(response.text)
        except httpx.HTTPError, ElementTree.ParseError, DefusedXmlException:
            logger.warning("Forever feed couldn't read %s", WOWHEAD_RSS_URL, exc_info=True)
            return []

    async def _post_new(self, channel: discord.TextChannel, items: Sequence[FeedItem]) -> None:
        me = self.bot.user
        if me is None:
            return
        posted_urls: set[str] = set()
        has_history = False
        async for message in channel.history(limit=HISTORY_LIMIT):
            if message.author.id != me.id:
                continue
            has_history = True
            posted_urls.update(embed.url for embed in message.embeds if embed.url)
        for item in select_unposted(items, posted_urls, has_history=has_history, now=datetime.now(UTC)):
            await channel.send(embed=build_item_embed(item))

    async def _post_named_changes(
        self,
        guild: discord.Guild,
        items: Sequence[FeedItem],
        names: Iterable[str],
        *,
        find_thread: Callable[[discord.Guild, str], Awaitable[discord.Thread | None]],
        reopen: Callable[[discord.Thread], Awaitable[bool]],
        changes_of: Callable[[FeedItem], tuple[tuple[str, str], ...]],
        build_embed: Callable[[FeedItem, str, str], discord.Embed],
    ) -> None:
        """Each item's ``name`` sections into ``name``'s own thread in ``guild``, oldest first, skipping posted ones.

        Shared by class halls and instance posts: both look up a per-name thread, dedupe against its own history,
        and post one embed per unposted item.
        """
        now = datetime.now(UTC)
        for name in names:
            changes = {item.url: (item, text) for item in items for key, text in changes_of(item) if key == name}
            if not changes or (thread := await find_thread(guild, name)) is None:
                continue
            try:
                posted = await self._posted_urls(thread)
                relevant = (item for item, _ in changes.values())
                fresh = select_unposted(relevant, posted, has_history=True, now=now)
                if not fresh or not await reopen(thread):
                    continue
                for item in fresh:
                    await thread.send(embed=build_embed(item, name, changes[item.url][1]))
                    posted.add(item.url)
            except discord.HTTPException:
                # Must not escape the loop either; whatever didn't post is retried next tick.
                logger.warning("Named changes post failed in thread %s", thread.id, exc_info=True)

    async def _post_class_changes(self, halls: ClassHallsCog, guild: discord.Guild, items: Sequence[FeedItem]) -> None:
        """Each item's class sections into that class's hall in ``guild``, oldest first, skipping what's there."""
        await self._post_named_changes(
            guild,
            items,
            WOW_CLASSES,
            find_thread=halls.find_hall,
            reopen=halls.reopen,
            changes_of=lambda item: item.class_changes,
            build_embed=build_class_change_embed,
        )

    async def _post_instance_changes(
        self, posts: InstancePostsCog, guild: discord.Guild, items: Sequence[FeedItem]
    ) -> None:
        """Each item's instance sections into that instance's post in ``guild``, oldest first, skipping posted ones."""
        await self._post_named_changes(
            guild,
            [part for item in items if item.instance_changes for part in instance_parts(item)],
            INSTANCE_NAMES,
            find_thread=posts.find_post,
            reopen=posts.reopen,
            changes_of=lambda item: item.instance_changes,
            build_embed=build_instance_change_embed,
        )

    async def _posted_urls(self, thread: discord.Thread) -> set[str]:
        """Links the bot has posted in ``thread``: its recent history the first time, the remembered set after."""
        posted = self._thread_posted.get(thread.id)
        if posted is None:
            bot_id = self.bot.user.id if self.bot.user else None
            posted = {
                embed.url
                async for message in thread.history(limit=HISTORY_LIMIT)
                if message.author.id == bot_id
                for embed in message.embeds
                if embed.url
            }
            self._thread_posted[thread.id] = posted
        return posted


async def setup(bot: SideQuestBot) -> None:
    """Register the cog."""
    await bot.add_cog(ForeverFeedCog(bot))
