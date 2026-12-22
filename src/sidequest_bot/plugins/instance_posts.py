"""Dungeon and raid posts: one post per WoW: Forever instance in ``#dungeons-and-raids``.

A sweep at startup and every few hours creates the forum right below ``#class-halls`` if it's missing, copying that
forum's category and overwrites, then one post per instance (``lib/instances.py``'s ``DUNGEONS_LOW`` +
``DUNGEONS_HIGH`` + ``RAIDS``, in that order): created if missing, or edited if the guild's guide link for it has
changed since. The WoW: Forever feed posts each instance's hotfixes into its post through
:meth:`InstancePostsCog.find_post`, the same way ``class_halls`` does for class halls.
"""

import logging
from typing import Final

import discord
from discord.ext import commands, tasks

from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.forums import CLASS_HALLS_FORUM, INSTANCES_FORUM, find_post
from sidequest_bot.lib.instances import GENERAL_CHANGES, GUIDE_URLS, INSTANCE_NAMES

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_HOURS: Final = 6
INSTANCES_TOPIC: Final = "Blizzard's WoW: Forever hotfixes for each dungeon and raid, one post per instance."
CREATE_FORUM_REASON: Final = "Posting a thread per WoW: Forever dungeon and raid"


def starter_text(instance: str) -> str:
    """The post's starter message: the guild's guide link for ``instance``, if there is one, then what it's for."""
    if instance == GENERAL_CHANGES:
        return "Dungeon and raid updates that apply across instances, including XP, resets and loot rules."
    lines = [f"**{instance}**"]
    if (url := GUIDE_URLS.get(instance)) is not None:
        lines.append(f"Guild guide: {url}")
    lines.append(f"Blizzard hotfixes and Wowhead tuning reports for {instance} are posted here.")
    return "\n".join(lines)


class InstancePostsCog(commands.Cog):
    """Keeps one forum post per dungeon and raid, and finds them for the WoW: Forever feed."""

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._post_ids: dict[tuple[int, str], int] = {}
        """(guild id, instance name) -> thread id; rebuilt by every sweep, extended by ``on_thread_create``."""
        self._sweep_loop.start()

    async def cog_unload(self) -> None:
        """Stop the periodic sweep."""
        self._sweep_loop.cancel()

    # --- Finding posts -----------------------------------------------------------------------------------------

    def has_posts(self, guild_id: int) -> bool:
        """Whether the last sweep (or a new post since) found any instance post in ``guild_id``."""
        return any(key_guild_id == guild_id for key_guild_id, _ in self._post_ids)

    async def find_post(self, guild: discord.Guild, instance: str) -> discord.Thread | None:
        """``instance``'s post from the index the sweep builds (no forum scan on every lookup)."""
        thread_id = self._post_ids.get((guild.id, instance))
        if thread_id is None:
            return None
        if (thread := guild.get_thread(thread_id)) is not None:
            return thread
        try:
            channel = await guild.fetch_channel(thread_id)
        except discord.NotFound:
            self._post_ids.pop((guild.id, instance), None)
            return None
        except discord.HTTPException:
            logger.warning("Couldn't fetch instance post %s", thread_id, exc_info=True)
            return None
        return channel if isinstance(channel, discord.Thread) else None

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """Index a new forum post named like an instance right away."""
        if (
            isinstance(thread.parent, discord.ForumChannel)
            and thread.parent.name == INSTANCES_FORUM
            and thread.name in INSTANCE_NAMES
        ):
            self._post_ids[(thread.guild.id, thread.name)] = thread.id

    @staticmethod
    async def reopen(thread: discord.Thread) -> bool:
        """Unarchive ``thread`` if needed (archived threads take no posts). ``False`` if that failed."""
        if not thread.archived:
            return True
        try:
            await thread.edit(archived=False)
        except discord.HTTPException:
            logger.warning("Couldn't unarchive instance post %s", thread.id, exc_info=True)
            return False
        return True

    # --- Periodic sweep ----------------------------------------------------------------------------------------

    @tasks.loop(hours=SWEEP_INTERVAL_HOURS)
    async def _sweep_loop(self) -> None:
        for guild in list(self.bot.guilds):
            forum = await self._ensure_forum(guild)
            if forum is None:
                continue
            for key in [key for key in self._post_ids if key[0] == guild.id]:
                del self._post_ids[key]
            for instance in INSTANCE_NAMES:
                thread = await self._sync_post(forum, instance)
                if thread is not None:
                    self._post_ids[(guild.id, instance)] = thread.id

    @_sweep_loop.before_loop
    async def _before_sweep_loop(self) -> None:
        await self.bot.wait_until_ready()

    @staticmethod
    async def _ensure_forum(guild: discord.Guild) -> discord.ForumChannel | None:
        """``guild``'s ``#dungeons-and-raids`` forum, creating it right after ``#class-halls`` if it's missing.

        ``None`` if neither exists yet: ``#class-halls`` is the anchor this forum is placed and styled after.
        """
        forum = discord.utils.get(guild.forums, name=INSTANCES_FORUM)
        if forum is not None:
            return forum
        class_halls = discord.utils.get(guild.forums, name=CLASS_HALLS_FORUM)
        if class_halls is None:
            return None
        try:
            forum = await guild.create_forum(
                INSTANCES_FORUM,
                category=class_halls.category,
                overwrites=dict(class_halls.overwrites),
                topic=INSTANCES_TOPIC,
                reason=CREATE_FORUM_REASON,
            )
            await forum.move(after=class_halls)
        except discord.HTTPException:
            logger.warning("Couldn't create the %s forum in guild %s", INSTANCES_FORUM, guild.id, exc_info=True)
            return None
        return forum

    async def _sync_post(self, forum: discord.ForumChannel, instance: str) -> discord.Thread | None:
        """The post for ``instance``: created if missing, or its starter message edited if it's gone stale."""
        wanted = starter_text(instance)
        try:
            post = await find_post(forum, instance)
            if post is None:
                return (await forum.create_thread(name=instance, content=wanted)).thread
            if not await self.reopen(post):
                return post
            starter = await post.fetch_message(post.id)
            if starter.content != wanted:
                await starter.edit(content=wanted)
        except discord.HTTPException:
            logger.warning("Couldn't sync the %s post in forum %s", instance, forum.id, exc_info=True)
            return None
        return post


async def setup(bot: SideQuestBot) -> None:
    """Register the cog."""
    await bot.add_cog(InstancePostsCog(bot))
