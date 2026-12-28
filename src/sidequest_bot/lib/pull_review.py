"""Pure logic for after-pull review: raid-guide matching, the stats embed, and the AI coaching prompt.

Kept separate from ``plugins/pull_review.py`` so every piece here (matching, aggregation, embed text, prompt text,
JSON parsing) is unit tested directly, with no Discord, HTTP, or model mocking. The raid guide ("owner:
website/website") is fetched once per :data:`GUIDE_CACHE_TTL_SECONDS` from the site's static ``/raid-guides/data.json``
by :class:`RaidGuideCache`, the one piece here that does I/O.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, ValidationError

from sidequest_bot.api_client import (
    NightPull,
    PendingPull,
    PullDeath,
    PullEncounter,
    PullRecord,
    PullReview,
    PullSummary,
)
from sidequest_bot.lib.embeds import Colors, make_embed, truncate
from sidequest_common.schemas.pulls import (
    MAX_CALLOUTS,
    Callout,
    KillTargets,
    PlayerThroughput,
    PullAnalysis,
    TierValues,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    import discord
    import httpx

logger = logging.getLogger(__name__)

MAX_DEATHS_SHOWN = 8
MAX_DAMAGE_SOURCES_SHOWN = 3
MAX_RECAP_ROWS_SHOWN = 3
MAX_PLAYERS_PER_DAMAGE_SOURCE = 5
MAX_KICK_ABILITIES_SHOWN = 5
MAX_DISPEL_ABILITIES_SHOWN = 5
MAX_NIGHT_ENTRIES = 5
MAX_RECORDS_SHOWN = 5
GUIDE_CACHE_TTL_SECONDS = 600
DEATH_CLUSTER_WINDOW_MS = 10000
DEATH_CLUSTER_MIN_COUNT = 3

CLASS_BY_SPEC_ID: dict[int, str] = {
    1482: "Mage",
    1484: "Druid",
    1485: "Hunter",
    1486: "Paladin",
    1487: "Priest",
    1488: "Rogue",
    1489: "Shaman",
    1490: "Warlock",
    1491: "Warrior",
}
"""Forever's COMBATANT_INFO class ids, checked against the class spells each cast in the guild's own logs."""
_OBVIOUS_ROLE_BY_CLASS: dict[str, str] = {"Mage": "DPS", "Rogue": "DPS"}
"""Classes with only one possible role in WoW: Forever's spec lineup. The rest (Druid/Paladin/Shaman) can tank,
heal, or DPS, so :func:`unit_role` omits them rather than guessing."""


# --- Raid guide data (website/website's static /raid-guides/data.json) ---------------------------------------


class GuideAbility(BaseModel):
    """One boss ability entry in the raid guide.

    ``answer`` is a role, ``"kick"``, ``"cc"``, ``"dispel"``, or ``"everyone"`` (a dodge/spread mechanic everyone
    answers).
    """

    name: str
    spell_id: int | None = None
    what: str | None = None
    answer: str | None = None
    front: bool = False
    """A frontal cone/cleave the tank is meant to stand in: hits on a tank are expected, hits on anyone else are
    avoidable (regardless of ``answer``)."""


class GuideKillTargets(BaseModel):
    """``GuideBoss.kill_targets``: the guide's own reasonable/stretch/optimal kill times, in seconds."""

    reasonable: int
    stretch: int
    optimal: int


class GuideBoss(BaseModel):
    """One boss entry in the raid guide."""

    name: str
    aliases: list[str] = Field(default_factory=list)
    npc_id: int | None = None
    anchor: str | None = None
    url: str | None = None
    abilities: list[GuideAbility] = Field(default_factory=list)
    tank: str | None = None
    healer: str | None = None
    dps: str | None = None
    kicks_cc: str | None = None
    kill_targets: GuideKillTargets | None = None


class GuideRaid(BaseModel):
    """One raid entry in the guide."""

    slug: str
    name: str
    bosses: list[GuideBoss] = Field(default_factory=list)


class RaidGuideData(BaseModel):
    """``/raid-guides/data.json``'s whole shape."""

    raids: list[GuideRaid] = Field(default_factory=list)


class RaidGuideCache:
    """Fetches and caches the site's raid guide data for :data:`GUIDE_CACHE_TTL_SECONDS`.

    On a fetch failure, keeps serving the last good copy (or ``None`` if there's never been one) rather than
    blocking a pull's review on a flaky site.
    """

    def __init__(self, http: httpx.AsyncClient, site_base_url: str) -> None:
        self._http = http
        self._url = f"{site_base_url.rstrip('/')}/raid-guides/data.json"
        self._data: RaidGuideData | None = None
        self._fetched_at: float = 0.0

    async def get(self) -> RaidGuideData | None:
        """The cached guide data, refetched when stale."""
        now = time.monotonic()
        if self._data is not None and now - self._fetched_at < GUIDE_CACHE_TTL_SECONDS:
            return self._data
        try:
            response = await self._http.get(self._url)
            response.raise_for_status()
            data = RaidGuideData.model_validate_json(response.content)
        except Exception:
            logger.warning("Couldn't fetch raid guide data from %s", self._url, exc_info=True)
            return self._data
        self._data = data
        self._fetched_at = now
        return data


_LEADING_THE_RE = re.compile(r"^the\s+")
_PUNCT_RE = re.compile(r"[^\w\s]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_guide_name(name: str) -> str:
    """Lowercase, punctuation stripped, leading ``"the "`` dropped: how the contract matches boss/alias names."""
    name = _PUNCT_RE.sub("", name.lower())
    name = _LEADING_THE_RE.sub("", name.strip())
    return _WHITESPACE_RE.sub(" ", name).strip()


def match_boss(guide: RaidGuideData, encounter_name: str) -> GuideBoss | None:
    """The guide boss matching ``encounter_name`` by normalized name or alias, or ``None`` if none matches."""
    target = normalize_guide_name(encounter_name)
    for raid in guide.raids:
        for boss in raid.bosses:
            if any(normalize_guide_name(name) == target for name in (boss.name, *boss.aliases)):
                return boss
    return None


def match_ability(boss: GuideBoss | None, *, spell_id: int | None, spell_name: str) -> GuideAbility | None:
    """``boss``'s guide entry for an ability, by ``spell_id`` first, else by normalized name."""
    if boss is None:
        return None
    if spell_id is not None:
        found = next((ability for ability in boss.abilities if ability.spell_id == spell_id), None)
        if found is not None:
            return found
    target = normalize_guide_name(spell_name)
    return next((ability for ability in boss.abilities if normalize_guide_name(ability.name) == target), None)


_AVOIDABLE_WORDS = ("avoid", "dodge", "spread", "soak the edge", "move out")


def is_avoidable(ability: GuideAbility | None) -> bool:
    """Best-effort: an ``"everyone"`` answer (a dodge/spread mechanic), or guide text that says to avoid it."""
    if ability is None:
        return False
    if ability.answer is not None and ability.answer.strip().lower() == "everyone":
        return True
    text = f"{ability.what or ''} {ability.answer or ''}".lower()
    return any(word in text for word in _AVOIDABLE_WORDS)


# --- Pull stats -----------------------------------------------------------------------------------------------


def unit_name(summary: PullSummary, index: int) -> str:
    """``summary.units[index]``'s name, or a safe fallback if the index is out of range."""
    if 0 <= index < len(summary.units):
        return summary.units[index].name
    return "Someone"


def unit_class(summary: PullSummary, index: int) -> str | None:
    """``summary.units[index]``'s class from its verified spec id, or ``None`` if unknown."""
    if 0 <= index < len(summary.units):
        spec_id = summary.units[index].spec_id
        if spec_id is not None:
            return CLASS_BY_SPEC_ID.get(spec_id)
    return None


def unit_role(summary: PullSummary, index: int) -> str | None:
    """The unit's role, only when its class makes it obvious (see :data:`_OBVIOUS_ROLE_BY_CLASS`)."""
    cls = unit_class(summary, index)
    return _OBVIOUS_ROLE_BY_CLASS.get(cls) if cls is not None else None


def boss_hp_pct_at(summary: PullSummary, t: int) -> float | None:
    """The primary boss's HP% at or just before ``t``, from ``boss_hp``'s once-a-second samples."""
    if not summary.boss_hp:
        return None
    before = [pct for sample_t, pct in summary.boss_hp if sample_t <= t]
    return before[-1] if before else summary.boss_hp[0][1]


def death_lines(summary: PullSummary, *, limit: int = MAX_DEATHS_SHOWN) -> list[tuple[str, str]]:
    """``(name, killing ability)`` for each death, oldest first, up to ``limit``."""
    lines = []
    for death in summary.deaths[:limit]:
        spell = death.killing_blow.spell if death.killing_blow and death.killing_blow.spell else "Unknown"
        lines.append((unit_name(summary, death.unit), spell))
    return lines


def death_detail_lines(summary: PullSummary, *, limit: int = MAX_DEATHS_SHOWN) -> list[str]:
    """A richer per-death breakdown for the AI prompt.

    Time, class/role (if obvious), boss HP% at the time, the killing blow, and the last
    :data:`MAX_RECAP_ROWS_SHOWN` recap hits leading up to it.
    """
    lines = []
    for death in summary.deaths[:limit]:
        name = unit_name(summary, death.unit)
        tag = " ".join(part for part in (unit_class(summary, death.unit), unit_role(summary, death.unit)) if part)
        spell = death.killing_blow.spell if death.killing_blow and death.killing_blow.spell else "Unknown"
        boss_pct = boss_hp_pct_at(summary, death.t)
        header = f"- {name}{f' ({tag})' if tag else ''} died at {format_fight_duration(death.t)} to {spell}"
        if boss_pct is not None:
            header += f" (boss at {boss_pct:.0f}%)"
        lines.append(header)
        for row in death.recap[-MAX_RECAP_ROWS_SHOWN:]:
            row_spell = row.spell or "Unknown"
            amount_text = f"{row.amount:,}" if row.amount is not None else "?"
            hp_text = f"{row.hp_pct:.0f}%" if row.hp_pct is not None else "?"
            lines.append(f"  - {format_fight_duration(row.t)} {row_spell}: {amount_text} (hp {hp_text})")
    return lines


def _death_cluster(
    sorted_deaths: list[PullDeath],
    *,
    window_ms: int = DEATH_CLUSTER_WINDOW_MS,
    min_count: int = DEATH_CLUSTER_MIN_COUNT,
) -> list[PullDeath]:
    """The first run of at least ``min_count`` deaths all within ``window_ms`` of the run's first death."""
    for i in range(len(sorted_deaths)):
        j = i
        while j + 1 < len(sorted_deaths) and sorted_deaths[j + 1].t - sorted_deaths[i].t <= window_ms:
            j += 1
        if j - i + 1 >= min_count:
            return sorted_deaths[i : j + 1]
    return []


def _most_common_spell(deaths: list[PullDeath]) -> str:
    names = [death.killing_blow.spell for death in deaths if death.killing_blow and death.killing_blow.spell]
    return Counter(names).most_common(1)[0][0] if names else "various causes"


def death_timing_summary(summary: PullSummary) -> str | None:
    """First death time, and whether deaths clustered.

    Notes whether 3+ deaths happened within 10s of each other (and to what), or ``None`` with no deaths.
    """
    if not summary.deaths:
        return None
    sorted_deaths = sorted(summary.deaths, key=lambda death: death.t)
    lines = [f"First death at {format_fight_duration(sorted_deaths[0].t)}."]
    cluster = _death_cluster(sorted_deaths)
    if cluster:
        lines.append(
            f"{len(cluster)} deaths within 10s of each other around {format_fight_duration(cluster[0].t)}, "
            f"mostly to {_most_common_spell(cluster)}."
        )
    return " ".join(lines)


def aggregate_damage_sources(
    summary: PullSummary, guide_boss: GuideBoss | None = None, tanks: Iterable[int] = ()
) -> list[tuple[int | None, str, int]]:
    """Total damage per enemy ability across the whole group: ``(spell_id, spell name, total amount)``.

    A ``front`` ability's hits on a tank (``tanks``) are expected, not notable, and never counted here.
    """
    tank_set = set(tanks)
    totals: dict[tuple[int | None, str], int] = {}
    for entry in summary.damage_taken:
        ability = match_ability(guide_boss, spell_id=entry.spell_id, spell_name=entry.spell)
        if ability is not None and ability.front and entry.unit in tank_set:
            continue
        key = (entry.spell_id, entry.spell)
        totals[key] = totals.get(key, 0) + entry.amount
    return [(spell_id, name, amount) for (spell_id, name), amount in totals.items()]


def top_damage_sources(
    summary: PullSummary,
    guide_boss: GuideBoss | None,
    *,
    tanks: Iterable[int] = (),
    limit: int = MAX_DAMAGE_SOURCES_SHOWN,
) -> list[tuple[int | None, str, int, bool]]:
    """The biggest, or most avoidable, enemy-ability damage.

    Returns ``(spell_id, name, amount, avoidable)``, most-avoidable-and-biggest first, up to ``limit``. A
    ``front`` ability's hits on a tank (``tanks``) are expected and excluded from both the amount and the
    avoidable check (see :func:`is_avoidable_for_unit`).
    """
    scored = [
        (
            is_avoidable_for_unit(match_ability(guide_boss, spell_id=spell_id, spell_name=name), is_tank=False),
            amount,
            spell_id,
            name,
        )
        for spell_id, name, amount in aggregate_damage_sources(summary, guide_boss, tanks)
    ]
    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [(spell_id, name, amount, avoidable) for avoidable, amount, spell_id, name in scored[:limit]]


def player_damage_breakdown(
    summary: PullSummary,
    *,
    spell_id: int | None,
    spell_name: str,
    exclude_units: Iterable[int] = (),
    limit: int = MAX_PLAYERS_PER_DAMAGE_SOURCE,
) -> list[tuple[str, int, int]]:
    """Which players ate one enemy ability the most.

    Returns ``(name, hits, amount)``, biggest amount first, up to ``limit``. Lets the coach name people fairly
    instead of blaming "the group". ``exclude_units`` drops units (tanks eating a ``front`` ability) whose hits
    are expected, not a mistake worth naming.
    """
    exclude = set(exclude_units)
    totals: dict[int, tuple[int, int]] = {}
    for entry in summary.damage_taken:
        if entry.spell_id == spell_id and entry.spell == spell_name and entry.unit not in exclude:
            hits, amount = totals.get(entry.unit, (0, 0))
            totals[entry.unit] = (hits + entry.hits, amount + entry.amount)
    rows = [(unit_name(summary, unit), hits, amount) for unit, (hits, amount) in totals.items()]
    rows.sort(key=lambda row: row[2], reverse=True)
    return rows[:limit]


def kick_stats(summary: PullSummary, guide_boss: GuideBoss | None) -> list[tuple[str, int, int, list[str]]]:
    """For each guide ability answered ``"kick"``: ``(name, casts, interrupted count, interrupter names)``."""
    if guide_boss is None:
        return []
    rows = []
    kick_abilities = [
        ability
        for ability in guide_boss.abilities
        if (ability.answer or "").strip().lower() == "kick" and ability.spell_id is not None
    ]
    for ability in kick_abilities[:MAX_KICK_ABILITIES_SHOWN]:
        casts = sum(1 for cast in summary.enemy_casts if cast.spell_id == ability.spell_id and cast.event == "start")
        matches = [interrupt for interrupt in summary.interrupts if interrupt.extra_spell_id == ability.spell_id]
        interrupters = [unit_name(summary, match.source) for match in matches if match.source is not None]
        if casts or matches:
            rows.append((ability.name, casts, len(matches), interrupters))
    return rows


def dispel_stats(summary: PullSummary, guide_boss: GuideBoss | None) -> list[tuple[str, int, int, float]]:
    """For each guide debuff answered ``"dispel"``: ``(name, applications, dispels, average uptime seconds)``."""
    if guide_boss is None:
        return []
    rows = []
    dispel_abilities = [
        ability
        for ability in guide_boss.abilities
        if (ability.answer or "").strip().lower() == "dispel" and ability.spell_id is not None
    ]
    for ability in dispel_abilities[:MAX_DISPEL_ABILITIES_SHOWN]:
        matching_debuffs = [debuff for debuff in summary.debuffs if debuff.spell_id == ability.spell_id]
        applications = sum(debuff.count for debuff in matching_debuffs)
        avg_uptime_s = (
            sum(debuff.uptime_ms for debuff in matching_debuffs) / len(matching_debuffs) / 1000
            if matching_debuffs
            else 0.0
        )
        dispelled = sum(1 for dispel in summary.dispels if dispel.extra_spell_id == ability.spell_id)
        if applications or dispelled:
            rows.append((ability.name, applications, dispelled, avg_uptime_s))
    return rows


def format_fight_duration(fight_ms: int) -> str:
    """``fight_ms`` as ``m:ss``, e.g. ``3:11``."""
    total_seconds = max(fight_ms, 0) // 1000
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}"


def pull_title(encounter: PullEncounter, attempt: int, boss_hp_pct_end: float | None) -> str:
    """The embed title: ``"Kill · <boss>"`` or ``"Wipe <attempt> · <boss> · <hp>%"``."""
    if encounter.success:
        return f"Kill · {encounter.name}"
    pct = f"{boss_hp_pct_end:.0f}%" if boss_hp_pct_end is not None else "?%"
    return f"Wipe {attempt} · {encounter.name} · {pct}"


def record_lines(records: Iterable[PullRecord], *, limit: int = MAX_RECORDS_SHOWN) -> list[str]:
    """``"name: value metric (prev previous_best)"`` for each personal best, up to ``limit``."""
    return [
        f"{record.name}: {record.value:,.0f} {record.metric} (prev {record.previous_best:,.0f})"
        for record in list(records)[:limit]
    ]


def best_wipe_pct(pull: PendingPull) -> tuple[float, int] | None:
    """``(boss hp%, attempt)`` for the closest call tonight (this pull included), or ``None`` with no wipes yet."""
    candidates = [
        (entry.boss_hp_pct_end, entry.attempt)
        for entry in pull.night
        if not entry.success and entry.boss_hp_pct_end is not None
    ]
    if not pull.summary.encounter.success and pull.summary.boss_hp_pct_end is not None:
        candidates.append((pull.summary.boss_hp_pct_end, pull.attempt))
    return min(candidates, key=lambda pair: pair[0]) if candidates else None


def night_tally(pull: PendingPull) -> tuple[int, int]:
    """``(kills, wipes)`` tonight on this boss, this pull included."""
    kills = sum(1 for entry in pull.night if entry.success) + (1 if pull.summary.encounter.success else 0)
    wipes = sum(1 for entry in pull.night if not entry.success) + (0 if pull.summary.encounter.success else 1)
    return kills, wipes


def night_progress_lines(pull: PendingPull) -> list[str]:
    """Running total tonight: the closest call so far, and the kill/wipe tally, for a wipe's embed."""
    lines = []
    best = best_wipe_pct(pull)
    if best is not None:
        pct, attempt = best
        lines.append(f"Best so far: {pct:.0f}% (attempt {attempt})")
    kills, wipes = night_tally(pull)
    tally = f"{kills} kill" + ("s" if kills != 1 else "")
    tally += f", {wipes} wipe" + ("s" if wipes != 1 else "")
    lines.append(f"{tally} tonight")
    return lines


def build_stats_embed(pull: PendingPull, *, guide_boss: GuideBoss | None, tanks: Iterable[int] = ()) -> discord.Embed:
    """The stats embed posted the moment a pull is seen: title, deaths, damage taken, duration.

    No AI content yet; :func:`apply_review_to_embed` adds that once the review is ready. ``tanks`` keeps a
    ``front`` ability's expected hits on a tank out of "Damage taken" (see :func:`top_damage_sources`). A kill
    adds any personal bests it set (plus a tally of earlier ones tonight); a wipe adds the night's running
    progress (the closest call so far, and the kill/wipe tally).
    """
    summary = pull.summary
    encounter = summary.encounter
    embed = make_embed(
        pull_title(encounter, pull.attempt, summary.boss_hp_pct_end),
        color=Colors.GREEN if encounter.success else Colors.RED,
    )
    deaths = death_lines(summary)
    if deaths:
        field_name = "Deaths" if len(deaths) == len(summary.deaths) else f"Deaths ({len(summary.deaths)})"
        embed.add_field(
            name=field_name,
            value=truncate("\n".join(f"{name} → {spell}" for name, spell in deaths)),
            inline=False,
        )
    damage_sources = top_damage_sources(summary, guide_boss, tanks=tanks)
    if damage_sources:
        embed.add_field(
            name="Damage taken",
            value=truncate("\n".join(f"{name}: {amount:,}" for _spell_id, name, amount, _avoidable in damage_sources)),
            inline=False,
        )
    embed.add_field(name="Duration", value=format_fight_duration(encounter.fight_ms), inline=True)
    if encounter.success:
        lines = record_lines(pull.records)
        if lines or pull.night_records:
            if pull.night_records:
                lines.append(f"+{pull.night_records} more earlier tonight")
            embed.add_field(name="Personal records", value=truncate("\n".join(lines)), inline=False)
    else:
        embed.add_field(name="Night progress", value=truncate("\n".join(night_progress_lines(pull))), inline=True)
    return embed


def apply_review_to_embed(embed: discord.Embed, review: PullReview) -> discord.Embed:
    """Adds the AI headline and next-pull bullets to an already-posted stats embed, in place."""
    if review.headline:
        embed.description = review.headline
    if review.next_pull:
        embed.add_field(
            name="Next pull",
            value=truncate("\n".join(f"- {item}" for item in review.next_pull)),
            inline=False,
        )
    return embed


COACH_ROLE_FIELDS: tuple[tuple[str, str, bool], ...] = (
    ("raid", "Raid", False),
    ("tank", "Tank", True),
    ("healer", "Healer", True),
    ("dps", "DPS", True),
)
"""``(notes key, field name, inline)`` in the order the review page shows them."""


def build_coach_embed(pull: PendingPull, review: PullReview) -> discord.Embed | None:
    """The coach's notes, posted as a reply under the pull's stats message once the review is done.

    The stats message already carries the headline and the next-pull bullets, so this holds the rest of what the
    review page shows: the notes for the raid and each role, then each named player's note. ``None`` when the
    review has none of those.
    """
    embed = make_embed(
        f"Coach's notes · {pull_title(pull.summary.encounter, pull.attempt, pull.summary.boss_hp_pct_end)}",
        color=Colors.SITE_GOLD,
    )
    embed.url = pull.url
    for key, name, inline in COACH_ROLE_FIELDS:
        notes = review.notes.get(key) or []
        if notes:
            embed.add_field(name=name, value=truncate("\n".join(f"- {note}" for note in notes)), inline=inline)
    if review.players:
        embed.add_field(
            name="Players",
            value=truncate("\n".join(f"**{player.name}:** {player.note}" for player in review.players)),
            inline=False,
        )
    return embed if embed.fields else None


# --- AI coaching prompt ----------------------------------------------------------------------------------------

_RESPONSE_SHAPE = (
    '{"status": "done", "headline": "...", '
    '"notes": {"raid": ["..."], "tank": ["..."], "healer": ["..."], "dps": ["..."]}, '
    '"players": [{"name": "...", "note": "..."}], "next_pull": ["...", "...", "..."]}'
)


def build_prompt(pull: PendingPull, guide_boss: GuideBoss | None, analysis: PullAnalysis | None = None) -> str:
    """The coaching prompt: aggregate pull facts, the guide's boss entry, and earlier pulls tonight.

    Never includes raw position tracks. Computes :func:`compute_analysis` itself when ``analysis`` isn't given.
    """
    summary = pull.summary
    encounter = summary.encounter
    if analysis is None:
        analysis = compute_analysis(summary, guide_boss)
    tanks = analysis.tanks
    lines = [
        f"Encounter: {encounter.name} (attempt {pull.attempt} tonight, group size {encounter.group_size or '?'}).",
        "Result: "
        + ("Kill" if encounter.success else f"Wipe at {_pct_text(summary.boss_hp_pct_end)}")
        + f", fight length {format_fight_duration(encounter.fight_ms)}.",
    ]
    detail_lines = death_detail_lines(summary)
    if detail_lines:
        lines.append("Deaths:")
        lines.extend(detail_lines)
        timing = death_timing_summary(summary)
        if timing:
            lines.append(timing)
    else:
        lines.append("No deaths.")
    damage_sources = top_damage_sources(summary, guide_boss, tanks=tanks)
    if damage_sources:
        lines.append(
            "Biggest damage taken by the group (a front ability's hits on a tank are expected and already "
            "excluded; never criticize those):"
        )
        for spell_id, name, amount, avoidable in damage_sources:
            lines.append(f"- {name}: {amount:,}" + (" (avoidable mechanic)" if avoidable else ""))
            if avoidable:
                ability = match_ability(guide_boss, spell_id=spell_id, spell_name=name)
                exclude = tanks if ability is not None and ability.front else ()
                players = player_damage_breakdown(summary, spell_id=spell_id, spell_name=name, exclude_units=exclude)
                lines.extend(
                    f"  - {player_name}: {hits} hits, {amount:,} damage" for player_name, hits, amount in players
                )
    kicks = kick_stats(summary, guide_boss)
    if kicks:
        lines.append("Kicks:")
        for name, casts, interrupted, interrupters in kicks:
            who = ", ".join(interrupters) if interrupters else "nobody"
            lines.append(f"- {name}: {interrupted}/{casts} casts interrupted (by {who}).")
    dispels = dispel_stats(summary, guide_boss)
    if dispels:
        lines.append("Dispels:")
        for name, applications, dispelled, avg_uptime_s in dispels:
            lines.append(
                f"- {name}: applied {applications} times, dispelled {dispelled} times, "
                f"average uptime {avg_uptime_s:.0f}s."
            )
    lines.extend(_throughput_lines(analysis))
    lines.extend(_guide_lines(guide_boss))
    lines.extend(_night_lines(pull.night))
    lines.append(
        "You are a calm, specific raid leader coaching the group right after this pull. Use only mechanics named "
        "in the guide notes above; never invent an ability. Name a player only for a clear, evidence-backed "
        "mistake from the facts above. Keep every bullet short, one per line, grouped by role. Point out repeat "
        "mistakes against earlier pulls tonight if there are any. A boss's frontal ability (marked above as "
        "excluded for tanks) hitting the tank is expected damage, never a mistake to call out.\n"
        "Reply with strict JSON matching this shape exactly, nothing else (no markdown fences, no commentary):\n"
        f"{_RESPONSE_SHAPE}\n"
        + (
            "This pull killed the boss: the headline congratulates the raid in one line, the notes say what to "
            'tighten for a cleaner, faster kill next time, and "next_pull" is an empty list.'
            if encounter.success
            else '"next_pull" holds at most 3 concrete changes for the next attempt.'
        )
    )
    return "\n".join(lines)


def _throughput_lines(analysis: PullAnalysis) -> list[str]:
    """The DPS/HPS table: role, output, the three kill-time needs, and verdict, for the AI prompt."""
    if not analysis.players:
        return []
    lines = ["Throughput (DPS players need enough DPS, healers enough HPS, for each kill-time tier):"]
    for player in analysis.players:
        if player.role == "tank":
            lines.append(f"- {player.name} (tank): {player.dps} DPS, {player.hps} HPS.")
            continue
        rate = player.dps if player.role == "dps" else player.hps
        unit = "DPS" if player.role == "dps" else "HPS"
        if player.need is not None:
            lines.append(
                f"- {player.name} ({player.role}): {rate} {unit}, needs "
                f"{player.need.reasonable}/{player.need.stretch}/{player.need.optimal} "
                f"(reasonable/stretch/optimal), verdict {player.verdict}."
            )
        else:
            lines.append(f"- {player.name} ({player.role}): {rate} {unit}, no kill-time target available.")
    return lines


def _pct_text(boss_hp_pct_end: float | None) -> str:
    return f"{boss_hp_pct_end:.0f}% boss HP" if boss_hp_pct_end is not None else "unknown boss HP"


def _guide_lines(guide_boss: GuideBoss | None) -> list[str]:
    if guide_boss is None:
        return ["No raid guide entry matched this boss; don't invent mechanics, coach from the facts above only."]
    lines = [f"Guide notes for {guide_boss.name}:"]
    for label, value in (("Tank", guide_boss.tank), ("Healer", guide_boss.healer), ("DPS", guide_boss.dps)):
        if value:
            lines.append(f"- {label}: {value}")
    if guide_boss.kicks_cc:
        lines.append(f"- Kicks/CC: {guide_boss.kicks_cc}")
    for ability in guide_boss.abilities:
        answer = f" (answer: {ability.answer})" if ability.answer else ""
        lines.append(f"- {ability.name}: {ability.what or ''}{answer}")
    return lines


def _night_lines(night: list[NightPull]) -> list[str]:
    entries = night[-MAX_NIGHT_ENTRIES:]
    if not entries:
        return []
    lines = ["Earlier pulls tonight:"]
    for earlier in entries:
        result = "kill" if earlier.success else f"wipe at {_pct_text(earlier.boss_hp_pct_end)}"
        deaths = ", ".join(f"{death.name}/{death.spell}" for death in earlier.deaths) or "no deaths"
        lines.append(f"- Attempt {earlier.attempt} on {earlier.encounter_name}: {result}, deaths: {deaths}")
    return lines


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_review_json(text: str) -> PullReview | None:
    """``text`` as a :class:`PullReview`, or ``None`` if it isn't valid JSON matching the shape.

    Strips a markdown code fence first, since models sometimes wrap JSON in one despite being asked not to.
    """
    stripped = _FENCE_RE.sub("", text.strip()).strip()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    payload.setdefault("status", "done")
    try:
        return PullReview.model_validate(payload)
    except ValidationError:
        return None


# --- Pull analysis (contract section 2: kill targets, DPS/HPS checks, raid-chat callouts) --------------------

TANK_ABILITIES = frozenset(
    {
        "Taunt",
        "Growl",
        "Mocking Blow",
        "Challenging Shout",
        "Challenging Roar",
        "Hand of Reckoning",
        "Righteous Defense",
        "Shield Slam",
        "Shield Block",
        "Shield Wall",
        "Revenge",
        "Holy Shield",
        "Avenger's Shield",
        "Seal of Fury",
        "Templar's Bulwark",
        "Maul",
    }
)
"""Abilities only a tank keeps using: taunts, shield blocks, Forever's shield seal and bear attacks."""
TANK_CLASSES = frozenset({None, "Warrior", "Paladin", "Druid", "Shaman"})
MIN_TANK_ABILITY_USES = 3
TANK_ABILITY_HIT_SHARE = 0.04
"""A player using tank abilities counts as a tank from this share of the pull's melee hits."""
TANK_MELEE_HIT_SHARE = 0.15
"""Without tank abilities, a non-healer on a class that can tank needs this share."""
MIN_TANK_HITS = 3
TIER_NAMES: tuple[str, str, str] = ("reasonable", "stretch", "optimal")
BENCHMARK_DPS: dict[str, int] = {"reasonable": 300, "stretch": 400, "optimal": 525}
"""Derived kill targets' per-DPS-player benchmark, from the guild's own pulls.

Every DPS player active for most of the fight across the guild's first 21 raid pulls (Onyxia, Barrow Deeps;
December 2026) ran 287 / 326 / 401 / 515 / 574 DPS at the 10th / 20th / 50th / 80th / 90th percentile in 10-player
pulls, 287 / 347 / 449 / 577 / 667 in 40-player ones. So reasonable is about the 15th percentile (falling short means
clearly behind the rest of the guild), stretch about the median, optimal the top fifth. The guild's 10-player kills
ran 2,500-2,960 raid DPS; these give about 2,150 / 2,750 / 3,500 for a 6-DPS group. Raise them as gear improves.
"""
HEALER_SHARE_MULTIPLIERS: dict[str, float] = {"reasonable": 0.6, "stretch": 0.9, "optimal": 1.25}
"""Healer tiers as a multiple of an even split of the healers' combined effective healing.

Healing follows incoming damage, so a fixed HPS target can't be met by healing harder. Measured against their
co-healers instead: across the same pulls a healer ran 0.28-1.81x the healers' average, with 2 of 73 under 0.6x.
"""
MIN_HEALERS_TO_COMPARE = 2
"""A lone healer has nobody to be measured against, so gets no HPS target."""


def is_avoidable_for_unit(ability: GuideAbility | None, *, is_tank: bool) -> bool:
    """Whether ``ability``'s damage was avoidable for a unit with this tank status.

    A ``front`` ability (a frontal cone/cleave the tank is meant to stand in) is never avoidable for a tank, and
    always avoidable for anyone else; otherwise falls back to :func:`is_avoidable`.
    """
    if ability is None:
        return False
    if ability.front:
        return not is_tank
    return is_avoidable(ability)


def _format_seconds(seconds: int) -> str:
    return format_fight_duration(seconds * 1000)


def _article_for(seconds_text: str) -> str:
    return "an" if seconds_text.startswith("8") else "a"


def _primary_boss_unit(summary: PullSummary, guide_boss: GuideBoss | None) -> int | None:
    """The index of the boss with the most health, or ``None``.

    Companion 0.16.0 and older flag the largest enemy in sight, even one that never fights: four druids with more
    health than Bandalar watch his whole fight. So a boss that hurt the group comes before one that didn't, and the
    guide's boss counts whatever it was flagged as.
    """
    guide_npc_id = guide_boss.npc_id if guide_boss is not None else None
    bosses = [
        i
        for i, unit in enumerate(summary.units)
        if unit.kind == "boss" or (guide_npc_id is not None and unit.npc_id == guide_npc_id)
    ]
    attackers = {row.source_npc_id for row in summary.damage_taken if row.source_npc_id is not None}
    fought = [i for i in bosses if summary.units[i].npc_id in attackers]
    return max(fought or bosses, key=lambda i: summary.units[i].max_hp or 0, default=None)


def _folded_totals(summary: PullSummary) -> dict[int, dict[str, int]]:
    """Every player's damage/healing totals, with their pets' totals folded in."""
    totals_by_unit = {row.unit: row for row in summary.totals}
    folded: dict[int, dict[str, int]] = {}
    for i, unit in enumerate(summary.units):
        if unit.kind != "player":
            continue
        row = totals_by_unit.get(i)
        folded[i] = {
            "damage_done": row.damage_done if row else 0,
            "healing_done": row.healing_done if row else 0,
            "overhealing": row.overhealing if row else 0,
            "damage_taken": row.damage_taken if row else 0,
        }
    for i, unit in enumerate(summary.units):
        if unit.kind != "pet" or unit.owner is None or unit.owner not in folded:
            continue
        row = totals_by_unit.get(i)
        if row is None:
            continue
        owner = folded[unit.owner]
        owner["damage_done"] += row.damage_done
        owner["healing_done"] += row.healing_done
        owner["overhealing"] += row.overhealing
    return folded


def _detect_tanks(summary: PullSummary, folded: dict[int, dict[str, int]]) -> list[int]:
    """Who tanked, most melee hits first. The site's pull page uses the same rule (``rolesOf``).

    Counts melee hits from every enemy, not just the boss: an upload keeps one melee row per player, named after the
    first enemy to land one, so a boss's own hits can't be told apart from its adds'.
    """
    hits_by_unit: dict[int, int] = {}
    for row in summary.damage_taken:
        if row.spell_id != 1 and row.spell != "Melee":
            continue
        if 0 <= row.unit < len(summary.units) and summary.units[row.unit].kind == "player":
            hits_by_unit[row.unit] = hits_by_unit.get(row.unit, 0) + row.hits
    total_hits = sum(hits_by_unit.values())
    uses = Counter(cast.unit for cast in summary.player_casts or () if cast.spell in TANK_ABILITIES)

    def tanked(unit: int, hits: int) -> bool:
        if uses[unit] >= MIN_TANK_ABILITY_USES and hits >= TANK_ABILITY_HIT_SHARE * total_hits:
            return True
        return (
            hits >= max(MIN_TANK_HITS, TANK_MELEE_HIT_SHARE * total_hits)
            and folded[unit]["healing_done"] <= folded[unit]["damage_done"]
            and unit_class(summary, unit) in TANK_CLASSES
        )

    by_hits = sorted(hits_by_unit.items(), key=lambda pair: pair[1], reverse=True)
    return [unit for unit, hits in by_hits if tanked(unit, hits)]


def _detect_roles(
    summary: PullSummary, tanks: list[int], folded: dict[int, dict[str, int]]
) -> tuple[list[int], list[int]]:
    """``(healers, dps)``: non-tank players split by whether their healing outweighs their damage."""
    tank_set = set(tanks)
    healers, dps = [], []
    for i, unit in enumerate(summary.units):
        if unit.kind != "player" or i in tank_set:
            continue
        totals = folded.get(i, {"damage_done": 0, "healing_done": 0})
        if totals["healing_done"] > totals["damage_done"] and totals["healing_done"] > 0:
            healers.append(i)
        else:
            dps.append(i)
    return healers, dps


REVIVE_AFTER_MS = 1500
"""A unit seen this long after its last death was brought back (a battle res, a soulstone), like the replay's rule."""


def _active_seconds(summary: PullSummary, unit_index: int) -> float:
    """Seconds this unit counted toward the fight.

    Until its last death, or the whole fight if it never died or was brought back after it. (Dividing by the first
    death made a player rezzed at 0:19 show 9,650 DPS.)
    """
    fight_s = max(summary.encounter.fight_ms, 0) / 1000.0
    last_death = max((d.t for d in summary.deaths if d.unit == unit_index), default=None)
    if last_death is None or summary.last_seen_ms.get(unit_index, -1) > last_death + REVIVE_AFTER_MS:
        return fight_s
    return min(max(last_death, 0) / 1000.0, fight_s)


def _throughput(active_s: float, totals: dict[str, int]) -> tuple[int, int]:
    """``(dps, hps)`` for one player: damage/effective-healing per second it was active."""
    if active_s <= 0:
        return 0, 0
    dps = round(totals["damage_done"] / active_s)
    effective_healing = max(totals["healing_done"] - totals["overhealing"], 0)
    hps = round(effective_healing / active_s)
    return dps, hps


def _kill_targets(
    boss_max_hp: int | None, guide_boss: GuideBoss | None, *, tanks_healers_dps: int, n_dps: int
) -> KillTargets | None:
    """The guide's kill times (``source="guide"``), or ones derived from the boss's health, or ``None``."""
    if not boss_max_hp:
        return None
    if guide_boss is not None and guide_boss.kill_targets is not None:
        kt = guide_boss.kill_targets
        seconds = {"reasonable": kt.reasonable, "stretch": kt.stretch, "optimal": kt.optimal}
        raid_dps = {tier: round(boss_max_hp / value) if value else 0 for tier, value in seconds.items()}
        return KillTargets(source="guide", seconds=TierValues(**seconds), raid_dps=TierValues(**raid_dps))
    raid_dps = {tier: max(0, BENCHMARK_DPS[tier] * n_dps + tanks_healers_dps) for tier in TIER_NAMES}
    seconds = {tier: round(boss_max_hp / value) if value else 0 for tier, value in raid_dps.items()}
    return KillTargets(source="derived", seconds=TierValues(**seconds), raid_dps=TierValues(**raid_dps))


def _dps_need(targets: KillTargets | None, *, tanks_healers_dps: int, n_dps: int) -> TierValues | None:
    """DPS a DPS player needs per tier, or ``None`` with no kill targets or no DPS players."""
    if targets is None or n_dps <= 0:
        return None
    return TierValues(
        **{tier: max(0, round((getattr(targets.raid_dps, tier) - tanks_healers_dps) / n_dps)) for tier in TIER_NAMES}
    )


def _healer_need(healer_hps: list[int]) -> TierValues | None:
    """HPS a healer needs per tier (multiples of an even split of the healers' healing).

    ``None`` with fewer than :data:`MIN_HEALERS_TO_COMPARE` healers or no healing.
    """
    if len(healer_hps) < MIN_HEALERS_TO_COMPARE or sum(healer_hps) <= 0:
        return None
    share = sum(healer_hps) / len(healer_hps)
    return TierValues(**{tier: max(0, round(HEALER_SHARE_MULTIPLIERS[tier] * share)) for tier in TIER_NAMES})


def _verdict(value: int, need: TierValues | None) -> Literal["optimal", "stretch", "reasonable", "short"] | None:
    """The highest tier ``value`` meets, else ``"short"``; ``None`` with no ``need`` (tanks, or no targets)."""
    if need is None:
        return None
    if value >= need.optimal:
        return "optimal"
    if value >= need.stretch:
        return "stretch"
    if value >= need.reasonable:
        return "reasonable"
    return "short"


def _death_callouts(summary: PullSummary) -> list[Callout]:
    callouts = []
    for death in sorted(summary.deaths, key=lambda d: d.t):
        name = unit_name(summary, death.unit)
        spell = death.killing_blow.spell if death.killing_blow and death.killing_blow.spell else "Unknown"
        text = f"{name} died to {spell} at {format_fight_duration(death.t)}"
        callouts.append(Callout(kind="death", unit=death.unit, name=name, text=text))
    return callouts


def _avoidable_callouts(summary: PullSummary, guide_boss: GuideBoss | None, tanks: list[int]) -> list[Callout]:
    tank_set = set(tanks)
    entries = []
    for row in summary.damage_taken:
        if not (0 <= row.unit < len(summary.units)) or summary.units[row.unit].kind != "player":
            continue
        ability = match_ability(guide_boss, spell_id=row.spell_id, spell_name=row.spell)
        if ability is not None and is_avoidable_for_unit(ability, is_tank=row.unit in tank_set):
            entries.append((row, ability))
    entries.sort(key=lambda pair: pair[0].amount, reverse=True)
    callouts = []
    for row, ability in entries:
        name = unit_name(summary, row.unit)
        text = f"{name} stood in {ability.name}: {row.hits} hits, {row.amount:,} damage"
        callouts.append(Callout(kind="avoidable", unit=row.unit, name=name, text=text))
    return callouts


def _low_dps_callouts(players: list[PlayerThroughput], targets: KillTargets | None) -> list[Callout]:
    if targets is None:
        return []
    kill_text = _format_seconds(targets.seconds.reasonable)
    article = _article_for(kill_text)
    callouts = []
    for player in players:
        if player.role == "dps" and player.verdict == "short" and player.need is not None:
            text = f"{player.name}: {player.dps} DPS, needs {player.need.reasonable} for {article} {kill_text} kill"
            callouts.append(Callout(kind="low_dps", unit=player.unit, name=player.name, text=text))
    return callouts


def _low_hps_callouts(players: list[PlayerThroughput]) -> list[Callout]:
    callouts = []
    for player in players:
        if player.role == "healer" and player.verdict == "short" and player.need is not None:
            text = (
                f"{player.name}: {player.hps} HPS, needs {player.need.reasonable} (their share of the healers' healing)"
            )
            callouts.append(Callout(kind="low_hps", unit=player.unit, name=player.name, text=text))
    return callouts


def compute_analysis(summary: PullSummary, guide_boss: GuideBoss | None) -> PullAnalysis:
    """The bot's deterministic numbers for a pull: roles, kill targets, per-player DPS/HPS, and callouts."""
    boss_unit = _primary_boss_unit(summary, guide_boss)
    boss_max_hp = summary.units[boss_unit].max_hp if boss_unit is not None else None
    folded = _folded_totals(summary)
    tanks = _detect_tanks(summary, folded)
    healers, dps = _detect_roles(summary, tanks, folded)
    tank_set, healer_set = set(tanks), set(healers)

    active_s_by_unit: dict[int, float] = {}
    throughput_by_unit: dict[int, tuple[int, int]] = {}
    for i, unit in enumerate(summary.units):
        if unit.kind != "player":
            continue
        active_s_by_unit[i] = _active_seconds(summary, i)
        throughput_by_unit[i] = _throughput(active_s_by_unit[i], folded[i])

    tanks_healers_dps = sum(throughput_by_unit[i][0] for i in (*tanks, *healers) if i in throughput_by_unit)
    n_dps = len(dps)
    targets = _kill_targets(boss_max_hp, guide_boss, tanks_healers_dps=tanks_healers_dps, n_dps=n_dps)
    dps_need = _dps_need(targets, tanks_healers_dps=tanks_healers_dps, n_dps=n_dps)
    healer_need = _healer_need([throughput_by_unit[i][1] for i in healers])

    players: list[PlayerThroughput] = []
    for i, unit in enumerate(summary.units):
        if unit.kind != "player":
            continue
        role = "tank" if i in tank_set else "healer" if i in healer_set else "dps"
        unit_dps, unit_hps = throughput_by_unit[i]
        if role == "tank":
            need, verdict = None, None
        elif role == "healer":
            need, verdict = healer_need, _verdict(unit_hps, healer_need)
        else:
            need, verdict = dps_need, _verdict(unit_dps, dps_need)
        players.append(
            PlayerThroughput(
                unit=i,
                name=unit_name(summary, i),
                role=role,
                active_s=active_s_by_unit[i],
                dps=unit_dps,
                hps=unit_hps,
                need=need,
                verdict=verdict,
            )
        )

    callouts = [
        *_death_callouts(summary),
        *_avoidable_callouts(summary, guide_boss, tanks),
        *_low_dps_callouts(players, targets),
        *_low_hps_callouts(players),
    ][:MAX_CALLOUTS]

    return PullAnalysis(
        boss_max_hp=boss_max_hp,
        targets=targets,
        tanks=tanks,
        healers=healers,
        dps=dps,
        players=players,
        callouts=callouts,
    )
