"""Instance posts: one post per dungeon/raid in the ``#dungeons-and-raids`` forum, kept below ``#class-halls``."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from sidequest_bot.lib.forums import CLASS_HALLS_FORUM, INSTANCES_FORUM
from sidequest_bot.plugins.instance_posts import InstancePostsCog, starter_text

GUILD_ID = 42


def _messages(messages: list[object]):
    async def _iterate(**_: object):
        for message in messages:
            yield message

    return _iterate


def _post(name: str, *, archived: bool = False, starter_content: str | None = None) -> MagicMock:
    post = MagicMock(spec=discord.Thread)
    post.id = hash(name) % 1000
    post.name = name
    post.archived = archived
    post.edit = AsyncMock(side_effect=lambda **changes: setattr(post, "archived", changes["archived"]))
    starter = MagicMock(spec=discord.Message)
    starter.content = starter_content if starter_content is not None else starter_text(name)
    starter.edit = AsyncMock(side_effect=lambda **changes: setattr(starter, "content", changes["content"]))
    post.fetch_message = AsyncMock(return_value=starter)
    post.starter = starter
    return post


def _forum(
    threads: list[MagicMock],
    *,
    name: str = INSTANCES_FORUM,
    created: MagicMock | None = None,
    category: object = None,
    overwrites: dict | None = None,
) -> MagicMock:
    forum = MagicMock(spec=discord.ForumChannel)
    forum.name = name
    forum.id = hash(name) % 1000
    forum.threads = threads
    forum.archived_threads = _messages([])
    forum.category = category
    forum.overwrites = overwrites or {}
    forum.create_thread = AsyncMock(return_value=SimpleNamespace(thread=created))
    forum.move = AsyncMock()
    return forum


def _guild(forums: list[MagicMock]) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.forums = forums
    guild.threads = []
    guild.create_forum = AsyncMock()
    guild.get_thread.return_value = None
    return guild


def _cog(guild: MagicMock) -> InstancePostsCog:
    cog = InstancePostsCog.__new__(InstancePostsCog)
    cog.bot = SimpleNamespace(guilds=[guild])
    cog._post_ids = {}
    return cog


class TestEnsureForum:
    async def test_creates_forum_below_class_halls_with_copied_overwrites_when_missing(self) -> None:
        overwrites = {MagicMock(): MagicMock()}
        category = MagicMock()
        class_halls = _forum([], name=CLASS_HALLS_FORUM, category=category, overwrites=overwrites)
        created = _forum([])
        guild = _guild([class_halls])
        guild.create_forum = AsyncMock(return_value=created)
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        guild.create_forum.assert_awaited_once()
        _, kwargs = guild.create_forum.await_args
        assert kwargs["category"] is category
        assert kwargs["overwrites"] == overwrites
        created.move.assert_awaited_once_with(after=class_halls)

    async def test_does_nothing_when_class_halls_is_also_missing(self) -> None:
        guild = _guild([])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        guild.create_forum.assert_not_awaited()

    async def test_leaves_an_existing_forum_alone(self) -> None:
        forum = _forum([])
        guild = _guild([forum])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        guild.create_forum.assert_not_awaited()


class TestSyncPosts:
    async def test_creates_a_missing_post(self) -> None:
        created = _post("Uldaman")
        forum = _forum([], created=created)
        guild = _guild([forum])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        forum.create_thread.assert_any_call(name="Uldaman", content=starter_text("Uldaman"))
        assert cog._post_ids[(GUILD_ID, "Uldaman")] == created.id

    async def test_edits_a_stale_starter(self) -> None:
        post = _post("Uldaman", starter_content="Old wording, before the guide link existed.")
        forum = _forum([post])
        guild = _guild([forum])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        post.starter.edit.assert_awaited_once_with(content=starter_text("Uldaman"))

    async def test_leaves_a_current_starter_alone(self) -> None:
        post = _post("Uldaman")
        forum = _forum([post])
        guild = _guild([forum])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        post.starter.edit.assert_not_awaited()

    async def test_reopens_an_archived_post_before_syncing_it(self) -> None:
        post = _post("Uldaman", archived=True, starter_content="Old wording.")
        forum = _forum([post])
        guild = _guild([forum])
        cog = _cog(guild)

        await cog._sweep_loop.coro(cog)

        post.edit.assert_awaited_once_with(archived=False)
        post.starter.edit.assert_awaited_once_with(content=starter_text("Uldaman"))
