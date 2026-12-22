from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import respx

from sidequest_bot.lib.embeds import Colors
from sidequest_bot.lib.instances import resolve_instances
from sidequest_bot.plugins.class_halls import ClassHallsCog
from sidequest_bot.plugins.forever_feed import (
    FIRST_RUN_ITEMS,
    FORUMS_URL,
    MAX_AGE,
    TRACKER_URL,
    WOWHEAD_RSS_URL,
    FeedItem,
    ForeverFeedCog,
    PostDetail,
    TrackerPost,
    blue_post_item,
    discourse_to_discord,
    first_image_url,
    is_forever_post,
    parse_class_changes,
    parse_named_changes,
    parse_profession_changes,
    parse_wowhead_rss,
    select_unposted,
)
from sidequest_bot.plugins.instance_posts import InstancePostsCog

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
BOT_ID = 1


def _post(**overrides: object) -> TrackerPost:
    base: dict[str, object] = {
        "id": 1,
        "created_at": NOW,
        "topic_title": "Some Topic",
        "category_id": 171,
        "name": "Kaivax",
        "username": "Kaivax",
    }
    base.update(overrides)
    return TrackerPost.model_validate(base)


def _item(url: str, *, age: timedelta = timedelta(hours=1)) -> FeedItem:
    return FeedItem(
        source="wowhead", url=url, title=url, published_at=NOW - age, body="", byline="Wowhead", image_url=None
    )


class TestIsForeverPost:
    def test_post_in_forever_category(self) -> None:
        assert is_forever_post(_post(category_id=347), {347}) is True

    def test_forever_title_outside_forever_categories(self) -> None:
        assert is_forever_post(_post(topic_title="World of Warcraft: Forever Goes Live Globally!"), set()) is True
        assert is_forever_post(_post(topic_title="WoW Forever Beta Development Notes"), set()) is True

    def test_other_wow_news_is_not_forever(self) -> None:
        assert is_forever_post(_post(topic_title="World of Warcraft: Midnight Hotfixes - October 27"), {347}) is False

    def test_bare_word_forever_is_not_enough(self) -> None:
        assert is_forever_post(_post(topic_title="Transmog Gone Forever?"), {347}) is False


class TestDiscourseToDiscord:
    def test_drops_images_and_converts_links(self) -> None:
        raw = (
            "![image|833x468](upload://abc.jpeg)\n"
            '<a href="https://cdn.example/x.png"><img src="https://cdn.example/x.png"/></a>Intro text. '
            '<a href="https://worldofwarcraft.com/news/1">View Full Article</a>'
        )
        assert discourse_to_discord(raw) == "Intro text. [View Full Article](https://worldofwarcraft.com/news/1)"

    def test_headings_become_bold_and_bbcode_goes(self) -> None:
        raw = "## **TALES TAKE A DARK TURN**\n\n[quote]Quoted line[/quote]\n* Bullet"
        assert discourse_to_discord(raw) == "**TALES TAKE A DARK TURN**\n\nQuoted line\n* Bullet"

    def test_keeps_guild_names_in_angle_brackets(self) -> None:
        assert discourse_to_discord("Congrats to <SideQuest> on the world first!") == (
            "Congrats to <SideQuest> on the world first!"
        )

    def test_long_post_is_cut_at_a_line_break_within_the_limit(self) -> None:
        raw = "\n".join(f"* Change number {n} to an ability." for n in range(200))
        text = discourse_to_discord(raw, limit=500)
        assert len(text) <= 500
        assert text.endswith("\n…")
        assert text.splitlines()[-2].endswith("to an ability.")


class TestFirstImageUrl:
    def test_skips_emoji_and_avatars(self) -> None:
        cooked = (
            '<img src="https://forums.example/emoji/smile.png" class="emoji">'
            '<img class="avatar" src="https://forums.example/avatar.png">'
            '<img src="https://cdn.example/hero.jpeg?a=1&amp;b=2" alt="image">'
        )
        assert first_image_url(cooked) == "https://cdn.example/hero.jpeg?a=1&b=2"

    def test_none_without_images(self) -> None:
        assert first_image_url("<p>No pictures here.</p>") is None


WOWHEAD_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel>
  <item>
    <title>Blizzard Working on Top Layering Issues in WoW: Forever</title>
    <link>https://www.wowhead.com/forever/news=383650/blizzard-working-on-top-layering-issues</link>
    <description><![CDATA[Blizzard addressed layering &amp; sharding.<br><br>
<em><b><a href="https://www.wowhead.com/forever/news=383650">Continue reading »</a></b></em>]]></description>
    <category>Forever</category>
    <pubDate>Thu, 29 Oct 2026 13:12:11 -0500</pubDate>
    <media:content url="https://wow.zamimg.com/uploads/blog/images/55952.jpg" medium="image"/>
  </item>
  <item>
    <title>Two New Housing Customizations on 12.1.7 PTR</title>
    <link>https://www.wowhead.com/forever/news=383660/two-new-housing</link>
    <description>Retail news.</description>
    <category>PTR</category>
    <pubDate>Thu, 29 Oct 2026 18:07:55 -0500</pubDate>
  </item>
  <item>
    <title>Forever item with a broken date</title>
    <link>https://www.wowhead.com/forever/news=1/broken</link>
    <category>Forever</category>
    <pubDate>not a date</pubDate>
  </item>
</channel>
</rss>
"""


class TestParseWowheadRss:
    def test_keeps_only_forever_items_with_teaser_and_image(self) -> None:
        items = parse_wowhead_rss(WOWHEAD_RSS)
        assert [item.title for item in items] == ["Blizzard Working on Top Layering Issues in WoW: Forever"]
        item = items[0]
        assert item.body == "Blizzard addressed layering & sharding."
        assert item.image_url == "https://wow.zamimg.com/uploads/blog/images/55952.jpg"
        assert item.published_at == datetime(2026, 10, 29, 18, 12, 11, tzinfo=UTC)


class TestSelectUnposted:
    def test_skips_posted_and_stale_items_oldest_first(self) -> None:
        items = [
            _item("https://a/new", age=timedelta(minutes=5)),
            _item("https://a/posted"),
            _item("https://a/older", age=timedelta(hours=20)),
            _item("https://a/stale", age=MAX_AGE + timedelta(minutes=1)),
        ]
        selected = select_unposted(items, {"https://a/posted"}, has_history=True, now=NOW)
        assert [item.url for item in selected] == ["https://a/older", "https://a/new"]

    def test_fresh_channel_gets_only_the_newest_few(self) -> None:
        items = [_item(f"https://a/{n}", age=timedelta(hours=n)) for n in range(FIRST_RUN_ITEMS + 4)]
        selected = select_unposted(items, set(), has_history=False, now=NOW)
        assert [item.url for item in selected] == [f"https://a/{n}" for n in reversed(range(FIRST_RUN_ITEMS))]


def _message(author_id: int, urls: list[str]) -> SimpleNamespace:
    return SimpleNamespace(author=SimpleNamespace(id=author_id), embeds=[discord.Embed(url=url) for url in urls])


def _channel(history: list[SimpleNamespace]) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)

    async def _history(*, limit: int):
        for message in history:
            yield message

    channel.history = _history
    channel.send = AsyncMock()
    return channel


def _cog(http: httpx.AsyncClient | None = None) -> ForeverFeedCog:
    cog = ForeverFeedCog.__new__(ForeverFeedCog)
    cog.bot = MagicMock(user=SimpleNamespace(id=BOT_ID))
    cog._http = http or httpx.AsyncClient()
    cog._category_is_forever = {}
    cog._blue_items = {}
    cog._thread_posted = {}
    return cog


class TestPostNew:
    async def test_posts_only_links_the_bot_has_not_posted(self) -> None:
        recent = datetime.now(UTC) - timedelta(hours=1)
        posted = FeedItem("wowhead", "https://a/posted", "Old", recent, "", "Wowhead")
        fresh = FeedItem("wowhead", "https://a/fresh", "New", recent, "", "Wowhead")
        channel = _channel([_message(BOT_ID, ["https://a/posted"]), _message(999, ["https://a/fresh"])])

        await _cog()._post_new(channel, [posted, fresh])

        channel.send.assert_awaited_once()
        assert channel.send.await_args.kwargs["embed"].url == "https://a/fresh"

    async def test_other_peoples_messages_dont_end_the_first_run_cap(self) -> None:
        recent = datetime.now(UTC) - timedelta(hours=1)
        items = [FeedItem("wowhead", f"https://a/{n}", "T", recent, "", "Wowhead") for n in range(FIRST_RUN_ITEMS + 2)]
        channel = _channel([_message(999, [])])

        await _cog()._post_new(channel, items)

        assert channel.send.await_count == FIRST_RUN_ITEMS


def _tracker_post(post_id: int, *, category_id: int, title: str) -> dict[str, object]:
    return {
        "id": post_id,
        "created_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "topic_title": title,
        "category_id": category_id,
        "name": "Kaivax",
        "username": "Kaivax",
    }


class TestFetchBlueItems:
    @respx.mock
    async def test_keeps_forever_posts_reads_categories_once_and_bodies_every_check(self) -> None:
        respx.get(TRACKER_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "posts": [
                        _tracker_post(10, category_id=347, title="Name Reservation Issue"),
                        _tracker_post(11, category_id=171, title="Midnight Hotfixes - October 27"),
                    ]
                },
            )
        )
        forever_category = respx.get(f"{FORUMS_URL}/c/347/show.json").mock(
            return_value=httpx.Response(200, json={"category": {"slug": "world-of-warcraft-forever-general"}})
        )
        respx.get(f"{FORUMS_URL}/c/171/show.json").mock(
            return_value=httpx.Response(200, json={"category": {"slug": "general-discussion"}})
        )
        detail = respx.get(f"{FORUMS_URL}/posts/10.json").mock(
            side_effect=[
                httpx.Response(200, json={"raw": "We fixed it.", "cooked": "<p>We fixed it.</p>"}),
                # Blizzard edits the post after posting it: the next check must see the new section.
                httpx.Response(
                    200,
                    json={
                        "raw": "We fixed it.\n\n**Dungeons**\n\n* **Scholomance**\n  * Rattlegore respawns.",
                        "cooked": "<p>We fixed it.</p>",
                    },
                ),
            ]
        )
        cog = _cog()

        first = await cog._fetch_blue_items()
        edited = await cog._fetch_blue_items()

        assert [(item.url, item.body, item.byline) for item in first] == [
            (f"{FORUMS_URL}/p/10", "We fixed it.", "Blue post by Kaivax")
        ]
        assert first[0].instance_changes == ()
        assert [name for name, _ in edited[0].instance_changes] == ["Scholomance"]
        assert forever_category.call_count == 1
        assert detail.call_count == 2

    @respx.mock
    async def test_tracker_outage_yields_nothing_without_raising(self) -> None:
        respx.get(TRACKER_URL).mock(return_value=httpx.Response(503))
        assert await _cog()._fetch_blue_items() == []


HOTFIX_RAW = """**November 17, 2026**

**Classes**

* Might of Stormwind and Warchief's Blessing should now always correctly cancel on death.
* **Paladin**
  * **Retribution**
    * Two-Handed Weapon Specialization now increases all Holy Damage you deal.
* **Shaman**
  * Fixed an issue where Flurry incorrectly lost stacks.

**Items**

* Shadow Priests can now hold a Night Watchman's Torch.
* **Paladin**
  * Soulforge Armor now has Spell Power (was Strength).
  * *Developers' notes: We are leaning more into Paladin tanks favoring Spell Power.*

**Races**

* **Tauren**
  * Cultivation should now succeed more reliably.
"""


class TestParseClassChanges:
    def test_collects_each_class_across_sections_and_skips_loose_mentions(self) -> None:
        assert parse_class_changes(HOTFIX_RAW) == {
            "Paladin": (
                "**Classes**\n"
                "* **Retribution**\n"
                "  * Two-Handed Weapon Specialization now increases all Holy Damage you deal.\n\n"
                "**Items**\n"
                "* Soulforge Armor now has Spell Power (was Strength).\n"
                "* *Developers' notes: We are leaning more into Paladin tanks favoring Spell Power.*"
            ),
            "Shaman": "**Classes**\n* Fixed an issue where Flurry incorrectly lost stacks.",
        }

    def test_post_without_class_bullets_has_no_changes(self) -> None:
        assert parse_class_changes("**Quests**\n\n* **Shen'dralas**\n  * Pylons are shared.\n") == {}


PROFESSION_HOTFIX_RAW = """**December 1, 2026**

**Professions**

* **Alchemy**
  * Flasks now last 2 hours (was 1 hour).
* **Blacksmithing**
  * Fixed an issue where some recipes required the wrong reagents.

**Quests**

* **Shen'dralas**
  * Pylons are shared.
"""


class TestParseProfessionChanges:
    def test_collects_each_profession_and_skips_loose_mentions(self) -> None:
        assert parse_profession_changes(PROFESSION_HOTFIX_RAW) == {
            "Alchemy": "**Professions**\n* Flasks now last 2 hours (was 1 hour).",
            "Blacksmithing": "**Professions**\n* Fixed an issue where some recipes required the wrong reagents.",
        }

    def test_post_without_profession_bullets_has_no_changes(self) -> None:
        assert parse_profession_changes("**Quests**\n\n* **Shen'dralas**\n  * Pylons are shared.\n") == {}


INSTANCE_HOTFIX_RAW = """**November 20, 2026**

**Classes**

* **Mage**
  * Frost Nova's radius increased.

**Dungeons**

* **Dire Maul: East**
  * Zevrim Thornhoof's health increased.
* **The Shaper\u2019s Terrace**
  * Boss timers extended.

**Items**

* **Dire Maul: East**
  * Prince Tortheldrin now drops an extra token.
"""


class TestParseNamedChanges:
    def test_classes_and_instances_share_one_walker(self) -> None:
        assert parse_class_changes(INSTANCE_HOTFIX_RAW) == {
            "Mage": "**Classes**\n* Frost Nova's radius increased.",
        }
        assert parse_named_changes(INSTANCE_HOTFIX_RAW, resolve_instances) == {
            "Dire Maul: East": (
                "**Dungeons**\n"
                "* Zevrim Thornhoof's health increased.\n\n"
                "**Items**\n"
                "* Prince Tortheldrin now drops an extra token."
            ),
            "Shaper's Terrace": "**Dungeons**\n* Boss timers extended.",
        }


def _class_item(url: str, changes: dict[str, str]) -> FeedItem:
    return FeedItem(
        "blizzard",
        url,
        "WoW: Forever Hotfixes",
        datetime.now(UTC) - timedelta(hours=1),
        "",
        "Blue post by Kaivax",
        class_changes=tuple(changes.items()),
    )


def _thread(thread_id: int, history: list[SimpleNamespace]) -> MagicMock:
    thread = MagicMock(spec=discord.Thread)
    thread.id = thread_id
    thread.archived = False
    reads: list[int] = []

    async def _history(*, limit: int):
        reads.append(limit)
        for message in history:
            yield message

    thread.history = _history
    thread.reads = reads
    thread.send = AsyncMock()
    return thread


def _halls(halls: dict[str, MagicMock]) -> MagicMock:
    cog = MagicMock(spec=ClassHallsCog)
    cog.find_hall = AsyncMock(side_effect=lambda guild, name: halls.get(name))
    cog.reopen = AsyncMock(return_value=True)
    cog.has_halls.return_value = bool(halls)
    return cog


class TestPostClassChanges:
    async def test_each_class_hall_gets_only_its_own_new_changes(self) -> None:
        posted = _class_item("https://f/p/1", {"Paladin": "* Old fix."})
        fresh = _class_item("https://f/p/2", {"Paladin": "* New fix.", "Mage": "* Frost fix."})
        paladin = _thread(500, [_message(BOT_ID, ["https://f/p/1"])])
        mage = _thread(501, [])
        warrior = _thread(502, [])
        cog = _cog()

        await cog._post_class_changes(
            _halls({"Paladin": paladin, "Mage": mage, "Warrior": warrior}),
            MagicMock(),
            [
                posted,
                fresh,
            ],
        )

        paladin_embed = paladin.send.await_args.kwargs["embed"]
        assert paladin.send.await_count == 1
        assert (paladin_embed.url, paladin_embed.description, paladin_embed.author.name) == (
            "https://f/p/2",
            "* New fix.",
            "Paladin changes",
        )
        assert mage.send.await_args.kwargs["embed"].description == "* Frost fix."
        warrior.send.assert_not_awaited()

    async def test_hall_history_is_read_once_and_nothing_posts_twice(self) -> None:
        item = _class_item("https://f/p/3", {"Rogue": "* Shank fix."})
        rogue = _thread(503, [])
        halls = _halls({"Rogue": rogue})
        cog = _cog()

        await cog._post_class_changes(halls, MagicMock(), [item])
        await cog._post_class_changes(halls, MagicMock(), [item])

        assert rogue.send.await_count == 1
        assert len(rogue.reads) == 1

    @respx.mock  # Wowhead isn't mocked: reading it without a feed channel to post to would fail the test
    async def test_halls_get_changes_without_a_feed_channel(self) -> None:
        respx.get(TRACKER_URL).mock(
            return_value=httpx.Response(
                200, json={"posts": [_tracker_post(20, category_id=352, title="WoW: Forever Hotfixes")]}
            )
        )
        respx.get(f"{FORUMS_URL}/c/352/show.json").mock(
            return_value=httpx.Response(200, json={"category": {"slug": "wow-forever-bug-report"}})
        )
        respx.get(f"{FORUMS_URL}/posts/20.json").mock(
            return_value=httpx.Response(200, json={"raw": HOTFIX_RAW, "cooked": ""})
        )
        shaman = _thread(504, [])
        halls = _halls({"Shaman": shaman})
        cog = _cog()
        cog.bot = MagicMock(user=SimpleNamespace(id=BOT_ID), guilds=[MagicMock()], get_cog={"ClassHallsCog": halls}.get)
        cog._feed_channels = AsyncMock(return_value=[])

        await cog._check_loop.coro(cog)

        assert shaman.send.await_args.kwargs["embed"].url == f"{FORUMS_URL}/p/20"


def _instance_item(url: str, changes: dict[str, str]) -> FeedItem:
    return FeedItem(
        "blizzard",
        url,
        "WoW: Forever Hotfixes",
        datetime.now(UTC) - timedelta(hours=1),
        "",
        "Blue post by Kaivax",
        instance_changes=tuple(changes.items()),
    )


def _posts(posts: dict[str, MagicMock]) -> MagicMock:
    cog = MagicMock(spec=InstancePostsCog)
    cog.find_post = AsyncMock(side_effect=lambda guild, name: posts.get(name))
    cog.reopen = AsyncMock(return_value=True)
    cog.has_posts.return_value = bool(posts)
    return cog


class TestPostInstanceChanges:
    @respx.mock
    async def test_registered_extension_routes_both_sources_without_a_feed_channel(self) -> None:
        # discord.py re-executes extension modules, so the registered object needn't share the imported class.
        thread = _thread(650, [])
        posts = SimpleNamespace(
            has_posts=lambda _: True,
            find_post=AsyncMock(return_value=thread),
            reopen=AsyncMock(return_value=True),
        )
        cog = _cog()
        cog.bot = MagicMock(
            user=SimpleNamespace(id=BOT_ID), guilds=[MagicMock()], get_cog={"InstancePostsCog": posts}.get
        )
        cog._feed_channels = AsyncMock(return_value=[])
        cog._fetch_blue_items = AsyncMock(return_value=[_instance_item("https://f/p/7", {"Barrow Deeps": "Fix"})])
        date = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
        xml = f"""<rss><channel><item><title>Eighth Boss of Barrow Deeps Nerfed</title>
          <category>Forever</category><link>https://www.wowhead.com/forever/news=384318</link>
          <pubDate>{date}</pubDate><description>Health reduced.</description></item></channel></rss>"""
        respx.get(WOWHEAD_RSS_URL).mock(return_value=httpx.Response(200, text=xml))
        await cog._check_loop.coro(cog)
        await cog._check_loop.coro(cog)
        assert [call.kwargs["embed"].description for call in thread.send.await_args_list] == ["Fix", "Health reduced."]
        assert all(call.args[1] == "Barrow Deeps" for call in posts.find_post.await_args_list)

    def test_misindented_onyxia_and_unheaded_changes_stay_with_their_own_instances(self) -> None:
        raw = """**Dungeons and Raids**
* **Hyjal Summit**
  * **The Wild King**
    * Health reduced.
  * **Onyxia**
    * Whelps reduced.
* **Mauraudon**
  * Fragments now drop.
* Each dungeon now allows five resets.
**Items**
* Loot from Barrow Deeps and Onyxia\u2019s Lair was improved."""
        changes = dict(blue_post_item(_post(), PostDetail(raw=raw, cooked="")).instance_changes)
        assert "Whelps" not in changes["Hyjal Summit"]
        assert "Whelps" in changes["Onyxia's Lair"]
        assert "Loot from" in changes["Onyxia's Lair"]
        assert "Loot from" in changes["Barrow Deeps"]
        assert "Fragments" in changes["Maraudon"]
        assert "five resets" in changes["General changes"]

    def test_profession_sections_are_exposed_as_profession_changes(self) -> None:
        item = blue_post_item(_post(), PostDetail(raw=PROFESSION_HOTFIX_RAW, cooked=""))
        assert dict(item.profession_changes) == {
            "Alchemy": "**Professions**\n* Flasks now last 2 hours (was 1 hour).",
            "Blacksmithing": "**Professions**\n* Fixed an issue where some recipes required the wrong reagents.",
        }

    def test_standalone_adjustments_not_guides_and_separate_html_lists(self) -> None:
        title = "WoW: Forever Additional Raid Adjustments"
        post = _post(topic_title=title)
        body = PostDetail(raw="Hyjal Summit and Barrow Deeps will change.", cooked="")
        assert [name for name, _ in blue_post_item(post, body).instance_changes] == ["Hyjal Summit", "Barrow Deeps"]
        assert not blue_post_item(_post(topic_title="Barrow Deeps guide"), body).instance_changes
        html = (
            "<p>Intro: Onyxia</p><p><strong>Barrow Deeps</strong></p><ul><li>Damage reduced by 25%.</li></ul>"
            "<p><strong>Hyjal Summit</strong></p><ul><li>Bandalar&rsquo;s health reduced.</li></ul>"
        )
        assert dict(blue_post_item(post, PostDetail(raw=html, cooked=html)).instance_changes) == {
            "Barrow Deeps": "* Damage reduced by 25%.",
            "Hyjal Summit": "* Bandalar\u2019s health reduced.",
        }

    async def test_long_raid_notes_resume_after_the_last_posted_part(self) -> None:
        changes = (
            "* **Bandalar**\n" + "* Health reduced.\n" * 220 + "* **The Wild King**\n" + "* Damage reduced.\n" * 50
        )
        item = _instance_item("https://f/p/4", {"Hyjal Summit": changes, "Barrow Deeps": "Other changes."})
        hyjal = _thread(605, [_message(BOT_ID, [item.url])])
        barrow = _thread(606, [])
        posts = _posts({"Hyjal Summit": hyjal, "Barrow Deeps": barrow})
        cog = _cog()
        await cog._post_instance_changes(posts, MagicMock(), [item])
        await cog._post_instance_changes(posts, MagicMock(), [item])
        assert hyjal.send.await_count == 1
        assert hyjal.send.await_args.kwargs["embed"].description.startswith("* **The Wild King**")
        assert barrow.send.await_count == 1
        assert barrow.send.await_args.kwargs["embed"].description == "Other changes."

    async def test_each_instance_post_gets_only_its_own_new_changes(self) -> None:
        posted = _instance_item("https://f/p/1", {"Uldaman": "* Old fix."})
        fresh = _instance_item("https://f/p/2", {"Uldaman": "* New fix.", "Sunken Temple": "* Temple fix."})
        uldaman = _thread(600, [_message(BOT_ID, ["https://f/p/1"])])
        sunken = _thread(601, [])
        onyxia = _thread(602, [])
        cog = _cog()

        await cog._post_instance_changes(
            _posts({"Uldaman": uldaman, "Sunken Temple": sunken, "Onyxia's Lair": onyxia}),
            MagicMock(),
            [posted, fresh],
        )

        uldaman_embed = uldaman.send.await_args.kwargs["embed"]
        assert uldaman.send.await_count == 1
        assert (uldaman_embed.url, uldaman_embed.description, uldaman_embed.author.name, uldaman_embed.colour) == (
            "https://f/p/2",
            "* New fix.",
            "Uldaman changes",
            Colors.SITE_GOLD,
        )
        assert sunken.send.await_args.kwargs["embed"].description == "* Temple fix."
        onyxia.send.assert_not_awaited()

    async def test_post_history_is_read_once_and_nothing_posts_twice(self) -> None:
        item = _instance_item("https://f/p/3", {"Onyxia's Lair": "* Deep breath fix."})
        onyxia = _thread(603, [])
        posts = _posts({"Onyxia's Lair": onyxia})
        cog = _cog()

        await cog._post_instance_changes(posts, MagicMock(), [item])
        await cog._post_instance_changes(posts, MagicMock(), [item])

        assert onyxia.send.await_count == 1
        assert len(onyxia.reads) == 1
