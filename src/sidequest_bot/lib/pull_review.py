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
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

from sidequest_bot.api_client import NightPull, PendingPull, PullDeath, PullEncounter, PullReview, PullSummary
from sidequest_bot.lib.embeds import Colors, make_embed, truncate

if TYPE_CHECKING:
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
GUIDE_CACHE_TTL_SECONDS = 600
DEATH_CLUSTER_WINDOW_MS = 10000
DEATH_CLUSTER_MIN_COUNT = 3

CLASS_BY_SPEC_ID: dict[int, str] = {1482: "Mage", 1484: "Druid", 1486: "Paladin", 1488: "Rogue", 1489: "Shaman"}
"""Verified Forever spec ids from the COMBATANT_INFO class-id slot (``/tmp/sylvanai``'s reference doc). An id
missing here is unverified, so :func:`unit_class` omits it rather than guessing."""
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


def aggregate_damage_sources(summary: PullSummary) -> list[tuple[int | None, str, int]]:
    """Total damage per enemy ability across the whole group: ``(spell_id, spell name, total amount)``."""
    totals: dict[tuple[int | None, str], int] = {}
    for entry in summary.damage_taken:
        key = (entry.spell_id, entry.spell)
        totals[key] = totals.get(key, 0) + entry.amount
    return [(spell_id, name, amount) for (spell_id, name), amount in totals.items()]


def top_damage_sources(
    summary: PullSummary, guide_boss: GuideBoss | None, *, limit: int = MAX_DAMAGE_SOURCES_SHOWN
) -> list[tuple[int | None, str, int, bool]]:
    """The biggest, or most avoidable, enemy-ability damage.

    Returns ``(spell_id, name, amount, avoidable)``, most-avoidable-and-biggest first, up to ``limit``.
    """
    scored = [
        (is_avoidable(match_ability(guide_boss, spell_id=spell_id, spell_name=name)), amount, spell_id, name)
        for spell_id, name, amount in aggregate_damage_sources(summary)
    ]
    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [(spell_id, name, amount, avoidable) for avoidable, amount, spell_id, name in scored[:limit]]


def player_damage_breakdown(
    summary: PullSummary, *, spell_id: int | None, spell_name: str, limit: int = MAX_PLAYERS_PER_DAMAGE_SOURCE
) -> list[tuple[str, int, int]]:
    """Which players ate one enemy ability the most.

    Returns ``(name, hits, amount)``, biggest amount first, up to ``limit``. Lets the coach name people fairly
    instead of blaming "the group".
    """
    totals: dict[int, tuple[int, int]] = {}
    for entry in summary.damage_taken:
        if entry.spell_id == spell_id and entry.spell == spell_name:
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


def build_stats_embed(pull: PendingPull, *, guide_boss: GuideBoss | None) -> discord.Embed:
    """The stats embed posted the moment a pull is seen: title, deaths, damage taken, duration.

    No AI content yet; :func:`apply_review_to_embed` adds that once the review is ready.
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
    damage_sources = top_damage_sources(summary, guide_boss)
    if damage_sources:
        embed.add_field(
            name="Damage taken",
            value=truncate("\n".join(f"{name}: {amount:,}" for _spell_id, name, amount, _avoidable in damage_sources)),
            inline=False,
        )
    embed.add_field(name="Duration", value=format_fight_duration(encounter.fight_ms), inline=True)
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


def build_prompt(pull: PendingPull, guide_boss: GuideBoss | None) -> str:
    """The coaching prompt: aggregate pull facts, the guide's boss entry, and earlier pulls tonight.

    Never includes raw position tracks.
    """
    summary = pull.summary
    encounter = summary.encounter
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
    damage_sources = top_damage_sources(summary, guide_boss)
    if damage_sources:
        lines.append("Biggest damage taken by the group:")
        for spell_id, name, amount, avoidable in damage_sources:
            lines.append(f"- {name}: {amount:,}" + (" (avoidable mechanic)" if avoidable else ""))
            if avoidable:
                players = player_damage_breakdown(summary, spell_id=spell_id, spell_name=name)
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
    lines.extend(_guide_lines(guide_boss))
    lines.extend(_night_lines(pull.night))
    lines.append(
        "You are a calm, specific raid leader coaching the group right after this pull. Use only mechanics named "
        "in the guide notes above; never invent an ability. Name a player only for a clear, evidence-backed "
        "mistake from the facts above. Keep every bullet short, one per line, grouped by role. Point out repeat "
        "mistakes against earlier pulls tonight if there are any.\n"
        "Reply with strict JSON matching this shape exactly, nothing else (no markdown fences, no commentary):\n"
        f"{_RESPONSE_SHAPE}\n"
        '"next_pull" holds at most 3 concrete changes for the next attempt.'
    )
    return "\n".join(lines)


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
