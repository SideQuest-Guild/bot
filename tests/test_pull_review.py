"""After-pull review: stats embed formatting, raid-guide matching, AI prompt/JSON handling, the poll loop, and
the pull-review channel command."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from sidequest_bot.api_client import (
    APIError,
    NightPull,
    NightPullDeath,
    NotFoundError,
    PendingPull,
    PullEncounter,
    PullRecord,
    PullReview,
    PullSummary,
)
from sidequest_bot.lib.llm import Reply
from sidequest_bot.lib.pull_review import (
    GuideAbility,
    GuideBoss,
    GuideKillTargets,
    GuideRaid,
    RaidGuideData,
    apply_review_to_embed,
    boss_hp_pct_at,
    build_prompt,
    build_stats_embed,
    compute_analysis,
    death_detail_lines,
    death_timing_summary,
    dispel_stats,
    format_fight_duration,
    is_avoidable,
    is_avoidable_for_unit,
    kick_stats,
    match_ability,
    match_boss,
    normalize_guide_name,
    parse_review_json,
    player_damage_breakdown,
    pull_title,
    unit_class,
    unit_role,
)
from sidequest_bot.plugins.pull_review import PULL_NOT_FOUND_RETRY, PullReviewCog

GUILD_ID = 1


def _unit(
    name: str,
    kind: str = "player",
    *,
    spec_id: int | None = None,
    owner: int | None = None,
    npc_id: int | None = None,
    max_hp: int | None = None,
) -> dict:
    return {
        "guid": f"Player-{name}",
        "name": name,
        "kind": kind,
        "spec_id": spec_id,
        "owner": owner,
        "npc_id": npc_id,
        "max_hp": max_hp,
    }


def _summary(**overrides: object) -> PullSummary:
    base: dict = {
        "encounter": {
            "id": 3021,
            "name": "Ancient of Decay",
            "group_size": 20,
            "success": False,
            "fight_ms": 191000,
        },
        "boss_hp_pct_end": 42.1,
        "units": [_unit("Coffee"), _unit("Zach"), _unit("Rot Cloud", kind="boss")],
        "deaths": [],
        "damage_taken": [],
    }
    base.update(overrides)
    return PullSummary.model_validate(base)


def _pull(**overrides: object) -> PendingPull:
    base: dict = {
        "id": "abc123",
        "url": "https://sidequest-guild.com/pulls/pull/?id=abc123",
        "attempt": 3,
        "channel_id": None,
        "discord_message_id": None,
        "review_status": "pending",
        "summary": _summary(),
        "night": [],
    }
    base.update(overrides)
    return PendingPull.model_validate(base)


GUIDE_BOSS = GuideBoss(
    name="Ancient of Decay",
    aliases=["The Ancient of Decay"],
    abilities=[
        GuideAbility(name="Rot Cloud", spell_id=12345, what="A cloud of rot under a random player.", answer="everyone"),
        GuideAbility(name="Decay", spell_id=23456, what="Stacking DoT on the tank.", answer="tank"),
        GuideAbility(name="Rotting Bolt", spell_id=34567, what="A ranged bolt; kick it.", answer="kick"),
        GuideAbility(name="Lingering Disease", spell_id=45678, what="A dispellable disease.", answer="dispel"),
    ],
    tank="Face the boss away from the raid.",
    healer="Dispel Decay on cooldown.",
    dps="Burn adds first.",
    kicks_cc="Kick Rotting Bolt.",
)

GUIDE = RaidGuideData(raids=[GuideRaid(slug="barrow-deeps", name="The Barrow Deeps", bosses=[GUIDE_BOSS])])


class TestGuideMatching:
    def test_normalizes_punctuation_and_leading_the(self) -> None:
        assert normalize_guide_name("The Ancient of Decay!") == "ancient of decay"
        assert normalize_guide_name("Ancient of Decay") == "ancient of decay"

    def test_matches_boss_by_alias(self) -> None:
        assert match_boss(GUIDE, "the ancient of decay") is GUIDE_BOSS

    def test_no_match_returns_none(self) -> None:
        assert match_boss(GUIDE, "Some Other Boss") is None

    def test_matches_ability_by_spell_id_over_name(self) -> None:
        ability = match_ability(GUIDE_BOSS, spell_id=12345, spell_name="renamed by addon")
        assert ability is not None
        assert ability.name == "Rot Cloud"

    def test_matches_ability_by_name_when_no_spell_id(self) -> None:
        ability = match_ability(GUIDE_BOSS, spell_id=None, spell_name="Decay")
        assert ability is not None
        assert ability.spell_id == 23456

    def test_everyone_answer_is_avoidable(self) -> None:
        assert is_avoidable(GUIDE_BOSS.abilities[0]) is True

    def test_tank_answer_is_not_avoidable(self) -> None:
        assert is_avoidable(GUIDE_BOSS.abilities[1]) is False

    def test_none_ability_is_not_avoidable(self) -> None:
        assert is_avoidable(None) is False


class TestStatsEmbed:
    def test_wipe_title_shows_attempt_and_boss_hp(self) -> None:
        pull = _pull(attempt=3, summary=_summary(boss_hp_pct_end=42.1))
        assert pull_title(pull.summary.encounter, pull.attempt, pull.summary.boss_hp_pct_end) == (
            "Wipe 3 · Ancient of Decay · 42%"
        )

    def test_kill_title_has_no_attempt_or_percent(self) -> None:
        encounter = PullEncounter.model_validate(
            {"id": 1, "name": "Ancient of Decay", "success": True, "fight_ms": 210000}
        )
        assert pull_title(encounter, 4, None) == "Kill · Ancient of Decay"

    def test_duration_formats_minutes_and_seconds(self) -> None:
        assert format_fight_duration(191000) == "3:11"
        assert format_fight_duration(59000) == "0:59"

    def test_deaths_field_truncates_to_eight_and_labels_the_total(self) -> None:
        units = [_unit(f"Player{i}") for i in range(10)]
        deaths = [
            {"unit": i, "t": i * 1000, "killing_blow": {"spell_id": 1, "spell": "Melee", "amount": 100}}
            for i in range(10)
        ]
        summary = _summary(units=units, deaths=deaths)
        embed = build_stats_embed(_pull(summary=summary), guide_boss=None)
        deaths_field = next(field for field in embed.fields if field.name.startswith("Deaths"))
        assert deaths_field.name == "Deaths (10)"
        assert deaths_field.value.count("→") == 8

    def test_damage_sources_prefer_avoidable_over_bigger_unavoidable(self) -> None:
        summary = _summary(
            damage_taken=[
                {"unit": 0, "spell_id": 23456, "spell": "Decay", "amount": 50000},  # tank mechanic, not avoidable
                {"unit": 1, "spell_id": 12345, "spell": "Rot Cloud", "amount": 30000},  # avoidable
            ]
        )
        embed = build_stats_embed(_pull(summary=summary), guide_boss=GUIDE_BOSS)
        damage_field = next(field for field in embed.fields if field.name == "Damage taken")
        lines = damage_field.value.splitlines()
        assert lines[0].startswith("Rot Cloud")
        assert lines[1].startswith("Decay")

    def test_success_colors_green_and_wipe_colors_red(self) -> None:
        wipe_embed = build_stats_embed(_pull(summary=_summary()), guide_boss=None)
        assert wipe_embed.colour == discord.Colour(0xE74C3C)
        kill_summary = _summary(encounter={"id": 1, "name": "Ancient of Decay", "success": True, "fight_ms": 210000})
        kill_embed = build_stats_embed(_pull(summary=kill_summary), guide_boss=None)
        assert kill_embed.colour == discord.Colour(0x2ECC71)

    def test_apply_review_sets_headline_and_next_pull_bullets(self) -> None:
        embed = discord.Embed(title="Wipe 3 · Ancient of Decay · 42%")
        review = PullReview(
            status="done",
            headline="Three DPS died to Rot Cloud in P2.",
            next_pull=["Spread 8 yards before the 1:20 cast.", "Healers pre-pot before the cast."],
        )
        apply_review_to_embed(embed, review)
        assert embed.description == "Three DPS died to Rot Cloud in P2."
        next_field = next(field for field in embed.fields if field.name == "Next pull")
        assert "Spread 8 yards" in next_field.value
        assert next_field.value.count("- ") == 2

    def test_kill_with_records_lists_them_and_the_earlier_night_tally(self) -> None:
        kill_summary = _summary(encounter={"id": 1, "name": "Ancient of Decay", "success": True, "fight_ms": 210000})
        pull = _pull(
            summary=kill_summary,
            records=[PullRecord(name="Coffee", metric="DPS", value=512.4, previous_best=480.1)],
            night_records=2,
        )
        embed = build_stats_embed(pull, guide_boss=None)
        records_field = next(field for field in embed.fields if field.name == "Personal records")
        assert "Coffee: 512 DPS (prev 480)" in records_field.value
        assert "+2 more earlier tonight" in records_field.value

    def test_kill_with_no_records_and_no_night_records_has_no_records_field(self) -> None:
        kill_summary = _summary(encounter={"id": 1, "name": "Ancient of Decay", "success": True, "fight_ms": 210000})
        embed = build_stats_embed(_pull(summary=kill_summary), guide_boss=None)
        assert not any(field.name == "Personal records" for field in embed.fields)

    def test_wipe_shows_best_so_far_and_kill_wipe_tally(self) -> None:
        night = [
            NightPull(id="n1", attempt=1, encounter_name="Ancient of Decay", success=False, boss_hp_pct_end=60.0),
            NightPull(id="n2", attempt=2, encounter_name="Ancient of Decay", success=True, boss_hp_pct_end=0.0),
        ]
        pull = _pull(summary=_summary(boss_hp_pct_end=35.0), attempt=3, night=night)
        embed = build_stats_embed(pull, guide_boss=None)
        progress_field = next(field for field in embed.fields if field.name == "Night progress")
        assert "Best so far: 35% (attempt 3)" in progress_field.value
        assert "1 kill, 2 wipes tonight" in progress_field.value

    def test_kill_has_no_night_progress_field(self) -> None:
        kill_summary = _summary(encounter={"id": 1, "name": "Ancient of Decay", "success": True, "fight_ms": 210000})
        embed = build_stats_embed(_pull(summary=kill_summary), guide_boss=None)
        assert not any(field.name == "Night progress" for field in embed.fields)


class TestPromptBuilding:
    def test_prompt_never_contains_raw_track_keys(self) -> None:
        pull = _pull()
        prompt = build_prompt(pull, GUIDE_BOSS)
        assert "tracks" not in prompt
        assert "posX" not in prompt
        assert "step_ms" not in prompt

    def test_prompt_includes_guide_abilities_and_marks_avoidable_damage(self) -> None:
        summary = _summary(damage_taken=[{"unit": 1, "spell_id": 12345, "spell": "Rot Cloud", "amount": 30000}])
        prompt = build_prompt(_pull(summary=summary), GUIDE_BOSS)
        assert "Rot Cloud" in prompt
        assert "avoidable mechanic" in prompt
        assert "Tank: Face the boss away from the raid." in prompt

    def test_prompt_lists_top_players_for_an_avoidable_ability(self) -> None:
        summary = _summary(
            units=[_unit("Coffee"), _unit("Zach")],
            damage_taken=[
                {"unit": 0, "spell_id": 12345, "spell": "Rot Cloud", "hits": 2, "amount": 20000},
                {"unit": 1, "spell_id": 12345, "spell": "Rot Cloud", "hits": 1, "amount": 10000},
            ],
        )
        prompt = build_prompt(_pull(summary=summary), GUIDE_BOSS)
        assert "Coffee: 2 hits, 20,000 damage" in prompt
        assert "Zach: 1 hits, 10,000 damage" in prompt

    def test_prompt_includes_rich_death_detail_and_timing(self) -> None:
        summary = _summary(
            units=[_unit("Coffee"), _unit("Nox", spec_id=1488)],
            boss_hp=[[0, 100.0], [81000, 61.0]],
            deaths=[
                {
                    "unit": 1,
                    "t": 81200,
                    "killing_blow": {"spell_id": 12345, "spell": "Rot Cloud", "amount": 900},
                    "recap": [{"t": 81100, "kind": "damage", "spell": "Rot Cloud", "amount": 900, "hp_pct": 0.0}],
                }
            ],
        )
        prompt = build_prompt(_pull(summary=summary), GUIDE_BOSS)
        assert "Nox (Rogue DPS) died at 1:21 to Rot Cloud (boss at 61%)" in prompt
        assert "1:21 Rot Cloud: 900 (hp 0%)" in prompt
        assert "First death at 1:21." in prompt

    def test_prompt_includes_kicks_and_dispels(self) -> None:
        summary = _summary(
            units=[_unit("Coffee")],
            enemy_casts=[{"t": 1000, "event": "start", "spell_id": 34567, "spell": "Rotting Bolt"}],
            interrupts=[
                {
                    "t": 1200,
                    "source": 0,
                    "spell_id": 1766,
                    "spell": "Kick",
                    "extra_spell_id": 34567,
                    "extra_spell": "Rotting Bolt",
                }
            ],
            debuffs=[{"unit": 0, "spell_id": 45678, "spell": "Lingering Disease", "count": 1, "uptime_ms": 8000}],
            dispels=[
                {
                    "t": 2000,
                    "spell_id": 4987,
                    "spell": "Cleanse",
                    "extra_spell_id": 45678,
                    "extra_spell": "Lingering Disease",
                }
            ],
        )
        prompt = build_prompt(_pull(summary=summary), GUIDE_BOSS)
        assert "Kicks:" in prompt
        assert "Rotting Bolt: 1/1 casts interrupted (by Coffee)." in prompt
        assert "Dispels:" in prompt
        assert "Lingering Disease: applied 1 times, dispelled 1 times, average uptime 8s." in prompt

    def test_prompt_without_a_matched_guide_says_not_to_invent_mechanics(self) -> None:
        prompt = build_prompt(_pull(), None)
        assert "don't invent" in prompt

    def test_prompt_includes_earlier_pulls_tonight_for_repeat_mistakes(self) -> None:
        night = [
            NightPull(
                id="prev1",
                attempt=1,
                encounter_name="Ancient of Decay",
                success=False,
                boss_hp_pct_end=60.0,
                death_count=1,
                deaths=[NightPullDeath(name="Zach", spell="Rot Cloud")],
            ),
            NightPull(
                id="prev2",
                attempt=2,
                encounter_name="Ancient of Decay",
                success=False,
                boss_hp_pct_end=50.0,
                death_count=1,
                deaths=[NightPullDeath(name="Zach", spell="Rot Cloud")],
            ),
        ]
        prompt = build_prompt(_pull(night=night), GUIDE_BOSS)
        assert "Earlier pulls tonight:" in prompt
        assert "Attempt 1 on Ancient of Decay: wipe at 60% boss HP, deaths: Zach/Rot Cloud" in prompt
        assert "Attempt 2 on Ancient of Decay" in prompt

    def test_prompt_asks_for_strict_json_with_at_most_three_next_pull_items(self) -> None:
        prompt = build_prompt(_pull(), GUIDE_BOSS)
        assert '"status": "done"' in prompt
        assert "at most 3 concrete changes" in prompt


class TestUnitClassAndRole:
    def test_known_spec_id_resolves_class(self) -> None:
        summary = _summary(units=[_unit("Nox", spec_id=1488)])  # Rogue
        assert unit_class(summary, 0) == "Rogue"

    def test_unknown_spec_id_omits_class(self) -> None:
        summary = _summary(units=[_unit("Nox", spec_id=9999)])
        assert unit_class(summary, 0) is None

    def test_no_spec_id_omits_class(self) -> None:
        summary = _summary(units=[_unit("Nox")])
        assert unit_class(summary, 0) is None

    def test_rogue_role_is_obviously_dps(self) -> None:
        summary = _summary(units=[_unit("Nox", spec_id=1488)])
        assert unit_role(summary, 0) == "DPS"

    def test_druid_role_is_ambiguous_and_omitted(self) -> None:
        summary = _summary(units=[_unit("Nox", spec_id=1484)])  # Druid: tank, healer, or DPS
        assert unit_class(summary, 0) == "Druid"
        assert unit_role(summary, 0) is None


class TestBossHpAtTime:
    def test_returns_the_last_sample_at_or_before_t(self) -> None:
        summary = _summary(boss_hp=[[0, 100.0], [1000, 90.0], [2000, 80.0]])
        assert boss_hp_pct_at(summary, 1500) == 90.0

    def test_returns_the_first_sample_when_t_is_before_all_of_them(self) -> None:
        summary = _summary(boss_hp=[[1000, 90.0], [2000, 80.0]])
        assert boss_hp_pct_at(summary, 0) == 90.0

    def test_no_samples_returns_none(self) -> None:
        summary = _summary(boss_hp=[])
        assert boss_hp_pct_at(summary, 1000) is None


class TestDeathDetailLines:
    def test_includes_time_class_role_boss_hp_and_last_three_recap_hits(self) -> None:
        summary = _summary(
            units=[_unit("Coffee"), _unit("Nox", spec_id=1488)],  # Nox is a Rogue
            boss_hp=[[0, 100.0], [80000, 65.0], [81000, 61.0]],
            deaths=[
                {
                    "unit": 1,
                    "t": 81200,
                    "killing_blow": {"spell_id": 12345, "spell": "Rot Cloud", "amount": 900},
                    "recap": [
                        {"t": 76000, "kind": "damage", "spell": "Melee", "amount": 200, "hp_pct": 90.0},
                        {"t": 78000, "kind": "damage", "spell": "Rot Cloud", "amount": 400, "hp_pct": 61.0},
                        {"t": 79500, "kind": "heal", "spell": "Flash Heal", "amount": 300, "hp_pct": 75.0},
                        {"t": 81100, "kind": "damage", "spell": "Rot Cloud", "amount": 900, "hp_pct": 0.0},
                    ],
                }
            ],
        )
        lines = death_detail_lines(summary)
        assert lines[0] == "- Nox (Rogue DPS) died at 1:21 to Rot Cloud (boss at 61%)"
        # last 3 recap rows only (the first, a Melee hit, is dropped)
        assert len(lines) == 4
        assert lines[1] == "  - 1:18 Rot Cloud: 400 (hp 61%)"
        assert lines[2] == "  - 1:19 Flash Heal: 300 (hp 75%)"
        assert lines[3] == "  - 1:21 Rot Cloud: 900 (hp 0%)"

    def test_unknown_class_omits_the_tag(self) -> None:
        summary = _summary(deaths=[{"unit": 0, "t": 1000, "killing_blow": {"spell": "Melee", "amount": 100}}])
        lines = death_detail_lines(summary)
        assert lines[0] == "- Coffee died at 0:01 to Melee"


class TestDeathTimingSummary:
    def test_no_deaths_returns_none(self) -> None:
        assert death_timing_summary(_summary(deaths=[])) is None

    def test_reports_first_death_time(self) -> None:
        summary = _summary(deaths=[{"unit": 0, "t": 5000, "killing_blow": {"spell": "Melee", "amount": 100}}])
        assert death_timing_summary(summary) == "First death at 0:05."

    def test_three_deaths_within_ten_seconds_are_flagged_as_clustered(self) -> None:
        summary = _summary(
            units=[_unit("A"), _unit("B"), _unit("C")],
            deaths=[
                {"unit": 0, "t": 80000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
                {"unit": 1, "t": 84000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
                {"unit": 2, "t": 88000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
            ],
        )
        summary_text = death_timing_summary(summary)
        assert "3 deaths within 10s" in summary_text
        assert "mostly to Rot Cloud" in summary_text

    def test_scattered_deaths_are_not_flagged_as_clustered(self) -> None:
        summary = _summary(
            units=[_unit("A"), _unit("B"), _unit("C")],
            deaths=[
                {"unit": 0, "t": 10000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
                {"unit": 1, "t": 60000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
                {"unit": 2, "t": 110000, "killing_blow": {"spell": "Rot Cloud", "amount": 900}},
            ],
        )
        assert "clustered" not in (death_timing_summary(summary) or "")
        assert "within 10s" not in (death_timing_summary(summary) or "")


class TestPlayerDamageBreakdown:
    def test_ranks_players_by_amount_and_caps_at_five(self) -> None:
        units = [_unit(f"Player{i}") for i in range(6)]
        damage_taken = [
            {"unit": i, "spell_id": 12345, "spell": "Rot Cloud", "hits": i + 1, "amount": (i + 1) * 1000}
            for i in range(6)
        ]
        summary = _summary(units=units, damage_taken=damage_taken)
        rows = player_damage_breakdown(summary, spell_id=12345, spell_name="Rot Cloud")
        assert len(rows) == 5
        assert rows[0] == ("Player5", 6, 6000)
        assert rows[-1] == ("Player1", 2, 2000)

    def test_sums_multiple_entries_for_the_same_player(self) -> None:
        summary = _summary(
            units=[_unit("Nox")],
            damage_taken=[
                {"unit": 0, "spell_id": 12345, "spell": "Rot Cloud", "hits": 1, "amount": 400},
                {"unit": 0, "spell_id": 12345, "spell": "Rot Cloud", "hits": 1, "amount": 500},
            ],
        )
        rows = player_damage_breakdown(summary, spell_id=12345, spell_name="Rot Cloud")
        assert rows == [("Nox", 2, 900)]


class TestKickStats:
    def test_counts_casts_and_interrupts_with_interrupter_names(self) -> None:
        summary = _summary(
            units=[_unit("Coffee"), _unit("Zach")],
            enemy_casts=[
                {"t": 1000, "event": "start", "spell_id": 34567, "spell": "Rotting Bolt"},
                {"t": 5000, "event": "start", "spell_id": 34567, "spell": "Rotting Bolt"},
                {"t": 9000, "event": "start", "spell_id": 34567, "spell": "Rotting Bolt"},
            ],
            interrupts=[
                {
                    "t": 1200,
                    "source": 0,
                    "spell_id": 1766,
                    "spell": "Kick",
                    "extra_spell_id": 34567,
                    "extra_spell": "Rotting Bolt",
                },
            ],
        )
        rows = kick_stats(summary, GUIDE_BOSS)
        assert rows == [("Rotting Bolt", 3, 1, ["Coffee"])]

    def test_no_matched_guide_returns_nothing(self) -> None:
        assert kick_stats(_summary(), None) == []

    def test_ability_with_no_casts_or_interrupts_is_omitted(self) -> None:
        assert kick_stats(_summary(), GUIDE_BOSS) == []


class TestDispelStats:
    def test_counts_applications_dispels_and_average_uptime(self) -> None:
        summary = _summary(
            units=[_unit("Coffee")],
            debuffs=[{"unit": 0, "spell_id": 45678, "spell": "Lingering Disease", "count": 2, "uptime_ms": 10000}],
            dispels=[
                {
                    "t": 5000,
                    "spell_id": 4987,
                    "spell": "Cleanse",
                    "extra_spell_id": 45678,
                    "extra_spell": "Lingering Disease",
                }
            ],
        )
        rows = dispel_stats(summary, GUIDE_BOSS)
        assert rows == [("Lingering Disease", 2, 1, 10.0)]

    def test_no_matched_guide_returns_nothing(self) -> None:
        assert dispel_stats(_summary(), None) == []


class TestReviewJsonParsing:
    def test_parses_clean_json(self) -> None:
        review = parse_review_json('{"status": "done", "headline": "Wipe at 42%", "next_pull": ["Spread more"]}')
        assert review is not None
        assert review.headline == "Wipe at 42%"

    def test_strips_markdown_code_fence(self) -> None:
        text = '```json\n{"status": "done", "headline": "Wipe at 42%"}\n```'
        review = parse_review_json(text)
        assert review is not None
        assert review.headline == "Wipe at 42%"

    def test_invalid_json_returns_none(self) -> None:
        assert parse_review_json("not json at all") is None

    def test_json_not_matching_shape_returns_none(self) -> None:
        assert parse_review_json('{"next_pull": "should be a list"}') is None

    def test_missing_status_defaults_to_done(self) -> None:
        review = parse_review_json('{"headline": "ok"}')
        assert review is not None
        assert review.status == "done"


class FakeLLM:
    """Plays back scripted replies and records what it was sent, like ``test_assistant.py``'s ``FakeLLM``."""

    def __init__(self, *replies: Reply) -> None:
        self.model = "test/model"
        self.replies = list(replies)
        self.sent: list[list[dict]] = []

    async def complete(self, messages: list[dict], _tools: list[dict] | None = None) -> Reply:
        self.sent.append(list(messages))
        return self.replies.pop(0)

    async def aclose(self) -> None:
        pass


def _reply(text: str) -> Reply:
    return Reply(message={"role": "assistant", "content": text}, text=text, tool_calls=[])


class TestAskLLM:
    async def test_valid_json_on_first_try(self) -> None:
        llm = FakeLLM(_reply('{"status": "done", "headline": "Wipe at 42%"}'))
        review = await PullReviewCog._ask_llm(llm, "prompt")
        assert review is not None
        assert review.status == "done"
        assert review.model == "test/model"
        assert len(llm.sent) == 1

    async def test_retries_once_on_bad_json_then_succeeds(self) -> None:
        llm = FakeLLM(_reply("not json"), _reply('{"status": "done", "headline": "fixed"}'))
        review = await PullReviewCog._ask_llm(llm, "prompt")
        assert review is not None
        assert review.headline == "fixed"
        assert len(llm.sent) == 2
        assert "valid JSON" in llm.sent[1][-1]["content"]

    async def test_gives_up_after_one_retry(self) -> None:
        llm = FakeLLM(_reply("not json"), _reply("still not json"))
        review = await PullReviewCog._ask_llm(llm, "prompt")
        assert review is None


def _make_cog(*, api: AsyncMock, guild: Mock) -> PullReviewCog:
    cog = PullReviewCog.__new__(PullReviewCog)
    cog.bot = SimpleNamespace(api=api, guilds=[guild], wait_until_ready=AsyncMock())
    cog.llm = None
    cog._http = AsyncMock()
    cog._guide = SimpleNamespace(get=AsyncMock(return_value=None))
    cog._not_found_guild_ids = {}
    cog._in_flight = {}
    cog._analysis_lock = asyncio.Lock()
    return cog


class TestPollLoop404Backoff:
    async def test_404_skips_the_guild_until_the_retry_window_passes(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        api.list_pending_pulls.side_effect = NotFoundError(404, "not found")
        cog = _make_cog(api=api, guild=guild)

        await cog._poll_loop.coro(cog)
        await cog._poll_loop.coro(cog)
        assert api.list_pending_pulls.await_count == 1, "skipped right after a 404"

        cog._not_found_guild_ids[guild.id] -= PULL_NOT_FOUND_RETRY
        await cog._poll_loop.coro(cog)
        assert api.list_pending_pulls.await_count == 2, "asked again once the retry window passes"

    async def test_api_error_does_not_mark_the_guild_not_found(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        api.list_pending_pulls.side_effect = APIError(500, "boom")
        cog = _make_cog(api=api, guild=guild)

        await cog._poll_loop.coro(cog)

        assert guild.id not in cog._not_found_guild_ids


class TestPullAnnouncement:
    async def test_pug_pulls_are_never_announced_even_with_a_channel_set(self) -> None:
        guild = Mock(spec=discord.Guild, id=GUILD_ID)
        channel = Mock(spec=discord.TextChannel, id=42)
        guild.get_channel.return_value = channel
        channel.send = AsyncMock()
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        pull = _pull(channel_id="42", summary=_summary(pug=True))
        message = await cog._announce(guild, pull)
        assert message is None
        channel.send.assert_not_awaited()

    async def test_new_pulls_announced_once_before_guide_or_model_finishes(self) -> None:
        guild = Mock(spec=discord.Guild, id=GUILD_ID)
        channel = Mock(spec=discord.TextChannel, id=42)
        guild.get_channel.return_value = channel
        first = Mock(spec=discord.Message, id=201)
        second = Mock(spec=discord.Message, id=202)
        channel.send = AsyncMock(side_effect=[first, second])
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        release = asyncio.Event()

        async def blocked_guide() -> None:
            await release.wait()

        cog._guide.get = blocked_guide
        api.list_pending_pulls.return_value = [_pull(channel_id="42")]
        await cog._poll_loop.coro(cog)
        await asyncio.sleep(0)
        api.list_pending_pulls.return_value.append(_pull(id="next", channel_id="42"))
        await cog._poll_loop.coro(cog)
        await asyncio.sleep(0)
        try:
            assert channel.send.await_count == 2
            notice = channel.send.await_args_list[0].kwargs
            assert "Ancient of Decay" in notice["embed"].title
            assert notice["embed"].description == "New pull found. Analyzing…"
            assert notice["view"].children[0].url == _pull().url
            assert api.set_pull_discord.await_args_list[0].args[2].message_id == "201"
            api.set_pull_review.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(*cog._in_flight.values())
        assert not cog._in_flight
        for post in (first, second):
            post.edit.assert_awaited_once()
            stats = post.edit.await_args.kwargs["embed"]
            assert stats.description is None
            assert any(f.name == "Duration" for f in stats.fields)

    async def test_resumed_failed_review_replaces_existing_notice_with_stats(self) -> None:
        guild = Mock(spec=discord.Guild, id=GUILD_ID)
        channel = Mock(spec=discord.TextChannel, id=42)
        guild.get_channel.return_value = channel
        post = Mock(spec=discord.PartialMessage)
        channel.get_partial_message.return_value = post
        cog = _make_cog(api=AsyncMock(), guild=guild)
        cog.llm = FakeLLM(_reply("bad"), _reply("bad"))
        await cog._handle_pull(guild, _pull(channel_id="42", discord_message_id="201"))
        channel.send.assert_not_called()
        channel.get_partial_message.assert_called_once_with(201)
        stats = post.edit.await_args.kwargs["embed"]
        assert "unavailable" in stats.description
        assert any(f.name == "Duration" for f in stats.fields)

    async def test_late_channel_posts_stats_without_pending_notice(self) -> None:
        guild = Mock(spec=discord.Guild, id=GUILD_ID)
        channel = Mock(spec=discord.TextChannel, id=42)
        guild.get_channel.return_value = channel
        channel.send = AsyncMock(return_value=Mock(id=201))
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        await cog._handle_pull(guild, _pull(channel_id="42", review_status="done"))
        stats = channel.send.await_args.kwargs["embed"]
        assert stats.description is None
        assert any(f.name == "Duration" for f in stats.fields)
        api.set_pull_review.assert_not_awaited()


class TestGenerateReviewSkippedAndFailed:
    async def test_no_llm_configured_saves_skipped(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        cog.llm = None

        await cog._generate_review(guild, _pull(), None)

        api.set_pull_review.assert_awaited_once()
        saved = api.set_pull_review.await_args.args[2]
        assert saved.status == "skipped"
        assert saved.analysis is not None
        assert saved.analysis.boss_max_hp is None
        assert saved.analysis.tanks == []

    async def test_llm_failure_saves_failed(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        cog.llm = FakeLLM(_reply("not json"), _reply("still not json"))

        await cog._generate_review(guild, _pull(), None)

        saved = api.set_pull_review.await_args.args[2]
        assert saved.status == "failed"

    async def test_done_review_edits_the_posted_message(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        cog.llm = FakeLLM(_reply('{"status": "done", "headline": "Wipe at 42%", "next_pull": ["Spread more"]}'))
        message = Mock(spec=discord.Message)
        message.embeds = [discord.Embed(title="Wipe 3 · Ancient of Decay · 42%")]
        message.edit = AsyncMock()
        message.reply = AsyncMock()

        await cog._generate_review(guild, _pull(), message)

        message.edit.assert_awaited_once()
        edited_embed = message.edit.await_args.kwargs["embed"]
        assert edited_embed.description == "Wipe at 42%"
        message.reply.assert_not_awaited()  # no role or player notes: nothing more to post

    async def test_a_kill_saves_and_posts_no_next_pull_plan(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        cog.llm = FakeLLM(_reply('{"status": "done", "headline": "Down!", "next_pull": ["Spread more"]}'))
        message = Mock(spec=discord.Message)
        message.edit = AsyncMock()
        message.reply = AsyncMock()
        kill = _summary(
            encounter={"id": 3021, "name": "Ancient of Decay", "success": True, "fight_ms": 191000},
            boss_hp_pct_end=0,
        )

        await cog._generate_review(guild, _pull(summary=kill), message)

        saved = api.set_pull_review.await_args.args[2]
        assert saved.headline == "Down!"
        assert saved.next_pull == []
        edited_embed = message.edit.await_args.kwargs["embed"]
        assert all(f.name != "Next pull" for f in edited_embed.fields)

    async def test_done_review_replies_with_the_coachs_notes(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = GUILD_ID
        api = AsyncMock()
        cog = _make_cog(api=api, guild=guild)
        cog.llm = FakeLLM(
            _reply(
                '{"status": "done", "headline": "Wipe at 42%", "next_pull": ["Spread more"],'
                ' "notes": {"raid": ["Five deaths in 10s"], "tank": ["Face away"], "healer": [], "dps": ["Flanks"]},'
                ' "players": [{"name": "Miradon", "note": "Out of the cone"}]}'
            )
        )
        message = Mock(spec=discord.Message)
        message.embeds = [discord.Embed(title="Wipe 3 · Ancient of Decay · 42%")]
        message.edit = AsyncMock()
        message.reply = AsyncMock()

        await cog._generate_review(guild, _pull(), message)

        message.reply.assert_awaited_once()
        assert message.reply.await_args.kwargs["mention_author"] is False
        coach = message.reply.await_args.kwargs["embed"]
        assert coach.title.startswith("Coach's notes · Wipe")
        assert [field.name for field in coach.fields] == ["Raid", "Tank", "DPS", "Players"]
        assert "**Miradon:** Out of the cone" in coach.fields[-1].value


class TestPullsChannelCommand:
    async def test_setting_a_channel_calls_set_pull_channel(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = 42
        channel = Mock(spec=discord.TextChannel)
        channel.id = 900
        channel.mention = "#pull-reviews"
        interaction = Mock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response = Mock()
        interaction.response.send_message = AsyncMock()
        interaction.client = Mock()
        interaction.client.api = Mock()
        interaction.client.api.set_pull_channel = AsyncMock()
        cog = PullReviewCog.__new__(PullReviewCog)

        await cog.pulls_channel.callback(cog, interaction, channel)

        interaction.client.api.set_pull_channel.assert_awaited_once_with(42, 900)
        message = interaction.response.send_message.await_args.args[0]
        assert "#pull-reviews" in message

    async def test_clearing_passes_none(self) -> None:
        guild = Mock(spec=discord.Guild)
        guild.id = 42
        interaction = Mock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response = Mock()
        interaction.response.send_message = AsyncMock()
        interaction.client = Mock()
        interaction.client.api = Mock()
        interaction.client.api.set_pull_channel = AsyncMock()
        cog = PullReviewCog.__new__(PullReviewCog)

        await cog.pulls_channel.callback(cog, interaction, None)

        interaction.client.api.set_pull_channel.assert_awaited_once_with(42, None)
        message = interaction.response.send_message.await_args.args[0]
        assert "cleared" in message

    def test_group_is_officer_gated(self) -> None:
        assert PullReviewCog.pulls_group.default_permissions == discord.Permissions(manage_guild=True)


class TestComputeAnalysisRoles:
    def test_tank_detected_by_melee_hit_share_and_pets_fold_into_owner(self) -> None:
        summary = _summary(
            encounter={"id": 1, "name": "Boss", "success": False, "fight_ms": 100000},
            units=[
                _unit("Tank1"),
                _unit("Healer1"),
                _unit("DPS1"),
                _unit("DPS2"),
                _unit("DPS1Pet", kind="pet", owner=2),
                _unit("Boss", kind="boss", npc_id=100, max_hp=100000),
            ],
            damage_taken=[
                {"unit": 0, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 90, "amount": 9000},
                {"unit": 2, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 10, "amount": 1000},
            ],
            totals=[
                {"unit": 0, "damage_done": 1000, "healing_done": 0, "overhealing": 0, "damage_taken": 200},
                {"unit": 1, "damage_done": 200, "healing_done": 5000, "overhealing": 1000, "damage_taken": 300},
                {"unit": 2, "damage_done": 4000, "healing_done": 0, "overhealing": 0, "damage_taken": 500},
                {"unit": 3, "damage_done": 5000, "healing_done": 0, "overhealing": 0, "damage_taken": 200},
                {"unit": 4, "damage_done": 1500, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
            ],
        )
        analysis = compute_analysis(summary, None)

        assert analysis.tanks == [0]
        assert analysis.healers == [1]
        assert analysis.dps == [2, 3]

        dps1 = next(p for p in analysis.players if p.unit == 2)
        assert dps1.dps == 55  # 4000 + the pet's 1500, over the 100s fight

        dps2 = next(p for p in analysis.players if p.unit == 3)
        assert dps2.dps == 50

        healer = next(p for p in analysis.players if p.unit == 1)
        assert healer.hps == 40  # (5000 - 1000 overhealing) / 100s

        tank = next(p for p in analysis.players if p.unit == 0)
        assert tank.role == "tank"
        assert tank.need is None
        assert tank.verdict is None

    def test_tanks_are_everyone_with_a_big_share_most_hits_first(self) -> None:
        assert self._tanks([20, 40, 30, 9, 1]) == [1, 2, 0]

    def test_add_tanks_and_a_boss_tank_with_few_hits_all_count(self) -> None:
        """The guild's 12:24 Elder Minderel kill: the boss tank took 12% of the melee hits, but kept blocking."""
        assert self._tanks(
            [497, 232, 130, 51, 164], uses=[300, 22, 220, 0, 0], classes=[1484, 1486, 1491, 1489, 1490]
        ) == [
            0,
            1,
            2,
        ]

    def test_forevers_shield_seal_marks_a_paladin_off_tank(self) -> None:
        """The guild's 4:04 Wild King wipe: hit 6 times, Seal of Fury 13 times and Holy Shield only twice."""

        def tanks(casts: list[tuple[int, str, int]]) -> list[int]:
            return self._tanks([6, 40, 3], uses=[0, 30, 0], classes=[1486, 1491, 1486], casts=casts)

        assert tanks([(0, "Holy Shield", 2), (2, "Seal of Wisdom", 13)]) == [1]
        assert tanks([(0, "Holy Shield", 2), (0, "Seal of Fury", 13)]) == [1, 0]

    def test_a_chased_healer_a_caster_and_one_stray_taunt_are_not_tanks(self) -> None:
        tanks = self._tanks([50, 25, 20, 5], uses=[9, 0, 0, 1], classes=[1491, 1486, 1482, 1491], healers={1})
        assert tanks == [0]

    def test_a_couple_of_hits_name_nobody(self) -> None:
        assert self._tanks([0, 2]) == []

    @staticmethod
    def _tanks(
        hits: list[int],
        *,
        uses: list[int] | None = None,
        classes: list[int] | None = None,
        healers: frozenset[int] | set[int] = frozenset(),
        casts: list[tuple[int, str, int]] | None = None,
    ) -> list[int]:
        """Tanks for one player per entry; every hit is credited to an add, the way real uploads often do it."""
        summary = _summary(
            units=[
                *(_unit(f"Player{i}", spec_id=classes[i] if classes else None) for i in range(len(hits))),
                _unit("Boss", kind="boss", npc_id=100, max_hp=1000),
            ],
            damage_taken=[
                {"unit": i, "spell_id": 1, "spell": "Melee", "source_npc_id": 7, "hits": n, "amount": n}
                for i, n in enumerate(hits)
                if n
            ],
            totals=[
                {
                    "unit": i,
                    "damage_done": 1 if i in healers else 100,
                    "healing_done": 100 if i in healers else 1,
                    "overhealing": 0,
                    "damage_taken": 1,
                }
                for i in range(len(hits))
            ],
            player_casts=[
                {"t": 0, "unit": i, "spell_id": 2, "spell": spell}
                for i, spell, n in [*((i, "Taunt", n) for i, n in enumerate(uses or [])), *(casts or [])]
                for _ in range(n)
            ],
        )
        return compute_analysis(summary, None).tanks

    def test_a_player_brought_back_after_dying_counts_the_whole_fight(self) -> None:
        def _death(unit: int, t: int) -> dict:
            return {"unit": unit, "t": t, "x": 0, "y": 0, "killing_blow": None, "recap": []}

        summary = PullSummary.model_validate(
            {
                "encounter": {"id": 1, "name": "Boss", "success": False, "fight_ms": 100000},
                "units": [_unit("Rezzed"), _unit("StayedDead"), _unit("Boss", kind="boss", npc_id=100, max_hp=1000)],
                "deaths": [_death(0, 19000), _death(1, 50000)],
                "tracks": {"step_ms": 500, "units": {"0": [[0, 0, 0, 100, 0], [90000, 0, 0, 100, 0]], "1": []}},
                "totals": [
                    {"unit": 0, "damage_done": 10000, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                    {"unit": 1, "damage_done": 10000, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                ],
            }
        )
        players = {p.unit: p for p in compute_analysis(summary, None).players}
        assert players[0].active_s == 100  # seen at 1:30, long after dying at 0:19: rezzed
        assert players[0].dps == 100
        assert players[1].active_s == 50
        assert players[1].dps == 200


class TestKillTargets:
    def test_guide_kill_targets_are_used_when_present(self) -> None:
        summary = _summary(
            encounter={"id": 1, "name": "Boss", "success": False, "fight_ms": 1000},
            units=[_unit("DPS1"), _unit("Boss", kind="boss", max_hp=100000)],
            totals=[{"unit": 0, "damage_done": 0, "healing_done": 0, "overhealing": 0, "damage_taken": 0}],
        )
        guide_boss = GuideBoss(name="Boss", kill_targets=GuideKillTargets(reasonable=100, stretch=50, optimal=25))
        analysis = compute_analysis(summary, guide_boss)
        assert analysis.targets is not None
        assert analysis.targets.source == "guide"
        assert analysis.targets.seconds.reasonable == 100
        assert analysis.targets.seconds.optimal == 25
        assert analysis.targets.raid_dps.reasonable == 1000
        assert analysis.targets.raid_dps.stretch == 2000
        assert analysis.targets.raid_dps.optimal == 4000

    def test_derived_kill_targets_without_a_guide_entry(self) -> None:
        summary = _summary(
            encounter={"id": 1, "name": "Boss", "success": False, "fight_ms": 1000},
            units=[_unit("DPS1"), _unit("DPS2"), _unit("Boss", kind="boss", max_hp=90000)],
            totals=[
                {"unit": 0, "damage_done": 0, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                {"unit": 1, "damage_done": 0, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
            ],
        )
        analysis = compute_analysis(summary, None)
        assert analysis.targets is not None
        assert analysis.targets.source == "derived"
        assert analysis.targets.raid_dps.reasonable == 600  # 300 benchmark * 2 DPS players
        assert analysis.targets.raid_dps.stretch == 800
        assert analysis.targets.raid_dps.optimal == 1050
        assert analysis.targets.seconds.reasonable == 150  # 90000 / 600
        assert analysis.targets.seconds.optimal == 86  # round(90000 / 1050)

    @staticmethod
    def _onlooker_pull(boss_kind: str) -> PullSummary:
        """Bandalar's fight, watched by a druid with more health who never joins in."""
        return _summary(
            units=[
                _unit("DPS1"),
                _unit("Lady Starsong", kind="boss", npc_id=250083, max_hp=2_125_489),
                _unit("Bandalar", kind=boss_kind, npc_id=249790, max_hp=1_505_108),
            ],
            damage_taken=[
                {"unit": 0, "spell_id": 1, "spell": "Melee", "source_npc_id": 249790, "hits": 2, "amount": 900}
            ],
        )

    def test_an_onlooker_with_more_health_is_not_the_boss(self) -> None:
        assert compute_analysis(self._onlooker_pull("boss"), None).boss_max_hp == 1_505_108

    def test_the_guides_boss_counts_even_when_only_an_onlooker_was_flagged(self) -> None:
        guide_boss = GuideBoss(name="Bandalar", npc_id=249790)
        assert compute_analysis(self._onlooker_pull("npc"), guide_boss).boss_max_hp == 1_505_108

    def test_targets_are_none_when_boss_max_hp_is_unknown(self) -> None:
        summary = _summary(units=[_unit("DPS1")])
        analysis = compute_analysis(summary, None)
        assert analysis.boss_max_hp is None
        assert analysis.targets is None
        dps1 = next(p for p in analysis.players if p.unit == 0)
        assert dps1.need is None
        assert dps1.verdict is None


class TestVerdictTiers:
    def test_optimal_stretch_reasonable_and_short(self) -> None:
        summary = _summary(
            encounter={"id": 1, "name": "Boss", "success": False, "fight_ms": 1000},
            units=[
                _unit("Optimal"),
                _unit("Stretch"),
                _unit("Reasonable"),
                _unit("Short"),
                _unit("Boss", kind="boss", max_hp=4000),
            ],
            totals=[
                {"unit": 0, "damage_done": 500, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                {"unit": 1, "damage_done": 250, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                {"unit": 2, "damage_done": 150, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                {"unit": 3, "damage_done": 50, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
            ],
        )
        guide_boss = GuideBoss(name="Boss", kill_targets=GuideKillTargets(reasonable=10, stretch=5, optimal=2))
        analysis = compute_analysis(summary, guide_boss)
        # raid_dps: 400/800/2000; 4 DPS players, no tanks/healers -> need 100/200/500 each
        by_unit = {p.unit: p for p in analysis.players}
        assert by_unit[0].dps == 500
        assert by_unit[0].verdict == "optimal"
        assert by_unit[1].dps == 250
        assert by_unit[1].verdict == "stretch"
        assert by_unit[2].dps == 150
        assert by_unit[2].verdict == "reasonable"
        assert by_unit[3].dps == 50
        assert by_unit[3].verdict == "short"


class TestFrontAbilityAvoidable:
    FRONT_ABILITY = GuideAbility(name="Cone", spell_id=10, front=True)

    def test_front_ability_is_never_avoidable_for_a_tank(self) -> None:
        assert is_avoidable_for_unit(self.FRONT_ABILITY, is_tank=True) is False

    def test_front_ability_is_always_avoidable_for_anyone_else(self) -> None:
        assert is_avoidable_for_unit(self.FRONT_ABILITY, is_tank=False) is True

    def test_front_hit_on_the_tank_is_not_called_out_but_the_same_hit_on_dps_is(self) -> None:
        summary = _summary(
            units=[_unit("Tank1"), _unit("DPS1"), _unit("Boss", kind="boss", npc_id=100)],
            damage_taken=[
                {"unit": 0, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 90, "amount": 1},
                {"unit": 1, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 10, "amount": 1},
                {"unit": 0, "spell_id": 10, "spell": "Cone", "source_npc_id": 100, "hits": 3, "amount": 300},
                {"unit": 1, "spell_id": 10, "spell": "Cone", "source_npc_id": 100, "hits": 2, "amount": 500},
            ],
        )
        guide_boss = GuideBoss(name="Boss", npc_id=100, abilities=[self.FRONT_ABILITY])
        analysis = compute_analysis(summary, guide_boss)
        assert analysis.tanks == [0]
        avoidable = [c for c in analysis.callouts if c.kind == "avoidable"]
        assert len(avoidable) == 1
        assert avoidable[0].unit == 1
        assert avoidable[0].text == "DPS1 stood in Cone: 2 hits, 500 damage"


class TestCalloutOrderAndFormat:
    def test_deaths_then_avoidable_then_low_dps_then_low_hps(self) -> None:
        summary = _summary(
            encounter={"id": 1, "name": "Boss", "success": False, "fight_ms": 1000},
            units=[
                _unit("Tank1"),
                _unit("Healer1"),
                _unit("DPS1"),
                _unit("Boss", kind="boss", npc_id=100, max_hp=1000),
                _unit("Healer2"),
            ],
            deaths=[
                {"unit": 0, "t": 1000, "killing_blow": {"spell": "Flame Breath", "amount": 1}},
                {"unit": 1, "t": 500, "killing_blow": {"spell": "Fireball", "amount": 1}},
            ],
            damage_taken=[
                {"unit": 0, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 90, "amount": 1},
                {"unit": 2, "spell_id": 1, "spell": "Melee", "source_npc_id": 100, "hits": 10, "amount": 1},
                {"unit": 0, "spell_id": 10, "spell": "Cone", "source_npc_id": 100, "hits": 3, "amount": 300},
                {"unit": 2, "spell_id": 10, "spell": "Cone", "source_npc_id": 100, "hits": 2, "amount": 500},
            ],
            totals=[
                {"unit": 0, "damage_done": 0, "healing_done": 0, "overhealing": 0, "damage_taken": 0},
                {"unit": 1, "damage_done": 0, "healing_done": 100, "overhealing": 0, "damage_taken": 0},
                {"unit": 2, "damage_done": 50, "healing_done": 0, "overhealing": 0, "damage_taken": 1000},
                {"unit": 4, "damage_done": 0, "healing_done": 1800, "overhealing": 0, "damage_taken": 0},
            ],
        )
        guide_boss = GuideBoss(
            name="Boss",
            npc_id=100,
            abilities=[GuideAbility(name="Cone", spell_id=10, front=True)],
            kill_targets=GuideKillTargets(reasonable=10, stretch=5, optimal=2),
        )
        analysis = compute_analysis(summary, guide_boss)
        kinds = [c.kind for c in analysis.callouts]
        assert kinds == ["death", "death", "avoidable", "low_dps", "low_hps"]
        texts = [c.text for c in analysis.callouts]
        assert texts[0] == "Healer1 died to Fireball at 0:00"
        assert texts[1] == "Tank1 died to Flame Breath at 0:01"
        assert texts[2] == "DPS1 stood in Cone: 2 hits, 500 damage"
        assert texts[3] == "DPS1: 50 DPS, needs 100 for a 0:10 kill"
        # Healers' even share is (200 + 1800) / 2 = 1000 HPS; reasonable is 0.6x that.
        assert texts[4] == "Healer1: 200 HPS, needs 600 (their share of the healers' healing)"
