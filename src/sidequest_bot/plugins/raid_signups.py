"""Raid signups and pull reviews in any server that has the bot: the only plugin that acts outside SideQuest's server.

Signups are made on the site (``/signups/``), which knows the visitor's time zone; ``/signup`` opens that page with
the server and channel filled in. The bot then:

- reports each server's channels, roles, and who may manage or post there, so the site can show admins their settings;
- posts signups the site has queued, and edits the post whenever something changes;
- records what people answer with the buttons;
- pings people before the raid, and when they're moved off the bench into a free seat;
- posts pull reviews for raids whose signup, or server, asks for them.
"""

import asyncio
import contextlib
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Literal, Self
from uuid import UUID

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError
from sidequest_bot.bot import ANY_SERVER, SideQuestBot
from sidequest_bot.lib.embeds import link_button, link_view
from sidequest_bot.lib.pull_review import (
    RaidGuideCache,
    apply_review_to_embed,
    build_stats_embed,
    compute_analysis,
    match_boss,
)
from sidequest_bot.lib.raid_signups import (
    ANSWER_EMOJI,
    ANSWER_LABELS,
    ROLE_EMOJI,
    ROLE_LABELS,
    class_emoji_name,
    person_options,
    signup_embed,
    spec_emoji_name,
    spec_options,
)
from sidequest_bot.plugins.emoji import role_icon_emoji
from sidequest_common.schemas import (
    DiscordNamed,
    DiscordServerReport,
    RaidAnswer,
    RaidRole,
    RaidSignupAnswer,
    RaidSignupAssistants,
    RaidSignupMove,
    RaidSignupPosted,
    RaidSignupUpdate,
    WowClass,
)
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from sidequest_bot.api_client import SignupPull
    from sidequest_common.schemas import DiscordServerSettings, RaidSignupAnswered, RaidSignupPing, RaidSignupPost

logger = logging.getLogger(__name__)

REPORT_SECONDS = 60
POST_POLL_SECONDS = 5
DUE_POLL_SECONDS = 15
PULL_POLL_SECONDS = 20
MENTIONS_PER_MESSAGE = 60
"""Discord takes 2000 characters, and a mention can be 23."""
OPTIONS_PER_MENU = 25
MAX_ASSISTANTS = 10
PING_COOLDOWN_SECONDS = 300
EMOJI_CHECK_HOURS = 6
MAX_CHANNELS = 500
MAX_ROLES = 250
MENU = "menu"
ANSWERED = {
    RaidAnswer.LATE: "You're marked as **late**. You keep a seat.",
    RaidAnswer.TENTATIVE: "You're marked as **tentative**.",
    RaidAnswer.ABSENT: "You're marked as **not coming**.",
    RaidAnswer.BENCH: "You're on the **bench**. Press your role if you'd like a seat.",
}

_CUSTOM_ID_RE = re.compile(
    r"sq:raid:(?P<id>[0-9a-f-]{36}):(?P<action>tank|melee|ranged|healer|bench|late|tentative|absent|menu)"
)


class SignupButton(discord.ui.DynamicItem[discord.ui.Button], template=_CUSTOM_ID_RE):
    """One button on a signup post. Rebuilt from its custom id, so posts keep working after a restart."""

    def __init__(self, signup_id: UUID, action: str) -> None:
        self.signup_id = signup_id
        self.action = action
        if action == MENU:
            button = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="⚙️", row=1)
        elif action in set(RaidRole):
            role = RaidRole(action)
            button = discord.ui.Button(
                style=discord.ButtonStyle.primary, label=ROLE_LABELS[role], emoji=ROLE_EMOJI[role], row=0
            )
        else:
            answer = RaidAnswer(action)
            button = discord.ui.Button(
                style=discord.ButtonStyle.secondary, label=ANSWER_LABELS[answer], emoji=ANSWER_EMOJI[answer], row=1
            )
        button.custom_id = f"sq:raid:{signup_id}:{action}"
        super().__init__(button)

    @classmethod
    async def from_custom_id(
        cls, _interaction: discord.Interaction[Any], _item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> Self:
        """Rebuild the button a click came from."""
        return cls(UUID(match["id"]), match["action"])

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Hand the click to the plugin."""
        cog = interaction.client.get_cog(RaidSignupsCog.__cog_name__)
        if isinstance(cog, RaidSignupsCog):
            await cog.clicked(interaction, self.signup_id, self.action)


def signup_view(signup: RaidSignupPost) -> discord.ui.View | None:
    """The post's buttons: all of them, only the menu once signups are closed, none once it's cancelled."""
    if signup.cancelled:
        return None
    view = discord.ui.View(timeout=None)
    actions = [MENU] if signup.closed else [*RaidRole, *ANSWER_LABELS, MENU]
    for action in actions:
        view.add_item(SignupButton(signup.id, action))
    return view


class SpecSelect(discord.ui.Select):
    """Asks what someone plays in the role they picked."""

    def __init__(self, cog: RaidSignupsCog, signup_id: UUID, role: RaidRole) -> None:
        super().__init__(placeholder="Your class and spec", options=spec_options(role, cog.emoji))
        self.cog = cog
        self.signup_id = signup_id
        self.role = role

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Sign them up with the spec they picked."""
        wow_class, spec = self.values[0].split(":")
        await self.cog.answer(
            interaction, self.signup_id, RaidAnswer.GOING, role=self.role, picked=(WowClass(wow_class), spec)
        )


class PersonSelect(discord.ui.Select):
    """Asks the leader who to move. ``picked`` gets the click and that person's id on the signup."""

    def __init__(self, options: list[discord.SelectOption], picked: Any) -> None:
        first, last = options[0].label.split(".")[0], options[-1].label.split(".")[0]
        super().__init__(placeholder=f"Who? {first} to {last}" if first != last else "Who?", options=options)
        self.picked = picked

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Go on with the person they picked."""
        await self.picked(interaction, UUID(self.values[0]))


class AssistantSelect(discord.ui.UserSelect):
    """Asks the leader who helps them, with the current assistants already picked. ``chosen`` gets the click."""

    def __init__(self, assistant_ids: list[str], chosen: Any) -> None:
        super().__init__(
            placeholder="Nobody",
            min_values=0,
            max_values=MAX_ASSISTANTS,
            default_values=[discord.SelectDefaultValue.from_user(discord.Object(int(each))) for each in assistant_ids],
        )
        self.chosen = chosen

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Save who they picked. A bot can't help."""
        await self.chosen(interaction, [user for user in self.values if not user.bot])


class ActionButton(discord.ui.Button):
    """A button in one of the private replies, running ``action`` with the click."""

    def __init__(self, label: str, action: Any, style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Run it."""
        await self.action(interaction)


def _private_view(*items: discord.ui.Item[Any]) -> discord.ui.View:
    view = discord.ui.View(timeout=600)
    for item in items:
        view.add_item(item)
    return view


def _role_name(role: RaidRole) -> str:
    """The role as its limit counts it: melee and ranged are both DPS."""
    return "DPS" if role in (RaidRole.MELEE, RaidRole.RANGED) else ROLE_LABELS[role].lower()


def _benched(result: RaidSignupAnswered, role: RaidRole | None) -> str:
    """Why someone who asked to come is on the bench, and what happens next."""
    if result.bench_reason == "leader":
        return "The raid leader put you on the **bench**, so only they can give you a seat."
    taken = f"{_role_name(role)} spot" if result.bench_reason == "role" and role is not None else "seat"
    return f"Every {taken} is taken, so you're on the **bench**. If one opens up you'll get it, and a ping."


def _starts(signup: RaidSignupPost) -> str:
    when = discord.utils.format_dt(signup.starts_at, "R")
    return f"**{discord.utils.escape_markdown(signup.title)}** starts {when}."


async def _tell(interaction: discord.Interaction[Any], text: str, view: discord.ui.View | None = None) -> None:
    """Answer only the person who clicked."""
    await interaction.followup.send(text, ephemeral=True, view=view or discord.utils.MISSING)


class RaidSignupsCog(commands.Cog):
    """Posts raid signups, records answers, and keeps the site up to date about each server."""

    def __init__(self, bot: SideQuestBot, *, http: httpx.AsyncClient | None = None) -> None:
        self.bot = bot
        settings = WebSettings()
        self.site = settings.BASE_URL
        self.guild_id = settings.GUILD_ID
        self.emoji: dict[str, discord.Emoji] = {}
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._guide = RaidGuideCache(self._http, self.site)
        self._settings: dict[int, DiscordServerSettings] = {}
        self._waiting: dict[UUID, RaidSignupPost] = {}
        """The newest version of each signup still to be shown."""
        self._showing: dict[UUID, asyncio.Task[None]] = {}
        self._sent: dict[UUID, int] = {}
        """Posts made here, in case the site didn't hear about one: it must never be posted twice."""
        self._sent_pulls: set[tuple[UUID, str]] = set()
        self._pinged: dict[UUID, float] = {}

    async def cog_load(self) -> None:
        """Start the background jobs."""
        self._report_loop.start()
        self._post_loop.start()
        self._due_loop.start()
        self._pull_loop.start()
        self._emoji_loop.start()

    async def cog_unload(self) -> None:
        """Stop the background jobs."""
        for loop in (self._report_loop, self._post_loop, self._due_loop, self._pull_loop, self._emoji_loop):
            loop.cancel()
        for task in self._showing.values():
            task.cancel()
        await self._http.aclose()

    @app_commands.command(name="signup", description="Post a raid signup in this server.", extras=ANY_SERVER)
    @app_commands.guild_only()
    async def signup(self, interaction: discord.Interaction[SideQuestBot]) -> None:
        """Open the site's form for this server and channel."""
        url = f"{self.site}/signups/?server={interaction.guild_id}&channel={interaction.channel_id}"
        await interaction.response.send_message(
            "Set the raid, time and loot on the site, and I'll post the signup here.",
            view=link_view(link_button("New signup", url), link_button("Server settings", f"{self.site}/servers/")),
            ephemeral=True,
        )

    # --- What each server looks like -------------------------------------------------------------------------

    @tasks.loop(seconds=REPORT_SECONDS)
    async def _report_loop(self) -> None:
        for guild in list(self.bot.all_guilds):
            try:
                await self.report(guild)
            except APIError, discord.HTTPException:
                logger.warning("Couldn't report server %s", guild.id, exc_info=True)

    async def report(self, guild: discord.Guild) -> None:
        """Tell the site about ``guild``. Goes again at once when its organizer roles turn out to have changed."""
        if guild.unavailable:
            return
        if not guild.chunked:
            await guild.chunk()
        settings = self._settings.get(guild.id)
        roles = set(settings.organizer_role_ids) if settings is not None else set()
        current = await self.bot.api.report_server(guild.id, self._describe(guild, roles))
        self._settings[guild.id] = current
        if set(current.organizer_role_ids) != roles:
            await self.bot.api.report_server(guild.id, self._describe(guild, set(current.organizer_role_ids)))

    @staticmethod
    def _describe(guild: discord.Guild, organizer_roles: set[str]) -> DiscordServerReport:
        def can_post(channel: discord.TextChannel) -> bool:
            allowed = channel.permissions_for(guild.me)
            return allowed.view_channel and allowed.send_messages and allowed.embed_links

        people = [member for member in guild.members if not member.bot]
        return DiscordServerReport(
            name=guild.name[:100],
            icon_hash=guild.icon.key if guild.icon else None,
            channels=[
                DiscordNamed(id=str(channel.id), name=channel.name)
                for channel in guild.text_channels
                if can_post(channel)
            ][:MAX_CHANNELS],
            roles=[
                DiscordNamed(id=str(role.id), name=role.name)
                for role in reversed(guild.roles)
                if not role.is_default() and not role.managed
            ][:MAX_ROLES],
            managers=[str(member.id) for member in people if member.guild_permissions.manage_guild],
            organizers=[
                str(member.id) for member in people if any(str(role.id) in organizer_roles for role in member.roles)
            ],
        )

    # --- Posting ---------------------------------------------------------------------------------------------

    @tasks.loop(seconds=POST_POLL_SECONDS)
    async def _post_loop(self) -> None:
        try:
            pending = await self.bot.api.list_pending_signups(self.guild_id)
        except APIError:
            logger.warning("Couldn't ask for signups to post", exc_info=True)
            return
        for signup in pending:
            if signup.id not in self._showing:
                self.show(signup)

    def show(self, signup: RaidSignupPost) -> None:
        """Bring the post up to date. Clicks that arrive while it's being edited are shown together in one edit."""
        waiting = self._waiting.get(signup.id)
        if waiting is None or signup.version >= waiting.version:
            self._waiting[signup.id] = signup
        if signup.id not in self._showing:
            self._showing[signup.id] = asyncio.create_task(self._show_newest(signup.id))

    async def _show_newest(self, signup_id: UUID) -> None:
        try:
            while (signup := self._waiting.pop(signup_id, None)) is not None:
                await self._put(signup)
        except Exception:
            logger.exception("Couldn't show signup %s", signup_id)
        finally:
            del self._showing[signup_id]

    async def _put(self, signup: RaidSignupPost) -> None:
        message_id, error = await self._write(signup)
        posted = RaidSignupPosted(
            version=signup.version, message_id=str(message_id) if message_id is not None else None, error=error
        )
        try:
            await self.bot.api.set_signup_posted(self.guild_id, signup.id, posted)
        except APIError:
            logger.warning("Couldn't record the post for signup %s", signup.id, exc_info=True)

    async def _write(self, signup: RaidSignupPost) -> tuple[int | None, str | None]:
        """Send or edit the message: ``(its id, None)``, or ``(None, what went wrong)``."""
        channel = self._channel(signup.server_id, signup.channel_id)
        if channel is None:
            return None, "I can't see that channel any more."
        embed, view = signup_embed(signup, self.emoji), signup_view(signup)
        message_id = self._sent.get(signup.id) or (int(signup.message_id) if signup.message_id else None)
        try:
            if message_id is not None:
                await channel.get_partial_message(message_id).edit(embed=embed, view=view)
                return message_id, None
            message = await channel.send(embed=embed, view=view or discord.utils.MISSING)
        except discord.NotFound:
            return None, "The post was deleted in Discord."
        except discord.Forbidden:
            return None, "I'm not allowed to post in that channel."
        self._sent[signup.id] = message.id
        return message.id, None

    def _channel(self, server_id: str, channel_id: str) -> discord.TextChannel | None:
        guild = self.bot.get_guild(int(server_id))
        channel = guild.get_channel(int(channel_id)) if guild is not None else None
        return channel if isinstance(channel, discord.TextChannel) else None

    # --- Answers ---------------------------------------------------------------------------------------------

    async def clicked(self, interaction: discord.Interaction[Any], signup_id: UUID, action: str) -> None:
        """A click on a post's button."""
        if action == MENU:
            await self._open_menu(interaction, signup_id)
        elif action in set(RaidRole):
            await self.answer(interaction, signup_id, RaidAnswer.GOING, role=RaidRole(action))
        else:
            await self.answer(interaction, signup_id, RaidAnswer(action))

    async def answer(
        self,
        interaction: discord.Interaction[Any],
        signup_id: UUID,
        status: RaidAnswer,
        *,
        role: RaidRole | None = None,
        picked: tuple[WowClass, str] | None = None,
    ) -> None:
        """Record an answer, update the post, and tell the person what came of it."""
        await interaction.response.defer()
        wow_class, spec = picked or (None, None)
        answer = RaidSignupAnswer(
            name=interaction.user.display_name, status=status, role=role, wow_class=wow_class, spec=spec
        )
        try:
            result = await self.bot.api.put_signup_answer(self.guild_id, signup_id, interaction.user.id, answer)
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        self.show(result.signup)

        async def leave(click: discord.Interaction[Any]) -> None:
            await self._leave(click, signup_id)

        leave_button = ActionButton("Take me off", leave)
        if role is None:
            text = _benched(result, role) if result.benched else ANSWERED[result.status]
            await _tell(interaction, text, _private_view(leave_button))
            return

        async def ask_spec(click: discord.Interaction[Any]) -> None:
            picker = _private_view(SpecSelect(self, signup_id, role))
            await click.response.send_message("What do you play?", view=picker, ephemeral=True)

        text = f"You're signed up as **{ROLE_LABELS[role]}**."
        if picked is not None:
            text = f"You're signed up as **{spec} {picked[0].value.title()}** ({ROLE_LABELS[role]})."
        if result.benched:
            text = _benched(result, role)
        if result.needs_spec:
            await _tell(
                interaction, f"{text} What do you play?", _private_view(SpecSelect(self, signup_id, role), leave_button)
            )
            return
        await _tell(interaction, text, _private_view(ActionButton("Change spec", ask_spec), leave_button))

    async def _leave(self, interaction: discord.Interaction[Any], signup_id: UUID) -> None:
        await interaction.response.defer()
        try:
            signup = await self.bot.api.delete_signup_answer(self.guild_id, signup_id, interaction.user.id)
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        self.show(signup)
        await _tell(interaction, "You're off the signup.")

    # --- The leader's menu -----------------------------------------------------------------------------------

    async def _open_menu(self, interaction: discord.Interaction[Any], signup_id: UUID) -> None:
        """Leader tools for the leader and server managers, some of them for assistants, and a way off for the rest."""
        await interaction.response.defer()
        try:
            signup = await self.bot.api.get_signup(self.guild_id, signup_id)
        except APIError as error:
            await _tell(interaction, error.detail)
            return

        async def leave(click: discord.Interaction[Any]) -> None:
            await self._leave(click, signup_id)

        view = link_button("Web view", signup.url)
        user_id = str(interaction.user.id)
        leads = user_id == signup.leader_id or interaction.permissions.manage_guild
        if not leads and user_id not in signup.assistant_ids:
            await _tell(interaction, f"**{signup.title}**", _private_view(ActionButton("Take me off", leave), view))
            return

        async def toggle(click: discord.Interaction[Any]) -> None:
            done = "Signups are open again." if signup.closed else "Signups are closed."
            await self._change(click, signup_id, RaidSignupUpdate(closed=not signup.closed), done)

        async def ping(click: discord.Interaction[Any]) -> None:
            await self._ping(click, signup_id)

        async def cancel(click: discord.Interaction[Any]) -> None:
            await self._ask_cancel(click, signup)

        async def move(click: discord.Interaction[Any]) -> None:
            await self._ask_who(click, signup_id)

        async def assistants(click: discord.Interaction[Any]) -> None:
            await self._ask_assistants(click, signup_id)

        shared = [
            ActionButton("Move people", move),
            ActionButton("Reopen signups" if signup.closed else "Close signups", toggle),
            ActionButton("Ping everyone coming", ping),
        ]
        if not leads:
            tools = _private_view(view, *shared, ActionButton("Take me off", leave))
            await _tell(interaction, f"**{signup.title}**: assistant tools", tools)
            return
        tools = _private_view(
            link_button("Edit on the site", signup.url),
            *shared,
            ActionButton("Assistants", assistants),
            ActionButton("Cancel the raid", cancel, discord.ButtonStyle.danger),
        )
        await _tell(interaction, f"**{signup.title}**: leader tools", tools)

    async def _ask_cancel(self, interaction: discord.Interaction[Any], signup: RaidSignupPost) -> None:
        """Make sure, and for a repeating raid ask about the ones after it."""

        async def really(second: discord.Interaction[Any]) -> None:
            await self._change(second, signup.id, RaidSignupUpdate(cancelled=True), "The raid is cancelled.")

        async def really_all(second: discord.Interaction[Any]) -> None:
            stop = RaidSignupUpdate(cancelled=True, repeat_days=0)
            await self._change(second, signup.id, stop, "The raid is cancelled, and it no longer repeats.")

        if signup.repeat_days:
            sure = _private_view(
                ActionButton("Cancel just this one", really, discord.ButtonStyle.danger),
                ActionButton("Cancel and stop repeating", really_all, discord.ButtonStyle.danger),
            )
        else:
            sure = _private_view(ActionButton("Cancel the raid", really, discord.ButtonStyle.danger))
        await interaction.response.send_message("Cancel this raid? It can't be undone.", view=sure, ephemeral=True)

    async def _ask_assistants(self, interaction: discord.Interaction[Any], signup_id: UUID) -> None:
        """Let the leader pick who helps run the raid. Anyone in the server will do, signed up or not."""
        await interaction.response.defer()
        try:
            signup = await self.bot.api.get_signup(self.guild_id, signup_id)
        except APIError as error:
            await _tell(interaction, error.detail)
            return

        async def chosen(click: discord.Interaction[Any], people: list[discord.Member | discord.User]) -> None:
            await click.response.defer()
            helpers = [DiscordNamed(id=str(each.id), name=each.display_name) for each in people]
            try:
                saved = await self.bot.api.set_signup_assistants_as(
                    self.guild_id, signup_id, click.user.id, RaidSignupAssistants(people=helpers)
                )
            except APIError as error:
                await _tell(click, error.detail)
                return
            self.show(saved)
            names = ", ".join(discord.utils.escape_markdown(each.name) for each in saved.assistants)
            await _tell(click, f"Assistants: **{names}**." if names else "This raid has no assistants now.")

        text = "Who helps you run this raid? They can move people, close signups and ping everyone."
        await _tell(interaction, text, _private_view(AssistantSelect(signup.assistant_ids, chosen)))

    async def _ask_who(self, interaction: discord.Interaction[Any], signup_id: UUID) -> None:
        """Let the leader pick someone, then a role or the bench for them."""
        await interaction.response.defer()
        try:
            signup = await self.bot.api.get_signup(self.guild_id, signup_id)
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        people = {person.id: person for person in signup.people if person.status is not RaidAnswer.ABSENT}
        if not people:
            await _tell(interaction, "Nobody has signed up yet.")
            return

        async def picked(click: discord.Interaction[Any], person_id: UUID) -> None:
            person = people[person_id]

            def to(place: RaidRole | Literal["bench"], label: str) -> ActionButton:
                async def go(second: discord.Interaction[Any]) -> None:
                    await self._move(second, signup_id, person_id, place, f"**{name}**: {label}.")

                return ActionButton(label, go)

            name = discord.utils.escape_markdown(person.name)
            places = [to(role, label) for role, label in ROLE_LABELS.items()]
            await click.response.send_message(
                f"Move **{name}** to:", view=_private_view(*places, to("bench", "Bench")), ephemeral=True
            )

        options = person_options(list(people.values()), self.emoji)
        menus = [PersonSelect(chunk, picked) for chunk in discord.utils.as_chunks(options, OPTIONS_PER_MENU)]
        await _tell(interaction, "Who do you want to move? Role limits don't hold you back.", _private_view(*menus))

    async def _move(
        self,
        interaction: discord.Interaction[Any],
        signup_id: UUID,
        person_id: UUID,
        to: RaidRole | Literal["bench"],
        done: str,
    ) -> None:
        await interaction.response.defer()
        try:
            signup = await self.bot.api.move_signup_person_as(
                self.guild_id, signup_id, person_id, interaction.user.id, RaidSignupMove(to=to)
            )
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        self.show(signup)
        await _tell(interaction, done)

    async def _change(
        self, interaction: discord.Interaction[Any], signup_id: UUID, change: RaidSignupUpdate, done: str
    ) -> None:
        await interaction.response.defer()
        try:
            signup = await self.bot.api.update_signup_as(self.guild_id, signup_id, interaction.user.id, change)
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        self.show(signup)
        await _tell(interaction, done)

    async def _ping(self, interaction: discord.Interaction[Any], signup_id: UUID) -> None:
        await interaction.response.defer()
        last = self._pinged.get(signup_id)
        if last is not None and time.monotonic() - last < PING_COOLDOWN_SECONDS:
            await _tell(interaction, "They were just pinged. Try again in a few minutes.")
            return
        try:
            signup = await self.bot.api.get_signup(self.guild_id, signup_id)
        except APIError as error:
            await _tell(interaction, error.detail)
            return
        channel = self._channel(signup.server_id, signup.channel_id)
        if channel is None or not signup.attending_ids:
            await _tell(interaction, "Nobody has signed up yet.")
            return
        try:
            await self._mention(channel, signup, signup.attending_ids, _starts(signup))
        except discord.HTTPException:
            await _tell(interaction, "Discord didn't let me post that.")
            return
        self._pinged[signup_id] = time.monotonic()
        await _tell(interaction, "Pinged everyone who's coming.")

    @staticmethod
    async def _mention(channel: discord.TextChannel, signup: RaidSignupPost, people: list[str], text: str) -> None:
        """Ping ``people`` with ``text``, linking the signup and its reserves."""
        links = [link_button("Signup", signup.message_url or signup.url)]
        if signup.softres_url:
            links.append(link_button("Soft reserves", signup.softres_url))
        *earlier, last = discord.utils.as_chunks(people, MENTIONS_PER_MESSAGE)
        allowed = discord.AllowedMentions(users=True, roles=False, everyone=False)
        for chunk in earlier:
            await channel.send(" ".join(f"<@{person}>" for person in chunk), allowed_mentions=allowed)
        mentions = " ".join(f"<@{person}>" for person in last)
        await channel.send(f"{mentions}\n{text}", view=link_view(*links), allowed_mentions=allowed)

    @tasks.loop(seconds=DUE_POLL_SECONDS)
    async def _due_loop(self) -> None:
        try:
            pings = await self.bot.api.take_signup_pings(self.guild_id)
        except APIError:
            logger.warning("Couldn't ask who to ping about signups", exc_info=True)
            return
        for ping in pings:
            try:
                await self._send_ping(ping)
            except discord.HTTPException:
                logger.warning("Couldn't send the %s ping for signup %s", ping.kind, ping.signup.id, exc_info=True)

    async def _send_ping(self, ping: RaidSignupPing) -> None:
        signup = ping.signup
        channel = self._channel(signup.server_id, signup.channel_id)
        if channel is None:
            return
        text = _starts(signup)
        if ping.kind == "moved":
            text = f"You have a seat now, so you're off the bench. {text} Can't make it? Press **Absence**."
        elif ping.kind == "benched":
            text = f"The raid leader moved you to the bench. {text}"
        await self._mention(channel, signup, ping.discord_ids, text)

    # --- Pull reviews ----------------------------------------------------------------------------------------

    @tasks.loop(seconds=PULL_POLL_SECONDS)
    async def _pull_loop(self) -> None:
        try:
            offers = await self.bot.api.list_signup_pulls(self.guild_id)
        except APIError:
            logger.warning("Couldn't ask for signups' pull reviews", exc_info=True)
            return
        for offer in offers:
            try:
                await self._post_pull(offer)
            except Exception:
                logger.exception("Couldn't post pull %s for signup %s", offer.pull.id, offer.signup_id)

    async def _post_pull(self, offer: SignupPull) -> None:
        key = (offer.signup_id, offer.pull.id)
        channel = self._channel(offer.server_id, offer.channel_id)
        if channel is not None and key not in self._sent_pulls:
            guide = await self._guide.get()
            boss = match_boss(guide, offer.pull.summary.encounter.name) if guide is not None else None
            analysis = compute_analysis(offer.pull.summary, boss)
            embed = build_stats_embed(offer.pull, guide_boss=boss, tanks=analysis.tanks)
            if offer.review is not None and offer.review.status == "done":
                apply_review_to_embed(embed, offer.review)
            with contextlib.suppress(discord.Forbidden, discord.NotFound):
                await channel.send(embed=embed, view=link_view(link_button("Open review", offer.pull.url)))
            self._sent_pulls.add(key)
        await self.bot.api.set_signup_pull_posted(self.guild_id, offer.signup_id, offer.pull.id)

    # --- Icons -----------------------------------------------------------------------------------------------

    @tasks.loop(hours=EMOJI_CHECK_HOURS)
    async def _emoji_loop(self) -> None:
        try:
            await self.load_emoji()
        except discord.HTTPException, httpx.HTTPError, KeyError, ValueError:
            logger.warning("Some class and spec icons are missing; signups show without them", exc_info=True)

    async def load_emoji(self) -> None:
        """Class and spec icons as the bot's own emoji, which work in every server. Makes the ones it lacks."""
        self.emoji = {emoji.name: emoji for emoji in await self.bot.fetch_application_emojis()}
        pictures = {class_emoji_name(name): role_icon_emoji().get(name) for name in WowClass}
        for name, picture in pictures.items():
            if picture is not None:
                await self._add_emoji(name, picture)
        response = await self._http.get(f"{self.site}/api/game/classes")
        response.raise_for_status()
        for entry in response.json():
            for spec in entry["specs"]:
                name = spec_emoji_name(entry["class"], spec["name"])
                if name not in self.emoji and spec.get("icon_url"):
                    picture = await self._http.get(spec["icon_url"])
                    if picture.is_success:
                        await self._add_emoji(name, picture.content)

    async def _add_emoji(self, name: str, picture: bytes) -> None:
        if name in self.emoji:
            return
        try:
            self.emoji[name] = await self.bot.create_application_emoji(name=name, image=picture)
        except discord.HTTPException, ValueError:
            logger.warning("Couldn't add the %s emoji", name, exc_info=True)

    @_report_loop.before_loop
    @_post_loop.before_loop
    @_due_loop.before_loop
    @_pull_loop.before_loop
    @_emoji_loop.before_loop
    async def _before_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: SideQuestBot) -> None:
    """Register the cog and its buttons."""
    await bot.add_cog(RaidSignupsCog(bot))
    bot.add_dynamic_items(SignupButton)
