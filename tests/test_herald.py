"""Unit tests for the Herald plugin: change categorization, embed/view building, dispatch, and reward roles."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from sidequest_bot.api_client import (
    APIError,
    NotFoundError,
    WeeklyCorrection,
    WeeklyDispatch,
    WeeklyIssue,
    WeeklyLesson,
    WeeklyLine,
    WeeklyMacro,
    WeeklyQuiz,
    WeeklyReward,
    WeeklySection,
)
from sidequest_bot.lib.instances import DUNGEONS_LOW, GENERAL_CHANGES, RAIDS
from sidequest_bot.plugins.forever_feed import FeedItem
from sidequest_bot.plugins.herald import (
    COSMETIC_ROLE_TITLES,
    HeraldCog,
    _footer_marker,
    _news_channel,
    build_issue_embed,
    build_issue_view,
    categorize_changes,
)

BASE_URL = "https://sidequest-guild.com"
PUBLISHED = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def _item(
    *,
    title: str = "WoW: Forever hotfixes",
    class_changes: tuple[tuple[str, str], ...] = (),
    profession_changes: tuple[tuple[str, str], ...] = (),
    instance_changes: tuple[tuple[str, str], ...] = (),
) -> FeedItem:
    return FeedItem(
        source="blizzard",
        url="https://forums.example/p/1",
        title=title,
        published_at=PUBLISHED,
        body="body",
        byline="Blue post by Kaivax",
        class_changes=class_changes,
        profession_changes=profession_changes,
        instance_changes=instance_changes,
    )


def _issue(**overrides: object) -> WeeklyIssue:
    base: dict[str, object] = {
        "week": "2026-01-05",
        "number": 3,
        "headline": "Hyjal Summit opens its gates",
        "intro": "This week's news.",
        "sections": [
            WeeklySection(
                title="Raids", lines=[WeeklyLine(text="Hyjal Summit tuned down", url="/dungeons/hyjal-summit/")]
            )
        ],
        "lesson": WeeklyLesson(title="Threat basics", body=["Tanks pull first."], tip="Use Sunder Armor early."),
        "macros": [],
        "quiz": WeeklyQuiz(question="Who tanks?", choices=["The Warrior", "The Paladin"]),
        "hunt": None,
        "prize": "A bag",
        "cover": "",
        "caption": "",
    }
    base.update(overrides)
    return WeeklyIssue.model_validate(base)


def _messages(messages: list[object]):
    async def _iterate(**_: object):
        for message in messages:
            yield message

    return _iterate


def _channel(*, news: bool = True, history: list[object] | None = None, name: str = "news") -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 1
    channel.name = name
    channel.type = discord.ChannelType.news if news else discord.ChannelType.text
    channel.history = _messages(history or [])
    channel.send = AsyncMock(return_value=SimpleNamespace(id=999))
    return channel


def _guild(*, channels: list[object] | None = None, guild_id: int = 42) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.text_channels = channels or []
    guild.roles = []
    guild.channels = channels or []
    return guild


def _safe_role(name: str = "Herald: Scholar") -> MagicMock:
    """A role mock that passes both ``grant_block_reason`` and the channel-override check."""
    role = MagicMock(spec=discord.Role)
    role.name = name
    role.permissions = discord.Permissions.none()
    role.is_default.return_value = False
    role.managed = False
    role.is_assignable.return_value = True
    return role


def _cog(*, api: object, guilds: list[object] | None = None) -> HeraldCog:
    cog = HeraldCog.__new__(HeraldCog)
    cog.bot = MagicMock(api=api, guilds=guilds or [], user=SimpleNamespace(id=1), get_guild=lambda gid: None)
    cog._web = MagicMock(BASE_URL=BASE_URL)
    cog._sent = {}
    cog._not_found_at = {}
    cog._feed_ready = asyncio.Event()
    return cog


class TestCategorizeChanges:
    def test_blizzard_item_gets_a_blue_post_line(self) -> None:
        (change,) = categorize_changes([_item(title="Hotfixes for January 5")])

        assert change.category == "Blue posts"
        assert change.text == "Hotfixes for January 5"
        assert change.url == "https://forums.example/p/1"

    def test_wowhead_item_has_no_blue_post_line(self) -> None:
        item = FeedItem("wowhead", "https://example.org/", "Guide", PUBLISHED, "body", "Wowhead")
        changes = categorize_changes([item])

        assert all(change.category != "Blue posts" for change in changes)

    def test_class_changes_become_classes_lines(self) -> None:
        item = _item(class_changes=(("Paladin", "Judgement now hits 10% harder."),))

        changes = categorize_changes([item])

        classes = [c for c in changes if c.category == "Classes"]
        assert classes[0].text == "Paladin: Judgement now hits 10% harder."

    def test_profession_changes_become_professions_lines(self) -> None:
        item = _item(profession_changes=(("Alchemy", "Flasks last 2 hours."),))

        changes = categorize_changes([item])

        professions = [c for c in changes if c.category == "Professions"]
        assert professions[0].text == "Alchemy: Flasks last 2 hours."

    def test_raid_instance_changes_become_raids_lines(self) -> None:
        item = _item(instance_changes=((RAIDS[0], "Boss HP reduced."),))

        changes = categorize_changes([item])

        assert [c.category for c in changes if "Boss HP" in c.text] == ["Raids"]

    def test_dungeon_instance_changes_become_dungeons_lines(self) -> None:
        item = _item(instance_changes=((DUNGEONS_LOW[0], "Loot table updated."),))

        changes = categorize_changes([item])

        assert [c.category for c in changes if "Loot table" in c.text] == ["Dungeons"]

    def test_general_changes_are_skipped_as_too_unspecific(self) -> None:
        item = _item(instance_changes=((GENERAL_CHANGES, "XP gain increased."),))

        changes = categorize_changes([item])

        assert all("XP gain" not in c.text for c in changes)

    def test_lines_are_flattened_and_markdown_stripped(self) -> None:
        item = _item(class_changes=(("Paladin", "* Heal\n* Judgement"),))

        changes = categorize_changes([item])

        (change,) = [c for c in changes if c.category == "Classes"]
        assert "\n" not in change.text
        assert "*" not in change.text

    def test_lines_over_300_chars_are_clipped(self) -> None:
        item = _item(class_changes=(("Paladin", "x" * 500),))

        changes = categorize_changes([item])

        (change,) = [c for c in changes if c.category == "Classes"]
        assert len(change.text) <= 300
        assert change.text.endswith("\u2026")


class TestBuildIssueEmbed:
    def test_title_intro_and_footer_marker(self) -> None:
        issue = _issue()

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert embed.title
        assert issue.headline in embed.title
        assert embed.description == issue.intro
        assert embed.footer.text == _footer_marker(issue.week, preview=False)

    def test_preview_marks_the_title_and_footer_differently(self) -> None:
        issue = _issue()

        preview_embed = build_issue_embed(issue, BASE_URL, preview=True)
        issue_embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert preview_embed.title
        assert "Preview" in preview_embed.title
        assert preview_embed.footer.text != issue_embed.footer.text

    def test_relative_section_line_url_resolves_against_base_url(self) -> None:
        issue = _issue()

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        section_field = next(f for f in embed.fields if f.name == "Raids")
        assert section_field.value
        assert f"{BASE_URL}/dungeons/hyjal-summit/" in section_field.value

    def test_quiz_and_prize_fields_are_present(self) -> None:
        issue = _issue()

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        field_names = [f.name for f in embed.fields if f.name]
        assert any("Quiz" in name for name in field_names)
        assert any("Prize" in name for name in field_names)

    def test_empty_prize_is_omitted(self) -> None:
        issue = _issue(prize="")

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert not any(f.name and "Prize" in f.name for f in embed.fields)

    def test_empty_intro_leaves_no_description(self) -> None:
        issue = _issue(intro="")

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert embed.description is None

    def test_intro_equal_to_headline_is_not_duplicated_as_description(self) -> None:
        issue = _issue(intro=_issue().headline)

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert embed.description is None

    def test_cover_caption_equal_to_headline_is_omitted(self) -> None:
        issue = _issue(caption=_issue().headline)

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert not any(f.name == "Cover" for f in embed.fields)

    def test_total_length_never_exceeds_discords_6000_character_limit(self) -> None:
        huge_sections = [
            WeeklySection(title=f"Section {n}", lines=[WeeklyLine(text="x" * 90) for _ in range(5)]) for n in range(10)
        ]
        issue = _issue(
            sections=huge_sections,
            lesson=WeeklyLesson(title="L" * 100, body=["b" * 900], tip="t" * 900),
            macros=[
                WeeklyMacro(wow_class="General", title="m" * 50, code="c" * 200, detail="d" * 700) for _ in range(5)
            ],
            prize="p" * 900,
            caption="c" * 900,
        )

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        fixed = (embed.title, embed.description, embed.author.name, embed.footer.text)
        total = sum(len(piece or "") for piece in fixed)
        total += sum(len(f.name or "") + len(f.value or "") for f in embed.fields)
        assert total <= 6000

    def test_sections_are_kept_before_lower_priority_extras_when_space_is_tight(self) -> None:
        huge_sections = [
            WeeklySection(title=f"Section {n}", lines=[WeeklyLine(text="x" * 90) for _ in range(5)]) for n in range(10)
        ]
        issue = _issue(sections=huge_sections, prize="p" * 900, caption="c" * 900)

        embed = build_issue_embed(issue, BASE_URL, preview=False)

        assert any(f.name and f.name.startswith("Section") for f in embed.fields)


class TestBuildIssueView:
    def test_has_a_permanent_link_and_an_events_link(self) -> None:
        view = build_issue_view(BASE_URL, "2026-01-05", preview=False)

        urls = [child.url for child in view.children if isinstance(child, discord.ui.Button)]
        assert f"{BASE_URL}/weekly/?week=2026-01-05" in urls
        assert f"{BASE_URL}/events/" in urls

    def test_preview_links_to_the_live_desk_not_a_future_dated_page(self) -> None:
        view = build_issue_view(BASE_URL, "2026-01-05", preview=True)

        urls = [child.url for child in view.children if isinstance(child, discord.ui.Button)]
        assert f"{BASE_URL}/weekly/?preview=1#desk" in urls
        assert not any("week=2026-01-05" in url for url in urls if url)


class TestNewsChannel:
    def test_finds_the_one_news_type_channel(self) -> None:
        news = _channel(news=True)
        other = _channel(news=False)
        guild = _guild(channels=[other, news])

        assert _news_channel(guild) is news

    def test_none_without_a_news_channel(self) -> None:
        guild = _guild(channels=[_channel(news=False)])

        assert _news_channel(guild) is None

    def test_ignores_a_news_type_channel_not_named_news(self) -> None:
        guild = _guild(channels=[_channel(news=True, name="announcements")])

        assert _news_channel(guild) is None

    def test_ignores_an_ordinary_channel_merely_named_news(self) -> None:
        guild = _guild(channels=[_channel(news=False, name="news")])

        assert _news_channel(guild) is None


class TestWantsChanges:
    def test_true_when_the_guild_has_a_news_channel(self) -> None:
        guild = _guild(channels=[_channel(news=True)])
        cog = _cog(api=AsyncMock())
        cog.bot.get_guild = lambda gid: guild

        assert cog.wants_changes(guild.id) is True

    def test_false_without_a_news_channel(self) -> None:
        guild = _guild(channels=[_channel(news=False)])
        cog = _cog(api=AsyncMock())
        cog.bot.get_guild = lambda gid: guild

        assert cog.wants_changes(guild.id) is False

    def test_false_for_an_unknown_guild(self) -> None:
        cog = _cog(api=AsyncMock())

        assert cog.wants_changes(999) is False


class TestCollectChanges:
    async def test_first_issue_waits_for_feed_ingestion_even_if_the_feed_is_empty(self) -> None:
        for items in ([], [_item()]):
            api = AsyncMock()
            cog = _cog(api=api)
            cog.bot.wait_until_ready = AsyncMock()
            started = asyncio.create_task(cog._before_dispatch_loop())
            await asyncio.sleep(0)
            assert not started.done()
            await cog.collect_changes(_guild(), items)
            await asyncio.wait_for(started, timeout=1)
            if items:
                api.post_weekly_changes.assert_awaited_once()

    async def test_sends_fresh_changes_and_remembers_them(self) -> None:
        api = AsyncMock()
        cog = _cog(api=api)
        guild = _guild()
        item = _item(class_changes=(("Paladin", "Judgement buffed."),))

        await cog.collect_changes(guild, [item])

        api.post_weekly_changes.assert_awaited_once()
        _, sent = api.post_weekly_changes.await_args.args
        assert len(sent) == 2  # the blue-post line plus the one class line

    async def test_resending_the_same_item_sends_nothing_new(self) -> None:
        api = AsyncMock()
        cog = _cog(api=api)
        guild = _guild()
        item = _item(class_changes=(("Paladin", "Judgement buffed."),))

        await cog.collect_changes(guild, [item])
        api.post_weekly_changes.reset_mock()
        await cog.collect_changes(guild, [item])

        api.post_weekly_changes.assert_not_awaited()

    async def test_changed_text_for_the_same_url_is_sent_again(self) -> None:
        api = AsyncMock()
        cog = _cog(api=api)
        guild = _guild()
        item = _item(class_changes=(("Paladin", "Judgement buffed."),))

        await cog.collect_changes(guild, [item])
        api.post_weekly_changes.reset_mock()
        edited = _item(class_changes=(("Paladin", "Judgement buffed further."),))
        await cog.collect_changes(guild, [edited])

        api.post_weekly_changes.assert_awaited_once()


class TestDispatchLoop:
    async def test_skips_guilds_without_a_news_channel(self) -> None:
        api = AsyncMock()
        guild = _guild(channels=[_channel(news=False)])
        cog = _cog(api=api, guilds=[guild])

        await cog._dispatch_loop.coro(cog)

        api.dispatch_weekly.assert_not_awaited()

    async def test_titles_exist_before_anyone_earns_one(self) -> None:
        guild = _guild(channels=[_channel(news=True)])
        guild.roles = [_safe_role()]
        api = AsyncMock()
        api.dispatch_weekly.return_value = WeeklyDispatch()
        cog = _cog(api=api, guilds=[guild])

        async def create(**kwargs):
            role = _safe_role(kwargs["name"])
            guild.roles.append(role)
            return role

        guild.create_role = AsyncMock(side_effect=create)
        await cog._dispatch_loop.coro(cog)
        await cog._dispatch_loop.coro(cog)
        assert {role.name for role in guild.roles} == {f"Herald: {title}" for title in COSMETIC_ROLE_TITLES}
        assert guild.create_role.await_count == len(COSMETIC_ROLE_TITLES) - 1
        for call in guild.create_role.await_args_list:
            assert call.kwargs["permissions"].value == 0
            assert not call.kwargs["hoist"]
            assert not call.kwargs["mentionable"]
        guild.get_member.assert_not_called()

    async def test_correction_replaces_original_image_and_embed_only(self) -> None:
        news = _channel(news=True)
        guild = _guild(channels=[news])
        api = AsyncMock()
        cog = _cog(api=api)
        message = MagicMock(author=cog.bot.user, embeds=[build_issue_embed(_issue(), BASE_URL, preview=False)])
        message.edit = AsyncMock()
        news.fetch_message = AsyncMock(return_value=message)
        issue = _issue(revision=3, headline="Macros for absolute beginners")
        result = WeeklyDispatch(correction=WeeklyCorrection(issue=issue, message_id=555))
        await cog._handle_dispatch(guild, news, result)
        news.send.assert_not_awaited()
        assert message.edit.await_args is not None
        edit = message.edit.await_args.kwargs
        assert edit["embed"].title == issue.headline
        assert edit["attachments"][0].description == issue.headline
        api.ack_weekly.assert_awaited_once_with(guild.id, issue.week, preview=False, message_id=555, revision=3)
        message.author = SimpleNamespace(id=2)
        await cog._handle_dispatch(guild, news, result)
        message.edit.assert_awaited_once()
        api.ack_weekly.assert_awaited_once()

    async def test_posts_a_new_issue_and_acks_it(self) -> None:
        news = _channel(news=True, history=[])
        guild = _guild(channels=[news])
        api = AsyncMock()
        api.dispatch_weekly.return_value = WeeklyDispatch(issue=_issue(), preview=None, rewards=[])
        cog = _cog(api=api, guilds=[guild])

        await cog._dispatch_loop.coro(cog)

        news.send.assert_awaited_once()
        api.ack_weekly.assert_awaited_once_with(guild.id, "2026-01-05", preview=False, message_id=999)

    async def test_history_denied_defers_send_until_the_next_tick(self) -> None:
        news = _channel()
        guild = _guild(channels=[news])
        api = AsyncMock()
        api.dispatch_weekly.return_value = WeeklyDispatch(issue=_issue(), preview=None, rewards=[])
        cog = _cog(api=api, guilds=[guild])
        news.history = MagicMock(side_effect=discord.Forbidden(MagicMock(status=403), "No history"))
        await cog._dispatch_loop.coro(cog)
        news.send.assert_not_awaited()
        api.ack_weekly.assert_not_awaited()
        news.history = _messages([])
        await cog._dispatch_loop.coro(cog)
        news.send.assert_awaited_once()
        api.ack_weekly.assert_awaited_once()

    async def test_an_already_posted_issue_is_only_acked_again(self) -> None:
        issue = _issue()
        existing = SimpleNamespace(
            id=555,
            author=SimpleNamespace(id=1),
            embeds=[build_issue_embed(issue, BASE_URL, preview=False)],
        )
        news = _channel(news=True, history=[existing])
        guild = _guild(channels=[news])
        api = AsyncMock()
        api.dispatch_weekly.return_value = WeeklyDispatch(issue=issue, preview=None, rewards=[])
        cog = _cog(api=api, guilds=[guild])

        await cog._dispatch_loop.coro(cog)

        news.send.assert_not_awaited()
        api.ack_weekly.assert_awaited_once_with(guild.id, issue.week, preview=False, message_id=555)

    async def test_not_found_is_retried_later_not_every_tick(self) -> None:
        news = _channel(news=True)
        guild = _guild(channels=[news])
        api = AsyncMock()
        api.dispatch_weekly.side_effect = NotFoundError(404, "not deployed")
        cog = _cog(api=api, guilds=[guild])

        await cog._dispatch_loop.coro(cog)
        await cog._dispatch_loop.coro(cog)

        assert api.dispatch_weekly.await_count == 1

    async def test_api_error_does_not_raise(self) -> None:
        news = _channel(news=True)
        guild = _guild(channels=[news])
        api = AsyncMock()
        api.dispatch_weekly.side_effect = APIError(500, "boom")
        cog = _cog(api=api, guilds=[guild])

        await cog._dispatch_loop.coro(cog)  # must not raise


class TestGrantRewards:
    def _member(self, *, has_role: bool = False) -> MagicMock:
        member = MagicMock(spec=discord.Member)
        member.id = 7
        member.roles = []
        member.add_roles = AsyncMock()
        return member

    async def test_grants_a_known_cosmetic_role_by_its_prefixed_name(self) -> None:
        member = self._member()
        guild = _guild()
        guild.get_member.return_value = member
        guild.roles = []
        guild.create_role = AsyncMock(return_value=_safe_role())
        api = AsyncMock()
        cog = _cog(api=api)

        await cog._grant_rewards(guild, [WeeklyReward(discord_id="7", title="Scholar")])

        guild.create_role.assert_awaited_once()
        member.add_roles.assert_awaited_once()

    async def test_a_dangerous_channel_override_blocks_the_grant(self) -> None:
        member = self._member()
        guild = _guild()
        guild.get_member.return_value = member
        guild.roles = []
        role = _safe_role()
        guild.create_role = AsyncMock(return_value=role)
        risky_channel = MagicMock(spec=discord.TextChannel)
        risky_channel.mention = "#dangerous"
        overwrite = MagicMock()
        overwrite.pair.return_value = (discord.Permissions(manage_roles=True), discord.Permissions.none())
        risky_channel.overwrites_for.return_value = overwrite
        guild.channels = [risky_channel]
        api = AsyncMock()
        cog = _cog(api=api)

        await cog._grant_rewards(guild, [WeeklyReward(discord_id="7", title="Scholar")])

        member.add_roles.assert_not_awaited()

    async def test_unknown_title_is_skipped(self) -> None:
        guild = _guild()
        guild.get_member.return_value = self._member()
        guild.create_role = AsyncMock()
        api = AsyncMock()
        cog = _cog(api=api)

        await cog._grant_rewards(guild, [WeeklyReward(discord_id="7", title="Supreme Overlord")])

        guild.create_role.assert_not_awaited()

    async def test_non_numeric_discord_id_is_skipped(self) -> None:
        guild = _guild()
        api = AsyncMock()
        cog = _cog(api=api)

        await cog._grant_rewards(guild, [WeeklyReward(discord_id="not-a-number", title="Scholar")])

        guild.get_member.assert_not_called()

    def test_every_contract_title_is_recognized(self) -> None:
        titles = (
            "Subscriber",
            "Regular Reader",
            "Scholar",
            "Cartographer",
            "Correspondent",
            "Guild Photographer",
            "Loremaster",
        )
        for title in titles:
            assert title in COSMETIC_ROLE_TITLES
