"""WoW: Forever's dungeons and raids, as group owners pick them for their voice channel's status.

Dungeons are split at level 37 because a Discord select holds at most 25 options; each list stays in level order.
New instances go here by hand when Blizzard adds them.
"""

import re
from typing import Final

DUNGEONS_LOW: Final = (
    "Ragefire Chasm",
    "Hall of Thanes",
    "Ruins of Lordaeron",
    "The Deadmines",
    "Wailing Caverns",
    "Shadowfang Keep",
    "Blackfathom Deeps",
    "Excavation Site: Wetlands",
    "The Stockade",
    "City of Dalaran",
    "Gnomeregan",
    "Razorfen Kraul",
    "Scarlet Monastery: Graveyard",
    "Scarlet Monastery: Library",
    "Scarlet Monastery: Armory",
    "Scarlet Monastery: Cathedral",
    "The Drowned City",
)
"""Dungeons for levels 13 to 40."""

DUNGEONS_HIGH: Final = (
    "Uldaman",
    "Razorfen Downs",
    "Zul'Farrak",
    "Krol'dok Stronghold",
    "Maraudon",
    "Alcaz Prison",
    "Sunken Temple",
    "Blackrock Depths",
    "Blackmaw Hold",
    "Lower Blackrock Spire",
    "Upper Blackrock Spire",
    "Shaper's Terrace",
    "Dire Maul: East",
    "Dire Maul: West",
    "Dire Maul: North",
    "Stratholme",
    "Scholomance",
)
"""Dungeons for levels 37 to 60."""

RAIDS: Final = ("Hyjal Summit", "Barrow Deeps", "Onyxia's Lair")

_GUIDE_SLUGS: Final[dict[str, str]] = {
    "Ragefire Chasm": "ragefire-chasm",
    "Hall of Thanes": "hall-of-thanes",
    "Ruins of Lordaeron": "ruins-of-lordaeron",
    "The Deadmines": "deadmines",
    "Wailing Caverns": "wailing-caverns",
    "Shadowfang Keep": "shadowfang-keep",
    "Blackfathom Deeps": "blackfathom-deeps",
    "Excavation Site: Wetlands": "excavation-site-wetlands",
    "The Stockade": "stockade",
    "City of Dalaran": "city-of-dalaran",
    "Gnomeregan": "gnomeregan",
    "Razorfen Kraul": "razorfen-kraul",
    "Scarlet Monastery: Graveyard": "scarlet-monastery-graveyard",
    "Scarlet Monastery: Library": "scarlet-monastery-library",
    "Scarlet Monastery: Armory": "scarlet-monastery-armory",
    "Scarlet Monastery: Cathedral": "scarlet-monastery-cathedral",
    "The Drowned City": "drowned-city",
    "Uldaman": "uldaman",
    "Razorfen Downs": "razorfen-downs",
    "Zul'Farrak": "zul-farrak",
    "Krol'dok Stronghold": "kroldok-stronghold",
    "Maraudon": "maraudon",
    "Alcaz Prison": "alcaz-prison",
    "Sunken Temple": "sunken-temple",
    "Blackrock Depths": "blackrock-depths",
    "Blackmaw Hold": "blackmaw-hold",
    "Lower Blackrock Spire": "lower-blackrock-spire",
    "Upper Blackrock Spire": "upper-blackrock-spire",
    "Shaper's Terrace": "shapers-terrace",
    "Dire Maul: East": "dire-maul-east",
    "Dire Maul: West": "dire-maul-west",
    "Dire Maul: North": "dire-maul-north",
    "Stratholme": "stratholme",
    "Scholomance": "scholomance",
}
"""Each dungeon's guide page slug on sidequest-guild.com (the site's src/data/dungeons/<slug>.json)."""

GUIDE_URLS: Final[dict[str, str]] = {
    name: f"https://sidequest-guild.com/dungeons/{slug}/" for name, slug in _GUIDE_SLUGS.items()
}
"""Guild guide links on sidequest-guild.com, by the same names as ``DUNGEONS_LOW``/``DUNGEONS_HIGH``/``RAIDS``."""

_APOSTROPHE_RE: Final = re.compile("[\u2018\u2019\u02bc]")
_SEPARATOR_RE: Final = re.compile(r"[:\-]")
_WHITESPACE_RE: Final = re.compile(r"\s+")


def _normalize(name: str) -> str:
    """``name`` folded for matching: straight apostrophes, ``:``/``-`` as spaces, no leading "The", casefolded."""
    text = _WHITESPACE_RE.sub(" ", _SEPARATOR_RE.sub(" ", _APOSTROPHE_RE.sub("'", name)).strip()).casefold()
    return text.removeprefix("the ")


GENERAL_CHANGES: Final = "General changes"
INSTANCE_NAMES: Final = (*DUNGEONS_LOW, *DUNGEONS_HIGH, *RAIDS, GENERAL_CHANGES)
_DIRECT: Final[dict[str, tuple[str, ...]]] = {_normalize(name): (name,) for name in INSTANCE_NAMES}
"""Every instance post name, normalized, mapped to itself: covers an exact name with any spelling of its
separator ("Dire Maul: East"/"Dire Maul - East"/"Dire Maul East"), a leading "The", or a curly apostrophe."""

_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "dire maul": ("Dire Maul: East", "Dire Maul: West", "Dire Maul: North"),
    "dire maul tribute": ("Dire Maul: North",),
    "mauraudon": ("Maraudon",),
    "ubrs": ("Upper Blackrock Spire",),
    "lbrs": ("Lower Blackrock Spire",),
    "brd": ("Blackrock Depths",),
    "scarlet monastery": (
        "Scarlet Monastery: Graveyard",
        "Scarlet Monastery: Library",
        "Scarlet Monastery: Armory",
        "Scarlet Monastery: Cathedral",
    ),
    "blackrock spire": ("Lower Blackrock Spire", "Upper Blackrock Spire"),
    "temple of atal'hakkar": ("Sunken Temple",),
    "onyxia": ("Onyxia's Lair",),
    "stormwind stockade": ("The Stockade",),
}
"""Hotfix-post bullet names that don't match an instance post name once normalized: a whole wing-less instance
fanning out to every wing, or another name Blizzard's patch notes use for one. Unlisted names resolve directly.
"""


def resolve_instances(name: str) -> tuple[str, ...]:
    """The instance post names a hotfix-post bullet called ``name`` covers; empty if it doesn't name an instance."""
    key = _normalize(name)
    return _ALIASES.get(key) or _DIRECT.get(key, ())


# Prefer the full wing name over a shorter alias inside it, e.g. Upper Blackrock Spire.
_MENTION: Final = re.compile(
    r"\b(?:" + "|".join(map(re.escape, sorted(_DIRECT | _ALIASES, key=len, reverse=True))) + r")\b"
)


def mentioned_instances(text: str) -> tuple[str, ...]:
    """Distinct named destinations in a tuning headline or an individual hotfix bullet."""
    return tuple(
        dict.fromkeys(name for hit in _MENTION.finditer(_normalize(text)) for name in resolve_instances(hit[0]))
    )
