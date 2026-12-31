"""How a raid signup looks in Discord."""

from collections import Counter
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import discord

from sidequest_bot.lib.embeds import Colors, make_embed, pack_lines, truncate
from sidequest_common.schemas import ROLE_SPECS, RaidAnswer, RaidRole, role_limit_field

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from sidequest_common.schemas import RaidSignupPerson, RaidSignupPost

ROLE_LABELS = {
    RaidRole.TANK: "Tank",
    RaidRole.MELEE: "Melee",
    RaidRole.RANGED: "Ranged",
    RaidRole.HEALER: "Healer",
}
ROLE_EMOJI = {RaidRole.TANK: "🛡️", RaidRole.MELEE: "⚔️", RaidRole.RANGED: "🏹", RaidRole.HEALER: "💚"}
ANSWER_LABELS = {
    RaidAnswer.BENCH: "Bench",
    RaidAnswer.LATE: "Late",
    RaidAnswer.TENTATIVE: "Tentative",
    RaidAnswer.ABSENT: "Absence",
}
ANSWER_EMOJI = {
    RaidAnswer.BENCH: "🪑",
    RaidAnswer.LATE: "🕒",
    RaidAnswer.TENTATIVE: "⚖️",
    RaidAnswer.ABSENT: "🚫",
}
NAME_LIMIT = 24
FIELD_LIMIT = 1024
EMBED_LIMIT = 6000
"""Discord refuses an embed with more text than this in total."""


def class_emoji_name(wow_class: str) -> str:
    """The bot's own emoji for a class."""
    return f"class_{wow_class}"


def spec_emoji_name(wow_class: str, spec: str) -> str:
    """The bot's own emoji for a spec: ``spec_hunter_beast_mastery``."""
    return f"spec_{wow_class}_{spec.lower().replace(' ', '_')}"


def spec_emoji(emoji: Mapping[str, discord.Emoji], wow_class: str | None, spec: str | None) -> discord.Emoji | None:
    """The icon for what someone plays: their spec's, else their class's."""
    if wow_class is None:
        return None
    found = emoji.get(spec_emoji_name(wow_class, spec)) if spec else None
    return found or emoji.get(class_emoji_name(wow_class))


def _name(person: RaidSignupPerson) -> str:
    return discord.utils.escape_markdown(truncate(person.name, NAME_LIMIT))


def _line(person: RaidSignupPerson, emoji: Mapping[str, discord.Emoji]) -> str:
    icon = spec_emoji(emoji, person.wow_class, person.spec)
    return f"{icon} `{person.number}` **{_name(person)}**" if icon else f"`{person.number}` **{_name(person)}**"


def _stamp(at: datetime, style: discord.utils.TimestampStyle) -> str:
    return discord.utils.format_dt(at, style)


def calendar_url(signup: RaidSignupPost) -> str:
    """A link that adds the raid to Google Calendar."""
    query = {
        "action": "TEMPLATE",
        "text": signup.title,
        "dates": f"{signup.starts_at:%Y%m%dT%H%M%SZ}/{signup.ends_at:%Y%m%dT%H%M%SZ}",
        "details": signup.url,
    }
    return f"https://calendar.google.com/calendar/render?{urlencode(query)}"


def repeat_text(days: int) -> str:
    """How often a repeating raid comes round."""
    return "Every week" if days == 7 else f"Every {days // 7} weeks"  # noqa: PLR2004


def _role_counts(signup: RaidSignupPost) -> str | None:
    """Seats taken per role, once a role has a limit. Late raiders keep their seat, so they count."""
    limits = {"max_tanks": "🛡️", "max_healers": "💚", "max_dps": "⚔️"}
    if all(getattr(signup, field) is None for field in limits):
        return None
    taken = Counter(
        role_limit_field(person.role)
        for person in signup.people
        if person.status in (RaidAnswer.GOING, RaidAnswer.LATE)
    )
    counts = []
    for field, icon in limits.items():
        limit = getattr(signup, field)
        counts.append(f"{icon} **{taken[field]}**" + (f"/{limit}" if limit is not None else ""))
    return " · ".join(counts)


def _description(signup: RaidSignupPost) -> str:
    coming = sum(1 for person in signup.people if person.status in (RaidAnswer.GOING, RaidAnswer.LATE))
    loot = "MS > OS" if signup.loot == "msos" else "Soft reserve"
    leaders = discord.utils.escape_markdown(signup.leader_name)
    if signup.assistants:
        helpers = ", ".join(truncate(each.name, NAME_LIMIT) for each in signup.assistants)
        leaders += f" with {discord.utils.escape_markdown(helpers)}"
    facts = [
        f"🚩 {leaders}",
        f"👥 **{coming}**/{signup.size}",
        f"🎲 {loot}",
    ]
    if signup.repeat_days:
        facts.append(f"🔁 {repeat_text(signup.repeat_days)}")
    if signup.raid_name:
        facts.insert(0, f"🏰 {signup.raid_name}")
    parts = []
    if signup.cancelled:
        parts.append("**This raid was cancelled.**")
    elif signup.closed:
        parts.append("**Signups are closed.**")
    if signup.description:
        parts.append(signup.description)
    start = f"📅 {_stamp(signup.starts_at, 'D')} · {_stamp(signup.starts_at, 't')} - {_stamp(signup.ends_at, 't')}"
    lines = [" · ".join(facts), _role_counts(signup), f"{start} · {_stamp(signup.starts_at, 'R')}"]
    parts.append("\n".join(filter(None, lines)))
    return "\n\n".join(parts)


def _build(signup: RaidSignupPost, emoji: Mapping[str, discord.Emoji]) -> discord.Embed:
    color = Colors.RED if signup.cancelled else Colors.SLATE if signup.closed else Colors.SITE_GOLD
    embed = make_embed(signup.title, _description(signup), color=color, timestamp=False)
    going = [person for person in signup.people if person.status is RaidAnswer.GOING]
    for role, label in ROLE_LABELS.items():
        people = [person for person in going if person.role is role]
        chunks = pack_lines([_line(person, emoji) for person in people], FIELD_LIMIT) if people else ["-"]
        for index, chunk in enumerate(chunks):
            title = f"{ROLE_EMOJI[role]} {label} ({len(people)})" if index == 0 else "\u200b"
            embed.add_field(name=title, value=chunk, inline=True)
    for answer, label in ANSWER_LABELS.items():
        people = [person for person in signup.people if person.status is answer]
        if people:
            names = ", ".join(f"`{person.number}` {_name(person)}" for person in people)
            title = f"{ANSWER_EMOJI[answer]} {label} ({len(people)})"
            embed.add_field(name=title, value=truncate(names, FIELD_LIMIT), inline=False)
    links = [f"[Web view]({signup.url})"]
    if signup.softres_url:
        links.append(f"[Soft reserves]({signup.softres_url})")
    if not signup.cancelled:
        links.append(f"[Google Calendar]({calendar_url(signup)})")
    if signup.raids_url:
        links.append(f"[All raids]({signup.raids_url})")
    embed.add_field(name="\u200b", value=" | ".join(links), inline=False)
    return embed


def signup_embed(signup: RaidSignupPost, emoji: Mapping[str, discord.Emoji]) -> discord.Embed:
    """The post. A raid too big for Discord's limit goes without class icons, which take most of the text."""
    embed = _build(signup, emoji)
    return embed if len(embed) <= EMBED_LIMIT else _build(signup, {})


def person_options(
    people: Sequence[RaidSignupPerson], emoji: Mapping[str, discord.Emoji]
) -> list[discord.SelectOption]:
    """People the leader can move, with where they are now. The value is their id on the signup."""
    return [
        discord.SelectOption(
            label=truncate(f"{person.number}. {person.name}", 100),
            value=str(person.id),
            description=_place(person),
            emoji=spec_emoji(emoji, person.wow_class, person.spec),
        )
        for person in people
    ]


def _place(person: RaidSignupPerson) -> str:
    role = ROLE_LABELS[person.role] if person.role is not None else None
    if person.status is RaidAnswer.GOING:
        return role or "Coming"
    return f"{ANSWER_LABELS[person.status]}, {role}" if role else ANSWER_LABELS[person.status]


def spec_options(role: RaidRole, emoji: Mapping[str, discord.Emoji]) -> list[discord.SelectOption]:
    """The class and spec choices for a role. The value is ``class:spec``."""
    return [
        discord.SelectOption(
            label=f"{spec} {wow_class.value.title()}",
            value=f"{wow_class.value}:{spec}",
            emoji=spec_emoji(emoji, wow_class.value, spec),
        )
        for wow_class, spec in ROLE_SPECS[role]
    ]
