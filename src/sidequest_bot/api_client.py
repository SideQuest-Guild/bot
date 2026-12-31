"""Typed HTTP client for the SideQuest API. The only way the bot talks to the API."""

import itertools
import logging
from datetime import date, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, Self
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from tenacity import AsyncRetrying, before_sleep_log, retry_if_exception, stop_after_attempt, wait_exponential

from sidequest_common.schemas import (
    AchievementCategorySchema,
    AchievementCategoryTree,
    AchievementSchema,
    ActivityAck,
    AddonSchema,
    AnnouncementPosted,
    AwayNowReport,
    BadgeAck,
    BadgeSyncReport,
    BeastFamilySchema,
    BeastSchema,
    CaseAttachmentsWanted,
    CaseMessageIn,
    CaseTranscript,
    ConfirmByDiscordRequest,
    CouncilLogEntry,
    CouncilLogKind,
    CouncilLogPage,
    CouncilPostedBody,
    DiscordEventReconcile,
    DiscordEventState,
    DiscordInterestReport,
    DiscordLiveReport,
    DiscordPushAck,
    DiscordRosterConfirmRequest,
    DiscordSyncPending,
    EventSummary,
    GroupPresenceReport,
    GroupSessionClose,
    GroupSessionCreate,
    GroupSessionSchema,
    GroupSessionUpdate,
    GroupTranscriptPurge,
    GuildConfigSchema,
    GuildConfigUpdate,
    GuildCrafters,
    GuildRoleIn,
    GuildRolesReplace,
    IncidentCaseLink,
    IncidentCreate,
    IncidentPostAck,
    IncidentSchema,
    IncidentUpdate,
    LeaderboardPage,
    LevelRoleSchema,
    LevelRoleUpsert,
    MarketReport,
    MarketReportKind,
    MemberLevelSchema,
    MemberLink,
    MemberListing,
    MemberProfileIn,
    MemberProfilesReplace,
    MessageBackfill,
    MessageBackfillResult,
    ModCaseCreate,
    ModCaseSchema,
    ModCaseUpdate,
    PendingAnnouncement,
    PendingAnnouncementsPage,
    QuestSchema,
    QuestSearchResult,
    RankSchema,
    RecipeDetail,
    Recruiting,
    RecruitShoutoutAck,
    RoleMenuCreate,
    RoleMenuOptionUpsert,
    RoleMenuSchema,
    RoleMenuUpdate,
    RoleResetCandidate,
    SetXPRequest,
    Signup,
    SignupByDiscord,
    SignupNoticeAck,
    SignupNoticesPage,
    SignupUpsert,
    SoftresDiscordAck,
    SoftresDiscordGroup,
    SoftresDiscordRequest,
    SoftresDiscordSheetCreated,
    SoftresSheetFromDiscord,
    VoicePresenceReport,
    VoiceXPRequest,
    WeeklyBoardEvent,
    WeeklyBoardMessage,
    XPActivityReport,
    XPAwardResult,
    XPGrantResult,
)
from sidequest_common.schemas.pulls import PullAnalysis
from sidequest_common.schemas.raid_signups import (
    DiscordServerReport,
    DiscordServerSettings,
    RaidSignupAnswer,
    RaidSignupAnswered,
    RaidSignupAssistants,
    RaidSignupMove,
    RaidSignupPing,
    RaidSignupPost,
    RaidSignupPosted,
    RaidSignupUpdate,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from types import TracebackType

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"

_LEVEL_ROLES = TypeAdapter(list[LevelRoleSchema])
_CASES = TypeAdapter(list[ModCaseSchema])
_INCIDENTS = TypeAdapter(list[IncidentSchema])
_ROLE_MENUS = TypeAdapter(list[RoleMenuSchema])
_EVENTS = TypeAdapter(list[EventSummary])
_MEMBER_LINKS = TypeAdapter(list[MemberLink])
_ROLE_RESETS = TypeAdapter(list[RoleResetCandidate])
_WEEKLY_BOARD_EVENTS = TypeAdapter(list[WeeklyBoardEvent])
_GROUP_SESSIONS = TypeAdapter(list[GroupSessionSchema])
_XP_GRANTS = TypeAdapter(list[XPGrantResult])
_ADDONS = TypeAdapter(list[AddonSchema])
_ACHIEVEMENT_CATEGORIES = TypeAdapter(list[AchievementCategoryTree])
_QUEST_SEARCH_RESULTS = TypeAdapter(list[QuestSearchResult])
_BEASTS = TypeAdapter(list[BeastSchema])
_BEAST_FAMILIES = TypeAdapter(list[BeastFamilySchema])
_SOFTRES_DISCORD_REQUESTS = TypeAdapter(list[SoftresDiscordRequest])


class PullUnit(BaseModel):
    """One combatant in a pull's ``units`` list (``PullSummary v1``).

    Mirrors the contract by hand: the bot never needs the full summary shape (no raw position tracks), only what
    the stats embed and AI prompt use.
    """

    guid: str
    name: str
    kind: Literal["player", "pet", "boss", "npc"]
    spec_id: int | None = None
    ilvl: float | None = None
    max_hp: int | None = None
    owner: int | None = None
    npc_id: int | None = None


class PullKillingBlow(BaseModel):
    """The hit that killed a unit (``PullDeath.killing_blow``)."""

    source: int | None = None
    spell_id: int | None = None
    spell: str | None = None
    amount: int = 0
    overkill: int | None = None


class PullDeathRecapRow(BaseModel):
    """One damage/heal row in a death's last-10s recap (``PullDeath.recap``)."""

    t: int
    kind: str
    source: int | None = None
    spell_id: int | None = None
    spell: str | None = None
    amount: int | None = None
    hp_pct: float | None = None


class PullDeath(BaseModel):
    """One group member's death, with its killing blow and recap."""

    unit: int
    t: int
    killing_blow: PullKillingBlow | None = None
    recap: list[PullDeathRecapRow] = Field(default_factory=list)


class PullDamageTaken(BaseModel):
    """One group member's total damage from one enemy ability (``PullSummary.damage_taken``)."""

    unit: int
    spell_id: int | None = None
    spell: str
    source_npc_id: int | None = None
    hits: int = 0
    amount: int = 0


class PullUnitTotals(BaseModel):
    """One unit's damage/healing tallies for the pull (``PullSummary.totals``)."""

    unit: int
    damage_done: int = 0
    healing_done: int = 0
    overhealing: int = 0
    damage_taken: int = 0


class PullEnemyCast(BaseModel):
    """One ``SPELL_CAST_START``/``SPELL_CAST_SUCCESS`` by a boss or NPC (``PullSummary.enemy_casts``)."""

    t: int
    source: int | None = None
    event: str
    spell_id: int | None = None
    spell: str
    target: int | None = None


class PullPlayerCast(BaseModel):
    """One successful cast by a player (``PullSummary.player_casts``)."""

    unit: int
    spell: str


class PullInterrupt(BaseModel):
    """One interrupted enemy cast (``PullSummary.interrupts``)."""

    t: int
    source: int | None = None
    target: int | None = None
    spell_id: int | None = None
    spell: str | None = None
    extra_spell_id: int | None = None
    extra_spell: str | None = None


class PullDebuff(BaseModel):
    """One hostile-applied debuff's uptime on a group member (``PullSummary.debuffs``)."""

    unit: int
    spell_id: int | None = None
    spell: str
    count: int = 0
    uptime_ms: int = 0


class PullDispel(BaseModel):
    """One dispel of a hostile debuff (``PullSummary.dispels``)."""

    t: int
    source: int | None = None
    target: int | None = None
    spell_id: int | None = None
    spell: str | None = None
    extra_spell_id: int | None = None
    extra_spell: str | None = None


class PullEncounter(BaseModel):
    """``PullSummary.encounter``."""

    id: int
    name: str
    difficulty: int | None = None
    group_size: int | None = None
    instance_id: int | None = None
    zone: str | None = None
    success: bool
    fight_ms: int


class PullSummary(BaseModel):
    """The subset of ``PullSummary v1`` (the shared contract) the bot reads.

    Never ``tracks``, so the AI prompt can't accidentally leak raw position data: only each unit's last sample
    time is kept from them (``last_seen_ms``), to tell a player who was brought back after dying.
    """

    encounter: PullEncounter
    last_seen_ms: dict[int, int] = Field(default_factory=dict)
    boss_hp_pct_end: float | None = None
    pug: bool = False
    """Whether this pull belongs to a pickup run, never a guild raid. The API sends no ``channel_id`` for a PUG
    pull, and the bot double-checks this flag itself before posting (see ``pull_review``'s ``_announce``)."""
    units: list[PullUnit] = Field(default_factory=list)
    deaths: list[PullDeath] = Field(default_factory=list)
    damage_taken: list[PullDamageTaken] = Field(default_factory=list)
    totals: list[PullUnitTotals] = Field(default_factory=list)
    boss_hp: list[tuple[int, float]] = Field(default_factory=list)
    enemy_casts: list[PullEnemyCast] = Field(default_factory=list)
    player_casts: list[PullPlayerCast] | None = None
    """``None`` from a Companion too old to record them."""
    interrupts: list[PullInterrupt] = Field(default_factory=list)
    debuffs: list[PullDebuff] = Field(default_factory=list)
    dispels: list[PullDispel] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _last_seen_from_tracks(cls, data: Any) -> Any:  # pydantic hands over the raw payload
        if not isinstance(data, dict) or "tracks" not in data:
            return data
        data = dict(data)
        tracks = data.pop("tracks") or {}
        units = tracks.get("units") if isinstance(tracks, dict) else None
        if isinstance(units, dict):
            data.setdefault(
                "last_seen_ms",
                {int(index): int(samples[-1][0]) for index, samples in units.items() if samples},
            )
        return data


class NightPullDeath(BaseModel):
    """One death shown for an earlier pull tonight (``GET .../pulls/pending``'s ``night`` list)."""

    name: str
    spell: str


class NightPull(BaseModel):
    """One earlier pull of the same night, for spotting repeat mistakes."""

    id: str
    attempt: int
    encounter_name: str
    success: bool
    boss_hp_pct_end: float | None = None
    death_count: int = 0
    deaths: list[NightPullDeath] = Field(default_factory=list)


class PullRecord(BaseModel):
    """One personal-best improvement set on this pull's kill (``PendingPull.records``).

    ``metric`` is the throughput kind the record was set in; ``value`` is this kill's number, ``previous_best``
    the prior record it beat. Only genuine improvements over earlier kills, never a first-ever number.
    """

    name: str
    metric: Literal["DPS", "HPS"]
    value: float
    previous_best: float


PullReviewStatus = Literal["pending", "done", "failed", "skipped"]


class PendingPull(BaseModel):
    """``GET /api/guilds/{id}/pulls/pending``: a pull still needing a Discord post or an AI review."""

    id: str
    url: str
    attempt: int
    channel_id: str | None = None
    discord_message_id: str | None = None
    review_status: PullReviewStatus
    summary: PullSummary
    night: list[NightPull] = Field(default_factory=list)
    records: list[PullRecord] = Field(default_factory=list)
    """Personal bests this kill set, vs each player's prior best kill of the same boss. Empty on a wipe."""
    night_records: int = 0
    """Count of personal bests set on *earlier* kills tonight (not this pull's own ``records``)."""


class PullReviewPlayerNote(BaseModel):
    """One player's individual coaching note (``Review.players``)."""

    name: str
    note: str


class PullReview(BaseModel):
    """Body for ``PUT .../pulls/{id}/review``. Mirrors the contract's ``Review`` shape by hand."""

    status: Literal["done", "failed", "skipped"]
    headline: str | None = None
    notes: dict[str, list[str]] = Field(default_factory=dict)
    players: list[PullReviewPlayerNote] = Field(default_factory=list)
    next_pull: list[str] = Field(default_factory=list)
    model: str | None = None
    analysis: PullAnalysis | None = None


class PullDiscordLink(BaseModel):
    """Body for ``PUT .../pulls/{id}/discord``."""

    message_id: str
    channel_id: str


class PullChannelConfig(BaseModel):
    """Body/response for ``GET``/``PUT /api/guilds/{id}/pulls/channel``."""

    channel_id: str | None = None


_PENDING_PULLS = TypeAdapter(list[PendingPull])


class SignupPull(BaseModel):
    """A finished pull review to post in the server a raid signup is in."""

    signup_id: UUID
    server_id: str
    channel_id: str
    pull: PendingPull
    review: PullReview | None = None


_SIGNUP_PULLS = TypeAdapter(list[SignupPull])
_SIGNUP_POSTS = TypeAdapter(list[RaidSignupPost])
_SIGNUP_PINGS = TypeAdapter(list[RaidSignupPing])

WeeklyCategory = Literal["Professions", "Classes", "Raids", "Dungeons", "Blue posts"]

WEEKLY_CHANGES_BATCH = 500
"""Max entries per ``POST .../weekly/changes`` call; more are sent as further calls."""


class WeeklyChangeIn(BaseModel):
    """One durable change line for ``POST /api/guilds/{id}/weekly/changes``.

    Mirrors the website's contract by hand: the schema isn't in the ``sidequest-common`` pin yet.
    """

    category: WeeklyCategory
    text: str = Field(max_length=300)
    url: str
    published_at: datetime


class WeeklyChangesRequest(BaseModel):
    """Body for ``POST /api/guilds/{id}/weekly/changes``."""

    changes: list[WeeklyChangeIn]


class WeeklyLine(BaseModel):
    """One line of a :class:`WeeklyIssue` section. ``url`` is empty, relative, or an absolute ``https`` link."""

    text: str
    url: str = ""


class WeeklySection(BaseModel):
    """One titled group of lines in a :class:`WeeklyIssue`."""

    title: str
    lines: list[WeeklyLine] = Field(default_factory=list)


class WeeklyLesson(BaseModel):
    """The issue's short lesson: a title, a few body lines, and one tip."""

    title: str
    body: list[str] = Field(default_factory=list)
    tip: str


class WeeklyMacro(BaseModel):
    """One class macro the issue shares. ``wow_class`` is ``"General"`` or an exact class name."""

    wow_class: str
    title: str
    code: str
    detail: str


class WeeklyQuiz(BaseModel):
    """The issue's one multiple-choice quiz question."""

    question: str
    choices: list[str] = Field(default_factory=list)


class WeeklyHunt(BaseModel):
    """The issue's optional scavenger-hunt clue."""

    image: str
    clue: str


class WeeklyIssue(BaseModel):
    """``GET /api/weekly``'s ``issue`` (and ``preview``), and ``POST .../weekly/dispatch``'s same shape.

    Mirrors the website's public ``Issue`` contract by hand (see ``local://herald.md``): the schema isn't in the
    ``sidequest-common`` pin yet.
    """

    week: str
    number: int
    revision: int = 1
    headline: str
    intro: str
    sections: list[WeeklySection] = Field(default_factory=list)
    lesson: WeeklyLesson
    macros: list[WeeklyMacro] = Field(default_factory=list)
    quiz: WeeklyQuiz
    hunt: WeeklyHunt | None = None
    prize: str
    cover: str = ""
    caption: str = ""


class WeeklyReward(BaseModel):
    """One cosmetic-role grant in ``POST .../weekly/dispatch``'s ``rewards`` (``title`` has no ``Herald:`` prefix)."""

    discord_id: str
    title: str


class WeeklyCorrection(BaseModel):
    """A replacement for a specific, previously acknowledged News post."""

    message_id: int
    issue: WeeklyIssue


class WeeklyDispatch(BaseModel):
    """``POST /api/guilds/{id}/weekly/dispatch`` (no body): what's newly due to post, if anything."""

    issue: WeeklyIssue | None = None
    preview: WeeklyIssue | None = None
    rewards: list[WeeklyReward] = Field(default_factory=list)
    correction: WeeklyCorrection | None = None


class WeeklyAck(BaseModel):
    """Body for ``POST /api/guilds/{id}/weekly/ack``."""

    week: str
    preview: bool
    message_id: str
    revision: int = 1


class ItemSummary(BaseModel):
    """One item in a search result (``GET /api/items``); no icon or tooltip.

    Mirrors the website's ``ItemSearchResult`` by hand: the item schemas aren't in the ``sidequest-common`` pin yet.
    """

    item_id: int
    name: str
    quality: str = Field(description="Battle.net's quality constant, such as `EPIC`.")
    quality_name: str = Field(description="The quality as the game shows it, such as `Epic`.")
    inventory_type: str = Field(description="Battle.net's slot constant, such as `TWOHWEAPON`.")
    inventory_type_name: str = Field(description="The slot as the game shows it, such as `Two-Hand`.")
    item_level: int
    required_level: int


class ItemSearchPage(BaseModel):
    """One page of item search results (``GET /api/items``). Mirrors the website's ``ItemSearchPage`` by hand."""

    page: int
    page_count: int
    results: list[ItemSummary]


class Item(BaseModel):
    """An item with its tooltip (``GET /api/items/{item_id}``). Mirrors the website's ``ItemSchema`` by hand."""

    item_id: int
    name: str
    quality: str = Field(description="Battle.net's quality constant, such as `EPIC`.")
    quality_name: str = Field(description="The quality as the game shows it, such as `Epic`.")
    item_class: str
    item_subclass: str
    inventory_type: str = Field(description="Battle.net's slot constant, such as `TWOHWEAPON`.")
    inventory_type_name: str = Field(description="The slot as the game shows it, such as `Two-Hand`.")
    item_level: int
    required_level: int
    sell_price: int = Field(description="What a vendor pays, in copper.")
    is_equippable: bool
    icon_url: str | None
    tooltip: list[str] = Field(description="The tooltip's text lines in order, below the item's name.")


class RosterSyncReport(BaseModel):
    """``POST /api/guilds/{id}/characters/sync``.

    Mirrors the website's ``RosterSyncReport`` by hand: phase 3's character schemas aren't in the
    ``sidequest-common`` pin yet.
    """

    members: int
    joined: list[str]
    left: list[str]
    profiles_refreshed: int
    characters_linked: int
    members_confirmed: int = 0
    """Members newly confirmed on the guild roster because one of their Battle.net characters is in it."""


class CharacterGearItem(BaseModel):
    """One equipped item, as shown in ``/who``'s gear field.

    Mirrors a subset of the website's ``CharacterGear`` by hand: phase 4's character schemas aren't in the
    ``sidequest-common`` pin yet.
    """

    slot_name: str
    name: str
    item_level: int | None


class CharacterHunterPet(BaseModel):
    """One of a hunter's tamed pets, as shown in ``/who``'s Pets field.

    Mirrors the website's ``CharacterHunterPet`` by hand: phase 4's character schemas aren't in the
    ``sidequest-common`` pin yet. ``creature`` is the tamed beast's species name (e.g. "Great Goretusk").
    """

    name: str
    level: int
    creature: str
    creature_id: int
    active: bool = False


class CharacterSheet(BaseModel):
    """The subset of the website's ``CharacterSheet`` this bot shows: the gear list and any hunter pets.

    ``hunter_pets`` defaults empty so the bot works against a site that hasn't deployed it yet.
    """

    gear: list[CharacterGearItem]
    hunter_pets: list[CharacterHunterPet] = Field(default_factory=list)


class CharacterSummary(BaseModel):
    """A character's Battle.net summary (``GET /api/characters/`` or ``GET /api/characters/?q=``).

    Mirrors the website's ``CharacterSummary`` by hand: phase 4's character schemas aren't in the
    ``sidequest-common`` pin yet. ``profile_found`` is false while Battle.net has no profile for the character; the
    summary then holds only what the guild roster says.
    """

    model_config = ConfigDict(populate_by_name=True)

    slug: str
    name: str
    surname: str
    level: int
    wow_class: str | None = Field(default=None, alias="class")
    race: str | None = None
    faction: str | None = None
    guild_name: str | None = None
    guild_slug: str | None = None
    in_roster: bool
    guild_rank: int | None = None
    rank_name: str | None = None
    item_level: int | None = None
    spec: str | None = None
    achievement_points: int | None = None
    honorable_kills: int | None = None
    pvp_rank: int | None = None
    last_login_at: datetime | None = None
    profile_found: bool
    fetched_at: datetime | None = None


class CharacterPage(CharacterSummary):
    """A character's summary plus its sheet (``GET /api/characters/{slug}``).

    ``sheet`` is ``None`` while Battle.net has no profile for the character.
    """

    sheet: CharacterSheet | None = None


class CharacterMilestone(BaseModel):
    """A roster character reaching level 40 or 60 (``GET .../characters/milestones/pending``).

    Mirrors the website's ``CharacterMilestoneSchema`` by hand: phase 4's milestone schema isn't in the
    ``sidequest-common`` pin yet.
    """

    model_config = ConfigDict(populate_by_name=True)

    id: UUID
    slug: str
    name: str
    surname: str
    wow_class: str | None = Field(default=None, alias="class")
    level: int
    reached_at: datetime
    posted_at: datetime | None = None


class MilestonePosted(BaseModel):
    """Body for ``POST .../characters/milestones/{id}/posted``: the Discord message the bot posted."""

    discord_message_id: int | None = None


_CHARACTER_SUMMARIES = TypeAdapter(list[CharacterSummary])
_PENDING_MILESTONES = TypeAdapter(list[CharacterMilestone])

AUCTION_TREND_DAYS = 14
"""Days of daily price history ``get_item_price`` returns in ``trend`` (``sidequest-common`` ``AUCTION_TREND_DAYS``)."""
MAX_AUCTION_WATCHES = 25
"""Per-member cap on auction watches (``sidequest-common`` ``MAX_AUCTION_WATCHES``); upsert returns 409 past it."""


class AuctionHousePrice(BaseModel):
    """One auction house's current price for an item.

    Mirrors the website's ``AuctionHousePrice`` by hand: the auctions schemas aren't in the ``sidequest-common``
    pin yet.
    """

    house_id: int
    house_name: str
    unit_price: int
    quantity: int
    listings: int
    updated_at: datetime


class AuctionTrendPoint(BaseModel):
    """One day's lowest price in a 14-day trend. Mirrors the website's ``AuctionTrendPoint`` by hand."""

    day: date
    unit_price: int


class ItemAuctionPrice(BaseModel):
    """``GET /api/auctions/prices/{item_id}``: an item's current price across every faction house, plus trend.

    Mirrors the website's ``ItemAuctionPrice`` by hand. ``unit_price`` is the lowest across houses, ``None`` when
    nobody lists the item.
    """

    item_id: int
    unit_price: int | None
    quantity_total: int
    houses: list[AuctionHousePrice]
    trend: list[AuctionTrendPoint]
    updated_at: datetime | None


class AuctionSyncHouse(BaseModel):
    """One house's counts from an auction sync. Mirrors the website's ``AuctionSyncHouse`` by hand."""

    house_id: int
    house_name: str
    auctions: int
    commodities: int


class AuctionSyncReport(BaseModel):
    """``POST /api/guilds/{id}/auctions/sync``. Mirrors the website's ``AuctionSyncReport`` by hand."""

    houses: list[AuctionSyncHouse]
    items_priced: int
    alerts_queued: int


class AuctionWatch(BaseModel):
    """A member's price watch on one item. Mirrors the website's ``AuctionWatch`` by hand."""

    id: UUID
    item_id: int
    item_name: str | None
    icon_url: str | None
    max_unit_price: int
    current_unit_price: int | None
    created_at: datetime
    last_alerted_at: datetime | None


class AuctionWatchCreate(BaseModel):
    """Body for ``POST .../auction-watches``: upserts by ``item_id``. Mirrors ``AuctionWatchCreate`` by hand."""

    item_id: int = Field(gt=0)
    max_unit_price: int = Field(ge=1, le=10_000_000_000)


class AuctionAlertSchema(BaseModel):
    """A queued price alert, ready to DM. Mirrors the website's ``AuctionAlertSchema`` by hand."""

    id: UUID
    discord_user_id: int
    member_name: str
    item_id: int
    item_name: str | None
    icon_url: str | None
    unit_price: int
    max_unit_price: int
    quantity: int
    house_name: str
    created_at: datetime


_AUCTION_WATCHES = TypeAdapter(list[AuctionWatch])
_AUCTION_ALERTS = TypeAdapter(list[AuctionAlertSchema])

SIM_SLOTS = (
    "head",
    "neck",
    "shoulder",
    "back",
    "chest",
    "wrist",
    "hands",
    "waist",
    "legs",
    "feet",
    "finger1",
    "finger2",
    "trinket1",
    "trinket2",
    "main_hand",
    "off_hand",
    "ranged",
)
"""Every gear slot the sim understands, matching the website's ``SimItem.slot`` literal."""

SIM_MOBS = ("humanoid", "undead", "beast", "demon", "dragonkin", "elemental", "giant", "mechanical")
"""Every mob type the sim understands, matching the website's ``SimItem``/``SimRequest`` ``mobs`` literal."""

MAX_SIM_SWAPS = 6
MAX_SIM_WEARING = 17
MAX_QUEUED_SIMS_PER_MEMBER = 3
"""Jobs queued or running at once per ``requested_by`` before the API answers 409 (``sidequest-common`` constant)."""


class SimItem(BaseModel):
    """One item to try or correct a baseline with.

    Mirrors the website's ``SimItem`` by hand: the sim schemas aren't in the ``sidequest-common`` pin yet.
    ``item`` is a numeric item id, a Wowhead URL containing ``item=ID``, or an item name (case-insensitive,
    resolved against the sim's item database); the bot never resolves it itself.
    """

    item: str
    slot: str | None = None
    enchant: str | None = None
    suffix: str | None = None


class SimRequest(BaseModel):
    """Body for ``POST /api/guilds/{id}/sims``. Mirrors the website's ``SimRequest`` by hand."""

    character: str
    swaps: list[SimItem] = Field(min_length=1, max_length=MAX_SIM_SWAPS)
    wearing: list[SimItem] = Field(default_factory=list, max_length=MAX_SIM_WEARING)
    spec: str | None = None
    talents: str | None = None
    targets: list[int] = Field(default_factory=lambda: [1, 4])
    mobs: list[str] = Field(default_factory=lambda: ["humanoid"])
    duration: int = 90
    requested_by: str | None = None


SimJobStatus = Literal["queued", "running", "done", "failed"]


class SimMetrics(BaseModel):
    """One set of per-run metrics. Mirrors the website's ``SimMetrics`` by hand."""

    dps: float | None = None
    tps: float | None = None
    dtps: float | None = None
    hps: float | None = None


class SimRow(BaseModel):
    """One target-count/mob combination's baseline vs swapped metrics. Mirrors ``SimRow`` by hand."""

    targets: int
    mob: str
    baseline: SimMetrics
    swapped: SimMetrics
    delta_pct: SimMetrics
    noise: list[str] = Field(default_factory=list)


class SimResultItem(BaseModel):
    """One side of a gear change: ``None`` on ``from_item`` means the slot was empty.

    Mirrors the website's (unnamed, inlined) item-change schema by hand.
    """

    id: int
    name: str


_SIM_ITEMS = TypeAdapter(list[SimResultItem])


class SimChange(BaseModel):
    """One slot's before/after item in a comparison.

    Mirrors the website's (unnamed, inlined) change schema by hand.
    """

    slot: str
    from_item: SimResultItem | None = None
    to_item: SimResultItem


class SimComparison(BaseModel):
    """One full gear-change scenario (all swaps applied, or one possible slot for an unslotted ring/trinket swap).

    Mirrors the website's ``SimComparison`` by hand.
    """

    label: str
    changes: list[SimChange]
    rows: list[SimRow]


class SimResult(BaseModel):
    """A finished sim's full output. Mirrors the website's ``SimResult`` by hand."""

    character: str
    class_name: str
    spec: str
    role: Literal["tank", "healer", "dps"]
    level: int
    gear_fetched_at: datetime | None = None
    iterations: int
    duration: int
    comparisons: list[SimComparison]
    notes: list[str] = Field(default_factory=list)


class SimJob(BaseModel):
    """``POST``/``GET /api/guilds/{id}/sims(/{id})``. Mirrors the website's ``SimJob`` by hand."""

    id: UUID
    status: SimJobStatus
    position: int | None = None
    error: str | None = None
    result: SimResult | None = None
    created_at: datetime


class APIError(Exception):
    """The API returned an error response, or couldn't be reached. Every client failure is an APIError."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"API error {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class NotFoundError(APIError):
    """The API returned 404."""


class APIUnavailableError(APIError):
    """The API couldn't be reached (connection/timeout) after retries. Reported as status 503."""


class APIResponseShapeError(APIError):
    """The API answered, but not in the shape this bot expects: usually the other half of a rolling deploy.

    Raised as an APIError (status 502) so every caller's existing APIError handling covers it; a bare pydantic
    ValidationError escaping a discord.py ``tasks.loop`` would stop that loop until the bot restarts.
    """


def battlenet_failure_message(exc: APIError, unavailable_message: str) -> str | None:
    """Member-facing text for a Battle.net-related failure, or ``None`` if ``exc`` is something else.

    503 means Battle.net didn't answer or isn't configured, so ``unavailable_message`` fits. 502 means Battle.net
    answered with something the API couldn't parse; ``exc.detail`` already explains that to the member, and it's
    not worth a warning traceback since it's a known, API-reported condition.
    """
    if exc.status_code == HTTPStatus.SERVICE_UNAVAILABLE:
        return unavailable_message
    if exc.status_code == HTTPStatus.BAD_GATEWAY:
        return exc.detail
    return None


def _parse[T](validate: Callable[[object], T], data: object) -> T:
    """Validate an API response with ``validate``, turning a schema mismatch into :class:`APIResponseShapeError`."""
    try:
        return validate(data)
    except ValidationError as exc:
        detail = f"unexpected response shape ({exc.error_count()} error(s)): {exc.errors()[0]['loc']}"
        raise APIResponseShapeError(HTTPStatus.BAD_GATEWAY, detail) from exc


def _is_retryable(exc: BaseException) -> bool:
    """Idempotent requests: retry any transport error or 5xx."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, APIError) and exc.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR


def _never_sent(exc: BaseException) -> bool:
    """Non-idempotent requests (POST): retry only if the request never reached the server."""
    return isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)


def _retrying(predicate: Callable[[BaseException], bool]) -> AsyncRetrying:
    return AsyncRetrying(
        retry=retry_if_exception(predicate),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, max=4),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )


class SideQuestAPI:
    """Async client for the SideQuest API.

    Retries 3x with backoff: idempotent methods on transport errors/5xx, POST only when the connection never opened
    (so a case or XP award is never recorded twice). 4xx is never retried.

    Pass ``client`` to reuse an existing ``httpx.AsyncClient`` (tests pass Litestar's ``AsyncTestClient``).
    """

    def __init__(self, base_url: str, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=10.0)
        self._headers = {API_KEY_HEADER: api_key}

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: BaseModel | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        params: dict[str, Any] | None = None,
        exclude_unset: bool = False,
    ) -> Any:
        json = body.model_dump(mode="json", exclude_unset=exclude_unset) if body is not None else None
        retrying = _retrying(_never_sent if method == "POST" else _is_retryable)
        try:
            return await retrying(
                self._send, method, path, json=json, content=content, content_type=content_type, params=params
            )
        except httpx.TransportError as exc:
            raise APIUnavailableError(HTTPStatus.SERVICE_UNAVAILABLE, f"API unreachable: {exc!r}") from exc

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json: Any,
        content: bytes | None,
        content_type: str | None,
        params: dict[str, Any] | None,
    ) -> Any:
        headers = {**self._headers, "Content-Type": content_type} if content_type is not None else self._headers
        response = await self._client.request(method, path, json=json, content=content, params=params, headers=headers)
        if response.status_code == HTTPStatus.NO_CONTENT:
            return None
        if response.is_error:
            try:
                detail = str(response.json().get("detail", response.text))
            except ValueError:
                detail = response.text
            error_cls = NotFoundError if response.status_code == HTTPStatus.NOT_FOUND else APIError
            raise error_cls(response.status_code, detail)
        return response.json()

    @staticmethod
    def _guild(guild_id: int) -> str:
        return f"/api/guilds/{guild_id}"

    # --- Guild config

    async def get_guild_config(self, guild_id: int) -> GuildConfigSchema:
        """Config for ``guild_id`` (created with defaults on first access)."""
        data = await self._request("GET", f"{self._guild(guild_id)}/config")
        return _parse(GuildConfigSchema.model_validate, data)

    async def update_guild_config(self, guild_id: int, changes: GuildConfigUpdate) -> GuildConfigSchema:
        """Apply only the fields set on ``changes``."""
        data = await self._request("PATCH", f"{self._guild(guild_id)}/config", body=changes, exclude_unset=True)
        return _parse(GuildConfigSchema.model_validate, data)

    # --- Loot council

    async def pending_council_log(self, guild_id: int) -> list[CouncilLogEntry]:
        """Council decisions and voids not yet posted, oldest first (max 25, raises ``NotFoundError`` otherwise)."""
        data = await self._request("GET", f"{self._guild(guild_id)}/loot/council/pending")
        return _parse(CouncilLogPage.model_validate, data).items

    async def ack_council_log(self, guild_id: int, loot_id: UUID, kind: CouncilLogKind) -> None:
        """Confirm ``loot_id``'s ``kind`` posted; ``pending_council_log`` stops reporting it."""
        body = CouncilPostedBody(kind=kind)
        await self._request("POST", f"{self._guild(guild_id)}/loot/council/{loot_id}/posted", body=body)

    # --- Member links

    async def list_member_links(self, guild_id: int) -> list[MemberLink]:
        """Every signed-in member of ``guild_id``, and whether they've also linked Battle.net."""
        data = await self._request("GET", f"{self._guild(guild_id)}/member-links")
        return _parse(_MEMBER_LINKS.validate_python, data)

    async def mark_character_nick(self, guild_id: int, discord_id: int) -> None:
        """Record the bot's one character-nickname call for ``discord_id``; it never renames them again."""
        await self._request("POST", f"{self._guild(guild_id)}/member-links/{discord_id}/character-nick")

    async def confirm_discord_member(
        self, guild_id: int, discord_id: int, request: DiscordRosterConfirmRequest
    ) -> MemberLink:
        """**Confirm in guild**: confirm a Discord-only member on the roster.

        Creates their ``Member`` row from ``request.profile`` if they have none, else refreshes it.
        """
        data = await self._request(
            "PUT", f"{self._guild(guild_id)}/discord-members/{discord_id}/roster-confirmation", body=request
        )
        return _parse(MemberLink.model_validate, data)

    # --- Away

    async def get_away_now(self, guild_id: int) -> list[int]:
        """Discord ids of members marked away today (America/Chicago)."""
        data = await self._request("GET", f"{self._guild(guild_id)}/away-now")
        return _parse(AwayNowReport.model_validate, data).discord_ids

    # --- Leveling

    async def award_xp(self, guild_id: int, user_id: int) -> XPAwardResult:
        """Award one message's worth of XP (API enforces cooldown and amount)."""
        data = await self._request("POST", f"{self._guild(guild_id)}/members/{user_id}/xp")
        return _parse(XPAwardResult.model_validate, data)

    async def set_xp(self, guild_id: int, user_id: int, xp: int) -> MemberLevelSchema:
        """Overwrite a member's XP total; level is recomputed."""
        data = await self._request("PUT", f"{self._guild(guild_id)}/members/{user_id}/xp", body=SetXPRequest(xp=xp))
        return _parse(MemberLevelSchema.model_validate, data)

    async def grant_voice_xp(self, guild_id: int, request: VoiceXPRequest) -> list[XPGrantResult]:
        """Voice XP for members the bot found eligible this minute."""
        data = await self._request("POST", f"{self._guild(guild_id)}/xp/voice", body=request)
        return _parse(_XP_GRANTS.validate_python, data)

    async def sync_activity_xp(self, guild_id: int) -> XPActivityReport:
        """Pay any newly earned event and #lfg group XP (idempotent; safe to poll)."""
        data = await self._request("POST", f"{self._guild(guild_id)}/xp/activity")
        return _parse(XPActivityReport.model_validate, data)

    async def backfill_messages(self, guild_id: int, request: MessageBackfill) -> MessageBackfillResult:
        """Push message counts read once from channel history (idempotent; keeps ``max(existing, reported)``)."""
        data = await self._request("PUT", f"{self._guild(guild_id)}/activity/messages", body=request)
        return _parse(MessageBackfillResult.model_validate, data)

    async def get_rank(self, guild_id: int, user_id: int) -> RankSchema:
        """A member's rank; members without XP get ``rank=None`` and zeros."""
        data = await self._request("GET", f"{self._guild(guild_id)}/members/{user_id}/rank")
        return _parse(RankSchema.model_validate, data)

    async def get_leaderboard(self, guild_id: int, *, limit: int = 10, offset: int = 0) -> LeaderboardPage:
        """Highest XP first."""
        data = await self._request(
            "GET", f"{self._guild(guild_id)}/leaderboard", params={"limit": limit, "offset": offset}
        )
        return _parse(LeaderboardPage.model_validate, data)

    async def list_level_roles(self, guild_id: int) -> list[LevelRoleSchema]:
        """Level rewards, lowest level first."""
        return _parse(_LEVEL_ROLES.validate_python, await self._request("GET", f"{self._guild(guild_id)}/level-roles"))

    async def set_level_role(self, guild_id: int, level: int, role_id: int) -> LevelRoleSchema:
        """Grant ``role_id`` at ``level`` (replaces any existing reward for that level)."""
        data = await self._request(
            "PUT", f"{self._guild(guild_id)}/level-roles/{level}", body=LevelRoleUpsert(role_id=role_id)
        )
        return _parse(LevelRoleSchema.model_validate, data)

    async def delete_level_role(self, guild_id: int, level: int) -> None:
        """Remove the reward at ``level``. Raises NotFoundError if none."""
        await self._request("DELETE", f"{self._guild(guild_id)}/level-roles/{level}")

    # --- Moderation cases

    async def create_case(self, guild_id: int, case: ModCaseCreate) -> ModCaseSchema:
        """Record a moderation action; the API assigns the case number."""
        return _parse(
            ModCaseSchema.model_validate, await self._request("POST", f"{self._guild(guild_id)}/cases", body=case)
        )

    async def list_cases(
        self, guild_id: int, *, user_id: int | None = None, limit: int = 25, offset: int = 0
    ) -> list[ModCaseSchema]:
        """Newest first, optionally only for ``user_id``."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if user_id is not None:
            params["user_id"] = user_id
        return _parse(
            _CASES.validate_python, await self._request("GET", f"{self._guild(guild_id)}/cases", params=params)
        )

    async def get_case(self, guild_id: int, case_number: int) -> ModCaseSchema:
        """One case. Raises NotFoundError if missing."""
        data = await self._request("GET", f"{self._guild(guild_id)}/cases/{case_number}")
        return _parse(ModCaseSchema.model_validate, data)

    async def update_case(self, guild_id: int, case_number: int, changes: ModCaseUpdate) -> ModCaseSchema:
        """Edit a case: its reason or handler, or a report's status, closing note or thread. Only set fields go."""
        data = await self._request(
            "PATCH", f"{self._guild(guild_id)}/cases/{case_number}", body=changes, exclude_unset=True
        )
        return _parse(ModCaseSchema.model_validate, data)

    async def upsert_case_message(
        self, guild_id: int, case_number: int, message_id: int, message: CaseMessageIn
    ) -> CaseAttachmentsWanted:
        """Record one message from a report/response thread's live transcript, as it's posted or edited.

        Returns the attachments on this message the site still wants uploaded.
        """
        data = await self._request(
            "PUT", f"{self._guild(guild_id)}/cases/{case_number}/messages/{message_id}", body=message
        )
        return _parse(CaseAttachmentsWanted.model_validate, data)

    async def delete_case_message(self, guild_id: int, case_number: int, message_id: int) -> None:
        """Mark a recorded thread message deleted. Raises NotFoundError if it was never recorded."""
        await self._request("DELETE", f"{self._guild(guild_id)}/cases/{case_number}/messages/{message_id}")

    async def upload_case_message_attachment(  # noqa: PLR0917 - every segment is a distinct path id the route needs
        self,
        guild_id: int,
        case_number: int,
        message_id: int,
        attachment_id: int,
        data: bytes,
        content_type: str | None,
    ) -> None:
        """Store one attachment's bytes once the site has asked for them. Raises NotFoundError if unknown."""
        await self._request(
            "PUT",
            f"{self._guild(guild_id)}/cases/{case_number}/messages/{message_id}/attachments/{attachment_id}",
            content=data,
            content_type=content_type,
        )

    async def save_case_transcript(
        self, guild_id: int, case_number: int, transcript: CaseTranscript
    ) -> CaseAttachmentsWanted:
        """Merge a report or response case's saved transcript. Report/response cases only (400 otherwise).

        Returns every attachment of the case still missing data and within the size cap.
        """
        data = await self._request("PUT", f"{self._guild(guild_id)}/cases/{case_number}/transcript", body=transcript)
        return _parse(CaseAttachmentsWanted.model_validate, data)

    # --- Incidents

    async def create_incident(self, guild_id: int, incident: IncidentCreate) -> IncidentSchema:
        """Group cases into a new incident; the API assigns the incident number. 404 if a case number is unknown."""
        data = await self._request("POST", f"{self._guild(guild_id)}/incidents", body=incident)
        return _parse(IncidentSchema.model_validate, data)

    async def list_incidents(
        self, guild_id: int, *, status: Literal["open", "closed"] | None = None, limit: int = 25, offset: int = 0
    ) -> list[IncidentSchema]:
        """Incidents newest first, optionally only ``open`` or ``closed``."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if status is not None:
            params["status"] = status
        data = await self._request("GET", f"{self._guild(guild_id)}/incidents", params=params)
        return _parse(_INCIDENTS.validate_python, data)

    async def get_incident(self, guild_id: int, incident_number: int) -> IncidentSchema:
        """One incident with every case in it, oldest first. Raises NotFoundError if missing."""
        data = await self._request("GET", f"{self._guild(guild_id)}/incidents/{incident_number}")
        return _parse(IncidentSchema.model_validate, data)

    async def update_incident(self, guild_id: int, incident_number: int, changes: IncidentUpdate) -> IncidentSchema:
        """Edit an incident's title, status or notes. Only set fields go."""
        data = await self._request(
            "PATCH", f"{self._guild(guild_id)}/incidents/{incident_number}", body=changes, exclude_unset=True
        )
        return _parse(IncidentSchema.model_validate, data)

    async def link_incident_case(self, guild_id: int, incident_number: int, case_number: int) -> IncidentSchema:
        """Add a case, and every case linked to it, to an incident; idempotent if it's already in this incident."""
        data = await self._request(
            "POST",
            f"{self._guild(guild_id)}/incidents/{incident_number}/cases",
            body=IncidentCaseLink(case_number=case_number),
        )
        return _parse(IncidentSchema.model_validate, data)

    async def unlink_incident_case(self, guild_id: int, incident_number: int, case_number: int) -> IncidentSchema:
        """Remove just one case from an incident. Raises NotFoundError if it isn't in it."""
        data = await self._request("DELETE", f"{self._guild(guild_id)}/incidents/{incident_number}/cases/{case_number}")
        return _parse(IncidentSchema.model_validate, data)

    async def stale_incident_posts(self, guild_id: int) -> list[IncidentSchema]:
        """Incidents whose ``#moderator-only`` post needs posting or editing."""
        data = await self._request("GET", f"{self._guild(guild_id)}/incidents/stale-posts")
        return _parse(_INCIDENTS.validate_python, data)

    async def ack_incident_post(self, guild_id: int, incident_number: int, ack: IncidentPostAck) -> None:
        """Record where the bot posted or edited an incident's post, and clear its stale flag."""
        await self._request("POST", f"{self._guild(guild_id)}/incidents/{incident_number}/post", body=ack)

    # --- Role menus

    async def create_role_menu(self, guild_id: int, menu: RoleMenuCreate) -> RoleMenuSchema:
        """Create a menu (no message yet; PATCH ``message_id`` after posting)."""
        data = await self._request("POST", f"{self._guild(guild_id)}/role-menus", body=menu)
        return _parse(RoleMenuSchema.model_validate, data)

    async def list_role_menus(self, guild_id: int) -> list[RoleMenuSchema]:
        """All menus in the guild."""
        return _parse(_ROLE_MENUS.validate_python, await self._request("GET", f"{self._guild(guild_id)}/role-menus"))

    async def get_role_menu(self, guild_id: int, menu_id: UUID) -> RoleMenuSchema:
        """One menu with its options."""
        data = await self._request("GET", f"{self._guild(guild_id)}/role-menus/{menu_id}")
        return _parse(RoleMenuSchema.model_validate, data)

    async def update_role_menu(self, guild_id: int, menu_id: UUID, changes: RoleMenuUpdate) -> RoleMenuSchema:
        """Apply only the fields set on ``changes``."""
        data = await self._request(
            "PATCH", f"{self._guild(guild_id)}/role-menus/{menu_id}", body=changes, exclude_unset=True
        )
        return _parse(RoleMenuSchema.model_validate, data)

    async def delete_role_menu(self, guild_id: int, menu_id: UUID) -> None:
        """Delete a menu and its options."""
        await self._request("DELETE", f"{self._guild(guild_id)}/role-menus/{menu_id}")

    async def upsert_role_menu_option(
        self, guild_id: int, menu_id: UUID, role_id: int, option: RoleMenuOptionUpsert
    ) -> RoleMenuSchema:
        """Add or edit the button for ``role_id``; returns the updated menu."""
        data = await self._request(
            "PUT", f"{self._guild(guild_id)}/role-menus/{menu_id}/options/{role_id}", body=option
        )
        return _parse(RoleMenuSchema.model_validate, data)

    async def delete_role_menu_option(self, guild_id: int, menu_id: UUID, role_id: int) -> RoleMenuSchema:
        """Remove the button for ``role_id``; returns the updated menu."""
        data = await self._request("DELETE", f"{self._guild(guild_id)}/role-menus/{menu_id}/options/{role_id}")
        return _parse(RoleMenuSchema.model_validate, data)

    # --- Event sync

    async def get_pending_event_sync(self, guild_id: int) -> DiscordSyncPending:
        """Pushes and deletions the bot should apply to Discord now."""
        data = await self._request("GET", f"{self._guild(guild_id)}/event-sync")
        return _parse(DiscordSyncPending.model_validate, data)

    async def ack_event_push(self, guild_id: int, event_id: UUID, ack: DiscordPushAck) -> None:
        """Confirm ``ack.push_hash`` was applied (or skipped) for ``event_id``."""
        await self._request("POST", f"{self._guild(guild_id)}/event-sync/{event_id}/ack", body=ack)

    async def report_discord_event(self, guild_id: int, state: DiscordEventState) -> None:
        """Report that Discord now holds ``state`` for one event (created, edited, or read off the gateway)."""
        await self._request("POST", f"{self._guild(guild_id)}/event-sync/events", body=state)

    async def report_discord_event_deleted(self, guild_id: int, event_id: int) -> None:
        """Report that ``event_id`` was deleted in Discord."""
        await self._request("DELETE", f"{self._guild(guild_id)}/event-sync/events/{event_id}")

    async def delete_event_sync_tombstone(self, guild_id: int, event_id: int) -> None:
        """Clear the tombstone for ``event_id`` after deleting it in Discord."""
        await self._request("DELETE", f"{self._guild(guild_id)}/event-sync/tombstones/{event_id}")

    async def reconcile_event_sync(self, guild_id: int, reconcile: DiscordEventReconcile) -> None:
        """Report every scheduled event currently in the guild."""
        await self._request("POST", f"{self._guild(guild_id)}/event-sync/reconcile", body=reconcile)

    async def report_event_interest(self, guild_id: int, discord_event_id: int, report: DiscordInterestReport) -> None:
        """Replace the interested-user set for the guild event linked to ``discord_event_id``; no-op if unlinked."""
        await self._request("PUT", f"{self._guild(guild_id)}/event-sync/interest/{discord_event_id}", body=report)

    async def ack_event_activity(self, guild_id: int, ids: list[UUID]) -> None:
        """Confirm these sign-up activity rows were posted in their event's forum thread."""
        await self._request("POST", f"{self._guild(guild_id)}/event-sync/activity/ack", body=ActivityAck(ids=ids))

    async def ack_recruit_shoutouts(self, guild_id: int, ids: list[UUID]) -> None:
        """Confirm these recruit shout-out rows were posted (or undeliverable) in their drive's forum thread."""
        await self._request(
            "POST", f"{self._guild(guild_id)}/event-sync/recruit-shoutouts/ack", body=RecruitShoutoutAck(ids=ids)
        )

    async def get_event_signup_by_discord(self, guild_id: int, event_id: UUID, discord_id: int) -> SignupByDiscord:
        """A member's current signup for ``event_id`` plus their most recent character/class/role, by Discord id.

        Raises ``NotFoundError`` if ``discord_id`` has never signed in on the site, or ``event_id`` doesn't exist.
        """
        data = await self._request("GET", f"{self._guild(guild_id)}/events/{event_id}/signups/by-discord/{discord_id}")
        return _parse(SignupByDiscord.model_validate, data)

    async def upsert_event_signup_by_discord(
        self, guild_id: int, event_id: UUID, discord_id: int, data: SignupUpsert
    ) -> Signup:
        """Create or replace a member's signup for ``event_id``, by Discord id (Discord's sign-up buttons).

        Raises ``NotFoundError`` if ``discord_id`` has never signed in. The caller is responsible for handling a
        409 (event not scheduled) or 400 (role kind missing character/class/role) ``APIError``.
        """
        response = await self._request(
            "PUT", f"{self._guild(guild_id)}/events/{event_id}/signups/by-discord/{discord_id}", body=data
        )
        return _parse(Signup.model_validate, response)

    async def list_upcoming_events(self) -> list[EventSummary]:
        """Upcoming guild events, soonest first (the public ``/api/events`` list; also materializes repeats)."""
        data = await self._request("GET", "/api/events", params={"when": "upcoming"})
        return _parse(_EVENTS.validate_python, data)

    async def get_event(self, event_id: UUID) -> EventSummary:
        """One event's headline fields (kind, title, ...), via the public ``/api/events/{id}`` GET.

        Raises ``NotFoundError`` if ``event_id`` is unknown. The response is actually ``EventDetail`` (a superset
        of ``EventSummary``, e.g. with the roster); validating as ``EventSummary`` keeps callers that only need the
        headline fields decoupled from that extra shape.
        """
        data = await self._request("GET", f"/api/events/{event_id}")
        return _parse(EventSummary.model_validate, data)

    async def get_recruiting(self) -> Recruiting:
        """What roles and classes the guild is recruiting for (the public ``/api/recruiting`` GET)."""
        data = await self._request("GET", "/api/recruiting")
        return _parse(Recruiting.model_validate, data)

    async def list_addons(self) -> list[AddonSchema]:
        """Every recommended addon, by name (the public ``/api/addons`` GET)."""
        data = await self._request("GET", "/api/addons")
        return _parse(_ADDONS.validate_python, data)

    async def list_weekly_board_events(self, guild_id: int, start: datetime, end: datetime) -> list[WeeklyBoardEvent]:
        """Scheduled events starting in ``[start, end)``, soonest first, with their forum thread id and sign-ups."""
        data = await self._request(
            "GET",
            f"{self._guild(guild_id)}/weekly-board/events",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        return _parse(_WEEKLY_BOARD_EVENTS.validate_python, data)

    async def set_weekly_board_message(self, guild_id: int, event_id: UUID, message: WeeklyBoardMessage) -> None:
        """Record ``message`` as ``event_id``'s weekly-board card, so the event sync keeps its sign-ups current."""
        await self._request("PUT", f"{self._guild(guild_id)}/weekly-board/events/{event_id}/message", body=message)

    # --- Live status

    async def report_discord_live(self, guild_id: int, report: DiscordLiveReport) -> None:
        """Push the current voice/presence snapshot for ``guild_id``."""
        await self._request("PUT", f"{self._guild(guild_id)}/live", body=report)

    async def put_guild_roles(self, guild_id: int, roles: list[GuildRoleIn]) -> None:
        """Replace ``guild_id``'s full role set (excluding ``@everyone``, dropped by the caller)."""
        await self._request("PUT", f"{self._guild(guild_id)}/roles", body=GuildRolesReplace(roles=roles))

    # --- Attendance

    async def report_voice_presence(self, guild_id: int, report: VoicePresenceReport) -> None:
        """Push cumulative voice minutes per member for one event so far.

        Idempotent: the API keeps ``max(stored, reported)`` per member, so a repeated or restart-reset push never
        lowers the stored total.
        """
        await self._request("PUT", f"{self._guild(guild_id)}/attendance/voice", body=report)

    async def get_voice_presence(self, guild_id: int, event_id: UUID) -> VoicePresenceReport:
        """Currently stored cumulative voice minutes per member for ``event_id``, to resume tracking after a restart."""
        data = await self._request("GET", f"{self._guild(guild_id)}/attendance/voice/{event_id}")
        return _parse(VoicePresenceReport.model_validate, data)

    async def put_member_profiles(
        self, guild_id: int, profiles: list[MemberProfileIn], departed_ids: list[int]
    ) -> None:
        """Push linked members' current Discord profiles and report linked members who've left."""
        await self._request(
            "PUT",
            f"{self._guild(guild_id)}/member-profiles",
            body=MemberProfilesReplace(profiles=profiles, departed_ids=departed_ids),
        )

    # --- Signup notices

    async def list_signup_notices(self, guild_id: int) -> SignupNoticesPage:
        """Members needing a new notice posted, and posted notices whose message is now stale."""
        data = await self._request("GET", f"{self._guild(guild_id)}/signup-notices")
        return _parse(SignupNoticesPage.model_validate, data)

    async def ack_signup_notice(self, guild_id: int, member_id: int, ack: SignupNoticeAck) -> None:
        """Confirm the bot's message for ``member_id`` now reflects their current roster state."""
        await self._request("POST", f"{self._guild(guild_id)}/signup-notices/{member_id}/ack", body=ack)

    async def confirm_roster_from_notice(
        self, guild_id: int, member_id: int, request: ConfirmByDiscordRequest
    ) -> MemberListing:
        """Confirm site member ``member_id`` on the roster, with the acting GM identified by Discord id."""
        data = await self._request(
            "PUT", f"{self._guild(guild_id)}/signup-notices/{member_id}/roster-confirmation", body=request
        )
        return _parse(MemberListing.model_validate, data)

    async def unconfirm_roster_from_notice(
        self, guild_id: int, member_id: int, request: ConfirmByDiscordRequest
    ) -> MemberListing:
        """Clear site member ``member_id``'s roster confirmation, with the acting GM identified by Discord id."""
        data = await self._request(
            "DELETE", f"{self._guild(guild_id)}/signup-notices/{member_id}/roster-confirmation", body=request
        )
        return _parse(MemberListing.model_validate, data)

    # --- Role resets

    async def list_role_resets(self, guild_id: int) -> list[RoleResetCandidate]:
        """Pending Discord role resets owed after a site account deletion, oldest first, capped at 50."""
        data = await self._request("GET", f"{self._guild(guild_id)}/role-resets")
        return _parse(_ROLE_RESETS.validate_python, data)

    async def ack_role_reset(self, guild_id: int, reset_id: UUID) -> None:
        """Confirm the bot stripped this member's roles (or found them no longer in the guild)."""
        await self._request("POST", f"{self._guild(guild_id)}/role-resets/{reset_id}/ack")

    # --- Badges

    async def sync_badges(self, guild_id: int) -> BadgeSyncReport:
        """Recompute every member's badges, award newly earned ones, and report role state + new announcements."""
        data = await self._request("GET", f"{self._guild(guild_id)}/badges/sync")
        return _parse(BadgeSyncReport.model_validate, data)

    async def ack_badge(self, guild_id: int, ack: BadgeAck) -> None:
        """Confirm one member's badge announcement posted, so ``sync_badges`` stops reporting it as pending."""
        await self._request("POST", f"{self._guild(guild_id)}/badges/ack", body=ack)

    # --- Characters

    async def search_characters(self, query: str | None = None) -> list[CharacterSummary]:
        """The guild roster (``query=None``), or up to 25 stored characters matching ``query``, roster first.

        ``query`` needs 2+ characters (the public ``/api/characters/`` GET's ``q``).
        """
        params: dict[str, Any] = {}
        if query is not None:
            params["q"] = query
        data = await self._request("GET", "/api/characters/", params=params)
        return _parse(_CHARACTER_SUMMARIES.validate_python, data)

    async def get_character(self, slug: str) -> CharacterPage:
        """One character by its ``name-surname`` slug (the public ``/api/characters/{slug}`` GET).

        Raises ``NotFoundError`` if Battle.net has no such character, or ``APIError`` (status 503) if Battle.net
        didn't answer and the character was never stored.
        """
        data = await self._request("GET", f"/api/characters/{slug}")
        return _parse(CharacterPage.model_validate, data)

    async def sync_roster(self, guild_id: int) -> RosterSyncReport:
        """Reconcile the website's character roster with the guild's current Discord/addon data.

        Refreshes up to 8 stale Battle.net profiles per call; safe to call repeatedly. Raises ``NotFoundError`` for
        a non-site ``guild_id``, or ``APIError`` (status 503) if Battle.net is unconfigured or down.
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/characters/sync")
        return _parse(RosterSyncReport.model_validate, data)

    async def get_crafters(
        self, guild_id: int, *, q: str | None = None, profession: str | None = None
    ) -> GuildCrafters:
        """Characters that know a recipe matching ``q`` (recipe or profession substring) / ``profession``.

        Same semantics as the member route (``GET /api/guild/crafters``), but keyed by ``guild_id`` for the bot.
        Raises ``NotFoundError`` for a non-site ``guild_id``, or if the site hasn't deployed this route yet.
        """
        params: dict[str, Any] = {}
        if q is not None:
            params["q"] = q
        if profession is not None:
            params["profession"] = profession
        data = await self._request("GET", f"{self._guild(guild_id)}/crafters", params=params)
        return _parse(GuildCrafters.model_validate, data)

    # --- Character milestones

    async def list_pending_milestones(self, guild_id: int) -> list[CharacterMilestone]:
        """Level 40/60 milestones not yet posted to Discord, oldest first.

        Raises ``NotFoundError`` for a non-site ``guild_id``.
        """
        data = await self._request("GET", f"{self._guild(guild_id)}/characters/milestones/pending")
        return _parse(_PENDING_MILESTONES.validate_python, data)

    async def mark_milestone_posted(self, guild_id: int, milestone_id: UUID, message_id: int | None) -> None:
        """Record that ``milestone_id`` posted to Discord as ``message_id``.

        Raises ``NotFoundError`` for an unknown milestone or a non-site ``guild_id``.
        """
        await self._request(
            "POST",
            f"{self._guild(guild_id)}/characters/milestones/{milestone_id}/posted",
            body=MilestonePosted(discord_message_id=message_id),
        )

    # --- Guild hub announcements

    async def list_pending_announcements(self, guild_id: int) -> list[PendingAnnouncement]:
        """Discord-queued announcements not yet posted, oldest first."""
        data = await self._request("GET", f"{self._guild(guild_id)}/announcements/pending")
        return _parse(PendingAnnouncementsPage.model_validate, data).items

    async def mark_announcement_posted(self, guild_id: int, announcement_id: UUID, message_id: int) -> None:
        """Record that ``announcement_id`` posted to Discord as ``message_id``."""
        await self._request(
            "POST",
            f"{self._guild(guild_id)}/announcements/{announcement_id}/posted",
            body=AnnouncementPosted(message_id=message_id),
        )

    # --- Group voice (LFG)

    async def create_group(self, guild_id: int, create: GroupSessionCreate) -> GroupSessionSchema:
        """Record a group channel the bot just created. Raises ``APIError`` (409) if the channel already has one."""
        data = await self._request("POST", f"{self._guild(guild_id)}/groups", body=create)
        return _parse(GroupSessionSchema.model_validate, data)

    async def list_open_groups(self, guild_id: int) -> list[GroupSessionSchema]:
        """Every group session with no ``ended_at`` yet, oldest first, so a restarted bot can resume counters."""
        data = await self._request("GET", f"{self._guild(guild_id)}/groups/open")
        return _parse(_GROUP_SESSIONS.validate_python, data)

    async def get_group(self, guild_id: int, session_id: UUID) -> GroupSessionSchema:
        """One group session. Raises ``NotFoundError`` if unknown."""
        data = await self._request("GET", f"{self._guild(guild_id)}/groups/{session_id}")
        return _parse(GroupSessionSchema.model_validate, data)

    async def update_group(self, guild_id: int, session_id: UUID, changes: GroupSessionUpdate) -> GroupSessionSchema:
        """Apply only the fields set on ``changes``; ``channel_name=None`` is ignored, never clears it."""
        data = await self._request(
            "PATCH", f"{self._guild(guild_id)}/groups/{session_id}", body=changes, exclude_unset=True
        )
        return _parse(GroupSessionSchema.model_validate, data)

    async def report_group_presence(self, guild_id: int, session_id: UUID, report: GroupPresenceReport) -> None:
        """Push cumulative per-member and per-pair minutes so far; the API keeps ``max(stored, reported)``."""
        await self._request("PUT", f"{self._guild(guild_id)}/groups/{session_id}/presence", body=report)

    async def close_group(self, guild_id: int, session_id: UUID, close: GroupSessionClose) -> None:
        """End a group session with final presence and transcript. Idempotent: closing twice merges presence only."""
        await self._request("POST", f"{self._guild(guild_id)}/groups/{session_id}/close", body=close)

    async def purge_group_transcripts(self, guild_id: int) -> GroupTranscriptPurge:
        """Delete transcripts of sessions ended more than the retention window ago. Called once a day."""
        data = await self._request("POST", f"{self._guild(guild_id)}/groups/purge")
        return _parse(GroupTranscriptPurge.model_validate, data)

    # --- Soft reserves Discord groups

    async def list_softres_discord_requests(self, guild_id: int) -> list[SoftresDiscordRequest]:
        """Sheets whose manager requested a one-click Discord PUG group, awaiting an ack, oldest first.

        Raises ``NotFoundError`` for any guild that isn't the SideQuest server.
        """
        data = await self._request("GET", f"{self._guild(guild_id)}/softres/discord-requests")
        return _parse(_SOFTRES_DISCORD_REQUESTS.validate_python, data)

    async def ack_softres_discord_request(self, guild_id: int, code: str, ack: SoftresDiscordAck) -> None:
        """Record the bot's PUG group creation result for a sheet's Discord request.

        Raises ``NotFoundError`` (unknown code) or ``APIError`` (409, already acked).
        """
        await self._request("POST", f"{self._guild(guild_id)}/softres/discord-requests/{code}", body=ack)

    async def get_softres_discord_group(self, guild_id: int, channel_id: int) -> SoftresDiscordGroup:
        """A sheet-opened PUG group's listen-in speaker list and sheet link, by its voice channel.

        Raises ``NotFoundError`` when no sheet's Discord channel is ``channel_id``.
        """
        data = await self._request("GET", f"{self._guild(guild_id)}/softres/discord-groups/{channel_id}")
        return _parse(SoftresDiscordGroup.model_validate, data)

    async def create_softres_sheet_from_discord(
        self, guild_id: int, sheet: SoftresSheetFromDiscord
    ) -> SoftresDiscordSheetCreated:
        """Start a soft-reserve sheet for an already-open PUG raid group, linked ready like a site-requested one.

        Raises ``APIError`` (400 unknown raid, 403 creator isn't a guild member, 409 ``already_linked`` if the
        channel already has a non-ended linked sheet).
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/softres/sheets", body=sheet)
        return _parse(SoftresDiscordSheetCreated.model_validate, data)

    # --- Raid signups, in any server. Every route but ``report_server`` sits under the site's own guild.

    async def report_server(self, guild_id: int, report: DiscordServerReport) -> DiscordServerSettings:
        """Tell the site what ``guild_id`` looks like; returns what its admins allow."""
        data = await self._request("PUT", f"{self._guild(guild_id)}/server", body=report)
        return _parse(DiscordServerSettings.model_validate, data)

    async def list_pending_signups(self, site_guild_id: int) -> list[RaidSignupPost]:
        """Signups, in any server, whose post is missing or out of date."""
        data = await self._request("GET", f"{self._guild(site_guild_id)}/raid-signups/pending")
        return _parse(_SIGNUP_POSTS.validate_python, data)

    async def take_signup_pings(self, site_guild_id: int) -> list[RaidSignupPing]:
        """Reminders and bench moves to ping people about. The site hands each over once, so send them all."""
        data = await self._request("POST", f"{self._guild(site_guild_id)}/raid-signups/due")
        return _parse(_SIGNUP_PINGS.validate_python, data)

    async def get_signup(self, site_guild_id: int, signup_id: UUID) -> RaidSignupPost:
        """One signup."""
        data = await self._request("GET", f"{self._guild(site_guild_id)}/raid-signups/{signup_id}")
        return _parse(RaidSignupPost.model_validate, data)

    async def set_signup_posted(self, site_guild_id: int, signup_id: UUID, posted: RaidSignupPosted) -> None:
        """Record which version the Discord message shows, or why there's none."""
        await self._request("POST", f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/posted", body=posted)

    async def put_signup_answer(
        self, site_guild_id: int, signup_id: UUID, discord_id: int, answer: RaidSignupAnswer
    ) -> RaidSignupAnswered:
        """Record someone's answer. ``APIError`` 409 says why they can't sign up."""
        path = f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/answers/{discord_id}"
        return _parse(RaidSignupAnswered.model_validate, await self._request("PUT", path, body=answer))

    async def delete_signup_answer(self, site_guild_id: int, signup_id: UUID, discord_id: int) -> RaidSignupPost:
        """Take someone off a signup."""
        path = f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/answers/{discord_id}"
        return _parse(RaidSignupPost.model_validate, await self._request("DELETE", path))

    async def update_signup_as(
        self, site_guild_id: int, signup_id: UUID, discord_id: int, changes: RaidSignupUpdate
    ) -> RaidSignupPost:
        """Change a signup for whoever pressed the button. ``APIError`` 403 unless they run it."""
        path = f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/as/{discord_id}"
        data = await self._request("PATCH", path, body=changes, exclude_unset=True)
        return _parse(RaidSignupPost.model_validate, data)

    async def move_signup_person_as(
        self, site_guild_id: int, signup_id: UUID, person_id: UUID, discord_id: int, move: RaidSignupMove
    ) -> RaidSignupPost:
        """Move someone on or off the bench for whoever asked. ``APIError`` 403 unless they run the signup."""
        path = f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/people/{person_id}/as/{discord_id}"
        return _parse(RaidSignupPost.model_validate, await self._request("PATCH", path, body=move))

    async def set_signup_assistants_as(
        self, site_guild_id: int, signup_id: UUID, discord_id: int, assistants: RaidSignupAssistants
    ) -> RaidSignupPost:
        """Make exactly these people the assistants. ``APIError`` 403 unless ``discord_id`` runs the signup."""
        path = f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/assistants/as/{discord_id}"
        return _parse(RaidSignupPost.model_validate, await self._request("PUT", path, body=assistants))

    async def list_signup_pulls(self, site_guild_id: int) -> list[SignupPull]:
        """Finished pull reviews to post in signups' servers."""
        data = await self._request("GET", f"{self._guild(site_guild_id)}/raid-signups/pulls")
        return _parse(_SIGNUP_PULLS.validate_python, data)

    async def set_signup_pull_posted(self, site_guild_id: int, signup_id: UUID, pull_id: str) -> None:
        """Never offer this pull for this signup again."""
        await self._request("POST", f"{self._guild(site_guild_id)}/raid-signups/{signup_id}/pulls/{pull_id}")

    # --- Items

    async def search_items(
        self, query: str, *, page: int = 1, qualities: Sequence[str] = (), slot: str | None = None
    ) -> ItemSearchPage:
        """Items with a whole word of ``query`` in their name (the public ``/api/items`` GET).

        Battle.net matches English word stems (``bless`` finds Blessed, ``thund`` finds nothing); search on submit,
        never as-you-type. 503 if Battle.net isn't configured or didn't answer.
        """
        params: dict[str, Any] = {"q": query, "page": page}
        if qualities:
            params["quality"] = list(qualities)
        if slot is not None:
            params["slot"] = slot
        data = await self._request("GET", "/api/items", params=params)
        return _parse(ItemSearchPage.model_validate, data)

    async def get_item(self, item_id: int) -> Item:
        """One item with its tooltip (the public ``/api/items/{id}`` GET).

        Raises ``NotFoundError`` for an unknown item, or ``APIError`` (status 503) if Battle.net isn't configured
        or didn't answer.
        """
        data = await self._request("GET", f"/api/items/{item_id}")
        return _parse(Item.model_validate, data)

    # --- Achievements

    async def list_achievement_categories(self) -> list[AchievementCategoryTree]:
        """Every root achievement category with its subcategories (the public ``/api/achievements/categories`` GET).

        503 if Battle.net isn't configured or didn't answer.
        """
        data = await self._request("GET", "/api/achievements/categories")
        return _parse(_ACHIEVEMENT_CATEGORIES.validate_python, data)

    async def get_achievement_category(self, category_id: int) -> AchievementCategorySchema:
        """One achievement category and its achievements (the public ``/api/achievements/categories/{id}`` GET).

        Raises ``NotFoundError`` for an unknown category, or ``APIError`` (status 503) if Battle.net isn't
        configured or didn't answer.
        """
        data = await self._request("GET", f"/api/achievements/categories/{category_id}")
        return _parse(AchievementCategorySchema.model_validate, data)

    async def get_achievement(self, achievement_id: int) -> AchievementSchema:
        """One achievement by its game ID (the public ``/api/achievements/{id}`` GET).

        Raises ``NotFoundError`` for an unknown achievement, or ``APIError`` (status 503) if Battle.net isn't
        configured or didn't answer.
        """
        data = await self._request("GET", f"/api/achievements/{achievement_id}")
        return _parse(AchievementSchema.model_validate, data)

    # --- Quests

    async def search_quests(self, query: str, *, limit: int = 10) -> list[QuestSearchResult]:
        """Quests with ``query`` in their title, case-insensitive, best matches first (public ``/api/quests/search``).

        503 if Battle.net isn't configured or didn't answer.
        """
        data = await self._request("GET", "/api/quests/search", params={"q": query, "limit": limit})
        return _parse(_QUEST_SEARCH_RESULTS.validate_python, data)

    async def get_quest(self, quest_id: int) -> QuestSchema:
        """One quest by its game ID (the public ``/api/quests/{id}`` GET).

        Raises ``NotFoundError`` for an unknown quest, or ``APIError`` (status 503) if Battle.net isn't configured
        or didn't answer.
        """
        data = await self._request("GET", f"/api/quests/{quest_id}")
        return _parse(QuestSchema.model_validate, data)

    # --- Beasts

    async def search_beasts(
        self, query: str | None = None, *, family_id: int | None = None, limit: int | None = None
    ) -> list[BeastSchema]:
        """Tameable beasts matching ``query`` (a substring, prefix match sorting first), sorted by name.

        The public ``/api/beasts`` GET. The first call per API process builds the whole catalog from Battle.net
        media lookups and can take 10-20 seconds; callers on a tight budget (autocomplete) should apply their own
        timeout. 503 if Battle.net isn't configured or didn't answer.
        """
        params: dict[str, Any] = {}
        if query is not None:
            params["q"] = query
        if family_id is not None:
            params["family_id"] = family_id
        if limit is not None:
            params["limit"] = limit
        data = await self._request("GET", "/api/beasts", params=params)
        return _parse(_BEASTS.validate_python, data)

    async def get_beast(self, creature_id: int) -> BeastSchema:
        """One tameable beast by its Battle.net creature id (the public ``/api/beasts/{id}`` GET).

        Raises ``NotFoundError`` if that creature isn't a tameable beast, or ``APIError`` (status 503) if
        Battle.net isn't configured or didn't answer.
        """
        data = await self._request("GET", f"/api/beasts/{creature_id}")
        return _parse(BeastSchema.model_validate, data)

    async def list_beast_families(self) -> list[BeastFamilySchema]:
        """Every beast family among tameable beasts, with its count, sorted by name (public ``/api/beasts/families``).

        503 if Battle.net isn't configured or didn't answer.
        """
        data = await self._request("GET", "/api/beasts/families")
        return _parse(_BEAST_FAMILIES.validate_python, data)

    # --- Recipes

    async def get_recipe(self, recipe_id: int) -> RecipeDetail:
        """One recipe by its Battle.net game ID: what it makes, its reagents, and guild crafters.

        The public ``/api/recipes/{id}`` GET. Raises ``NotFoundError`` for an unknown recipe, or ``APIError``
        (status 503) if Battle.net isn't configured or didn't answer.
        """
        data = await self._request("GET", f"/api/recipes/{recipe_id}")
        return _parse(RecipeDetail.model_validate, data)

    # --- Auctions

    async def get_item_price(self, item_id: int) -> ItemAuctionPrice:
        """``item_id``'s current lowest price across the faction's houses, plus a 14-day trend (public).

        Always 200, even for an unknown or unlisted item (``unit_price`` is ``None``, ``houses``/``trend`` empty).
        """
        data = await self._request("GET", f"/api/auctions/prices/{item_id}")
        return _parse(ItemAuctionPrice.model_validate, data)

    async def sync_auctions(self, guild_id: int) -> AuctionSyncReport:
        """Fetch the faction's auction houses, rebuild prices, update history, and queue new alerts.

        Raises ``NotFoundError`` for a non-site ``guild_id``, or ``APIError`` (status 503) if Battle.net didn't
        answer.
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/auctions/sync")
        return _parse(AuctionSyncReport.model_validate, data)

    async def pending_auction_alerts(self, guild_id: int) -> list[AuctionAlertSchema]:
        """Queued price alerts not yet sent, oldest first. Raises ``NotFoundError`` for a non-site ``guild_id``."""
        data = await self._request("GET", f"{self._guild(guild_id)}/auctions/alerts/pending")
        return _parse(_AUCTION_ALERTS.validate_python, data)

    async def ack_auction_alert(self, guild_id: int, alert_id: UUID) -> None:
        """Confirm ``alert_id`` was sent (or couldn't be), so ``pending_auction_alerts`` stops reporting it."""
        await self._request("POST", f"{self._guild(guild_id)}/auctions/alerts/{alert_id}/sent")

    async def list_auction_watches(self, guild_id: int, user_id: int) -> list[AuctionWatch]:
        """``user_id``'s price watches. Raises ``NotFoundError`` if their Discord account isn't linked."""
        data = await self._request("GET", f"{self._guild(guild_id)}/members/{user_id}/auction-watches")
        return _parse(_AUCTION_WATCHES.validate_python, data)

    async def upsert_auction_watch(self, guild_id: int, user_id: int, watch: AuctionWatchCreate) -> AuctionWatch:
        """Add or replace ``user_id``'s watch on ``watch.item_id``.

        Raises ``NotFoundError`` if their Discord account isn't linked, or ``APIError`` (status 409) at
        :data:`MAX_AUCTION_WATCHES` new watches.
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/members/{user_id}/auction-watches", body=watch)
        return _parse(AuctionWatch.model_validate, data)

    async def delete_auction_watch(self, guild_id: int, user_id: int, item_id: int) -> None:
        """Remove ``user_id``'s watch on ``item_id``.

        Raises ``NotFoundError`` if their Discord account isn't linked, or if they have no watch on that item.
        """
        await self._request("DELETE", f"{self._guild(guild_id)}/members/{user_id}/auction-watches/{item_id}")

    # --- Sim jobs

    async def search_sim_items(self, guild_id: int, query: str) -> list[SimResultItem]:
        """Search the simulator's own item catalog, which can differ from Battle.net's."""
        data = await self._request("GET", f"{self._guild(guild_id)}/sims/items", params={"q": query})
        return _parse(_SIM_ITEMS.validate_python, data)

    async def create_sim_job(self, guild_id: int, request: SimRequest) -> SimJob:
        """Queue a gear-swap sim (``POST .../sims``); 202 while it's queued.

        Raises ``APIError`` (400) for an unresolvable character/item/spec, or (429) past
        :data:`MAX_QUEUED_SIMS_PER_MEMBER` queued/running jobs for ``request.requested_by``.
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/sims", body=request)
        return _parse(SimJob.model_validate, data)

    async def get_sim_job(self, guild_id: int, job_id: UUID) -> SimJob:
        """Poll one sim job's current status/result. Raises ``NotFoundError`` for an unknown job."""
        data = await self._request("GET", f"{self._guild(guild_id)}/sims/{job_id}")
        return _parse(SimJob.model_validate, data)

    # --- Market report

    async def get_market_report(self, guild_id: int, *, kind: MarketReportKind = "daily") -> MarketReport | None:
        """The guild's current ``kind`` market report, or ``None`` before the first auction house feed (404)."""
        try:
            data = await self._request("GET", f"{self._guild(guild_id)}/market-report", params={"kind": kind})
        except NotFoundError:
            return None
        return _parse(MarketReport.model_validate, data)

    # --- Pull reviews

    async def list_pending_pulls(self, guild_id: int) -> list[PendingPull]:
        """Pulls awaiting a Discord post or an AI review, oldest first (max 10).

        Raises ``NotFoundError`` for a guild whose site hasn't deployed the route yet.
        """
        data = await self._request("GET", f"{self._guild(guild_id)}/pulls/pending")
        return _parse(_PENDING_PULLS.validate_python, data)

    async def set_pull_discord(self, guild_id: int, pull_id: str, link: PullDiscordLink) -> None:
        """Record the stats embed's message/channel for a pull, so it's only posted once."""
        await self._request("PUT", f"{self._guild(guild_id)}/pulls/{pull_id}/discord", body=link)

    async def set_pull_review(self, guild_id: int, pull_id: str, review: PullReview) -> None:
        """Save the AI review (or its ``skipped``/``failed`` status) for a pull."""
        await self._request("PUT", f"{self._guild(guild_id)}/pulls/{pull_id}/review", body=review)

    async def get_pull_channel(self, guild_id: int) -> PullChannelConfig:
        """The guild's configured pull-review channel, or ``channel_id=None`` if unset."""
        data = await self._request("GET", f"{self._guild(guild_id)}/pulls/channel")
        return _parse(PullChannelConfig.model_validate, data)

    async def set_pull_channel(self, guild_id: int, channel_id: int | None) -> None:
        """Set (or clear) the guild's pull-review channel."""
        body = PullChannelConfig(channel_id=str(channel_id) if channel_id is not None else None)
        await self._request("PUT", f"{self._guild(guild_id)}/pulls/channel", body=body)

    # --- Weekly Herald

    async def post_weekly_changes(self, guild_id: int, changes: Sequence[WeeklyChangeIn]) -> None:
        """Append durable change lines for the week's digest, ``WEEKLY_CHANGES_BATCH`` at a time."""
        path = f"{self._guild(guild_id)}/weekly/changes"
        for batch in itertools.batched(changes, WEEKLY_CHANGES_BATCH, strict=False):
            await self._request("POST", path, body=WeeklyChangesRequest(changes=list(batch)))

    async def dispatch_weekly(self, guild_id: int) -> WeeklyDispatch:
        """What's newly due to post for ``guild_id`` (an issue, a preview, cosmetic-role rewards), if anything.

        The API decides what's due and restricts this to the one configured guild; the bot just posts it.
        """
        data = await self._request("POST", f"{self._guild(guild_id)}/weekly/dispatch")
        return _parse(WeeklyDispatch.model_validate, data)

    async def ack_weekly(self, guild_id: int, week: str, *, preview: bool, message_id: int, revision: int = 1) -> None:
        """Confirm ``week``'s issue (or preview) posted as ``message_id``, so it's no longer offered to dispatch."""
        body = WeeklyAck(week=week, preview=preview, message_id=str(message_id), revision=revision)
        await self._request("POST", f"{self._guild(guild_id)}/weekly/ack", body=body)
