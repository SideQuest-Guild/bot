"""Site sign-in, Battle.net link, and roster-confirmation roles, the gate role, plus the ``/linkroles`` admin group.

Every 60 s: for each guild with any of the four roles configured, pull every known member's sign-in, Battle.net
link, and roster-confirmation state from the API, and reconcile every member's roles against that. The site role
(**Signed the Ledger**) is wanted exactly while a member has signed in; the Battle.net role (**Battle-Tagged**)
additionally requires having linked Battle.net (so unlinking Battle.net drops just that role, and unlinking/never
having a site account drops both). The roster role (**New Arrival**) is wanted once the member is confirmed on the
in-game guild roster — by an officer, a Discord-only **Confirm in guild**, or automatically because one of their
Battle.net characters is in the guild roster — regardless of whether they've ever signed in, but is never re-granted
to a member who already holds a higher rank. The gate role (**At the Gate**) is wanted exactly while a member is
NEITHER signed in NOR roster-confirmed NOR holding a ledger-exempt role (**NPC**, friends who don't play, or
**Familiar**, bot accounts; both hand-given): new members get it on join so they only see the sign-in channel, and
it's removed the moment any condition is met, including the moment an officer hands out an exempt role.
``on_member_join``/screening-clear apply the same plan immediately so a new member doesn't wait up to a minute for
their role. The same loop also applies every
pending Discord role reset (``GET .../role-resets``): a member who deleted their site account gets every role the
bot can manage stripped and the gate role (re)granted immediately, landing them back behind #sign-the-ledger. The
moment a member is granted the site link role, they're DMed a one-time welcome
(``guest_welcome.send_guest_welcome_dm``). The same pass makes one nickname call per member, once the site knows a
guild character of theirs: no nickname yet becomes the character they joined the guild on, an existing one is kept,
and either way it's recorded (``POST .../member-links/{discord_id}/character-nick``) and never made again, so they
can rename themselves. Members from before this existed are recorded already. The bot is the only thing that talks
to Discord about these roles; the API only reports who is signed in/linked/confirmed/pending a reset.
"""

import logging
from functools import lru_cache
from http import HTTPStatus
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from sidequest_bot.api_client import APIError, NotFoundError
from sidequest_bot.bot import SideQuestBot  # noqa: TC001  # discord.py evaluates app-command annotations at runtime
from sidequest_bot.lib.guild_ranks import OFFICER_RANK_ROLE_NAMES, RANK_ROLE_NAMES, wanted_rank_role
from sidequest_bot.lib.roles import grant_block_reason
from sidequest_bot.plugins.guest_welcome import send_guest_welcome_dm
from sidequest_bot.plugins.member_profiles import build_member_profile
from sidequest_bot.plugins.roles_channel import resolve_role
from sidequest_bot.plugins.signup_notices import holds_any_role
from sidequest_bot.plugins.welcome import autorole_block_reason, completed_screening
from sidequest_common.schemas import DiscordRosterConfirmRequest, GuildConfigUpdate
from sidequest_common.settings import WebSettings

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

    from sidequest_common.schemas import GuildConfigSchema, MemberLink, RoleResetCandidate

logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 60

LEDGER_EXEMPT_ROLE_NAMES = frozenset({"npc", "familiar"})
"""Casefolded names of the hand-given roles (see ``roles_channel``) whose holders never sign the ledger: NPC (friends
who don't play the game) and Familiar (bot accounts). Looked up by name, like the other hand-given roles, since they
aren't in the guild config."""


def skips_ledger(roles: list[discord.Role]) -> bool:
    """Whether one of ``roles`` is a ledger-exempt role (NPC or Familiar)."""
    return any(role.name.casefold() in LEDGER_EXEMPT_ROLE_NAMES for role in roles)


@lru_cache(maxsize=1)
def _web_settings() -> WebSettings:
    """``WebSettings`` (``WEB_*`` env vars), shared with the API: just ``OFFICER_ROLE_IDS`` here."""
    return WebSettings()


def _plan_role(
    role_id: int | None,
    member_role_ids: set[int],
    to_add: list[int],
    to_remove: list[int],
    *,
    wants_role: bool,
    blocked: bool = False,
) -> None:
    """Append ``role_id`` to ``to_add``/``to_remove`` if it's configured and its wanted state doesn't match."""
    if role_id is None:
        return
    has_role = role_id in member_role_ids
    if wants_role and not has_role and not blocked:
        to_add.append(role_id)
    elif not wants_role and has_role:
        to_remove.append(role_id)


def plan_role_changes(
    member_role_ids: set[int],
    *,
    signed_in: bool,
    battlenet_linked: bool,
    linked_role_id: int | None,
    battlenet_role_id: int | None,
    gate_role_id: int | None,
    roster_role_id: int | None = None,
    roster_confirmed: bool = False,
    ranked_above_roster_role: bool = False,
    ledger_exempt: bool = False,
) -> tuple[list[int], list[int]]:
    """Which of the four configured roles to add/remove for one member.

    Only ever touches ``linked_role_id``/``battlenet_role_id``/``gate_role_id``/``roster_role_id`` (a ``None`` id
    is skipped entirely): the site role tracks ``signed_in``, the Battle.net role additionally requires
    ``battlenet_linked`` (so unlinking Battle.net drops just that role, and never having signed in drops both),
    the roster role is wanted once the member is ``roster_confirmed`` — by an officer, a Discord-only confirm, or
    automatically from the Battle.net guild roster — regardless of ``signed_in``, but is never (re-)granted to a
    member who ``ranked_above_roster_role`` already holds a higher rank (a promoted member who dropped the role
    must not get it back every minute), and the gate role is wanted exactly when the member is NEITHER
    ``signed_in`` NOR ``roster_confirmed`` NOR ``ledger_exempt`` (added once they join with none, removed the moment
    any is true).
    """
    to_add: list[int] = []
    to_remove: list[int] = []
    _plan_role(linked_role_id, member_role_ids, to_add, to_remove, wants_role=signed_in)
    _plan_role(battlenet_role_id, member_role_ids, to_add, to_remove, wants_role=signed_in and battlenet_linked)
    _plan_role(
        gate_role_id,
        member_role_ids,
        to_add,
        to_remove,
        wants_role=not signed_in and not roster_confirmed and not ledger_exempt,
    )
    _plan_role(
        roster_role_id,
        member_role_ids,
        to_add,
        to_remove,
        wants_role=roster_confirmed,
        blocked=ranked_above_roster_role,
    )
    return to_add, to_remove


def plan_role_strip(member_roles: list[discord.Role], *, gate_role_id: int | None) -> list[int]:
    """Role ids to remove from a member whose site account was deleted.

    Every role the bot can manage, except the gate role itself (it's kept if already held, or granted
    separately right after this if not, so it never needs to appear here). Keeps ``@everyone``, managed/
    integration roles, and anything at or above the bot's top role untouched too — Discord would reject
    touching those anyway, so this is exactly ``discord.Role.is_assignable()``.
    """
    return [role.id for role in member_roles if role.is_assignable() and role.id != gate_role_id]


def plan_rank_roles(
    member_role_ids: set[int], wanted_role_id: int | None, rank_role_ids: Iterable[int]
) -> tuple[list[int], list[int]]:
    """Rank roles to add/remove so the member holds exactly ``wanted_role_id`` among ``rank_role_ids``.

    ``None`` (their in-game rank is unknown, or calls for no role) changes nothing: a member whose characters
    aren't on the roster keeps whatever an officer gave them.
    """
    if wanted_role_id is None:
        return [], []
    to_add = [] if wanted_role_id in member_role_ids else [wanted_role_id]
    to_remove = [role_id for role_id in rank_role_ids if role_id != wanted_role_id and role_id in member_role_ids]
    return to_add, to_remove


def rank_grant_block_reason(role: discord.Role) -> str | None:
    """Why the bot must not grant the rank role ``role``, or None if it may.

    The officer rank roles are the one deliberate exception to :func:`grant_block_reason`'s moderator-permission
    rule: they follow the in-game rank of characters the member's own Battle.net account owns
    (:func:`~sidequest_bot.lib.guild_ranks.wanted_rank_role`). Every other rank role gets the full check.
    """
    if role.name not in OFFICER_RANK_ROLE_NAMES:
        return grant_block_reason(role)
    if role.is_default() or role.managed:
        return f"{role.mention} can't be granted."
    if not role.is_assignable():
        return f"{role.mention} is at or above my highest role; move my role above it first."
    return None


NICK_MAX = 32  # Discord's nickname length limit


def plan_character_nick(link: MemberLink | None, current_nick: str | None) -> tuple[bool, str | None]:
    """The bot's one nickname call for a member: ``(decide_now, nickname_to_set)``.

    Nothing until the site knows a guild character of theirs, and nothing ever again once the call is recorded
    (``character_nick_done``), so they can rename themselves freely. A member who already has a nickname keeps it:
    the call is recorded without a change. Otherwise their nickname becomes the character they joined the guild on
    (``guild_characters[0]``).
    """
    if link is None or link.character_nick_done or not link.guild_characters:
        return False, None
    if current_nick:
        return True, None
    return True, link.guild_characters[0][:NICK_MAX]


class LinkRolesCog(commands.Cog):
    """Periodic role sync plus the join/screening listeners and the ``/linkroles`` admin group."""

    linkroles_group = app_commands.Group(
        name="linkroles",
        description="Configure the roles the bot keeps in sync with site sign-in, Battle.net and the guild roster.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: SideQuestBot) -> None:
        self.bot = bot
        self._not_site_guild_ids: set[int] = set()
        self._warned_role_ids: set[tuple[int, int]] = set()
        self._warned_nick_guild_ids: set[int] = set()
        self._sync_loop.start()

    async def cog_unload(self) -> None:
        """Stop the sync loop when the cog is unloaded."""
        self._sync_loop.cancel()

    # --- Periodic sync ----------------------------------------------------------------------------------------

    @tasks.loop(seconds=SYNC_INTERVAL_SECONDS)
    async def _sync_loop(self) -> None:
        for guild in list(self.bot.guilds):
            if guild.id in self._not_site_guild_ids:
                continue
            try:
                await self._sync_guild(guild)
            except NotFoundError:
                logger.info("Guild %s is not the site guild; no longer syncing link roles there", guild.id)
                self._not_site_guild_ids.add(guild.id)
            except APIError:
                # A failure here must not escape: an unhandled exception stops a tasks.loop for good. That includes a
                # response in the wrong shape (e.g. an API still on the previous release), retried next tick.
                logger.warning("Link role sync failed for guild %s", guild.id, exc_info=True)

    @_sync_loop.before_loop
    async def _before_sync_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _sync_guild(self, guild: discord.Guild) -> None:
        config = await self.bot.configs.get(guild.id)
        if (
            config.linked_role_id is None
            and config.battlenet_role_id is None
            and config.gate_role_id is None
            and config.roster_role_id is None
            and not self._rank_roles(guild, config)
        ):
            return
        links_by_discord_id = await self._fetch_links(guild.id)
        for member in guild.members:
            if member.bot:
                continue
            await self._apply_member(guild, member, config, links_by_discord_id)
            await self._apply_character_nick(guild, member, links_by_discord_id.get(member.id))
        await self._process_role_resets(guild, config)

    async def _fetch_links(self, guild_id: int) -> dict[int, MemberLink]:
        links: list[MemberLink] = await self.bot.api.list_member_links(guild_id)
        return {link.discord_id: link for link in links}

    @staticmethod
    def _rank_roles(guild: discord.Guild, config: GuildConfigSchema) -> dict[str, discord.Role]:
        """The guild's rank roles by name (``RANK_ROLE_NAMES``), resolved as ``#roles`` does; missing ones left out."""
        return {name: role for name in RANK_ROLE_NAMES if (role := resolve_role(guild, name, config)) is not None}

    @staticmethod
    def _ranked_above_roster_role(guild: discord.Guild, roster_role_id: int | None, member: discord.Member) -> bool:
        """Whether ``member`` holds some non-managed role positioned above the roster role. False if unconfigured."""
        if roster_role_id is None:
            return False
        roster_role = guild.get_role(roster_role_id)
        if roster_role is None:
            return False
        return any(not role.managed and role.position > roster_role.position for role in member.roles)

    async def _apply_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        config: GuildConfigSchema,
        links_by_discord_id: dict[int, MemberLink],
    ) -> None:
        link = links_by_discord_id.get(member.id)
        signed_in = link.signed_in if link is not None else False
        battlenet_linked = link.battlenet_linked if link is not None else False
        roster_confirmed = link.roster_confirmed if link is not None else False
        member_role_ids = {role.id for role in member.roles}
        # In-game rank -> rank role. Once a member's rank is known, the rank sync owns every rank role, New Arrival
        # included, so the roster-confirmation rule below stands aside for that role.
        rank_roles = self._rank_roles(guild, config)
        wanted_rank = wanted_rank_role(link.guild_ranks, link.battlenet_guild_ranks) if link is not None else None
        wanted_rank_role_obj = rank_roles.get(wanted_rank) if wanted_rank is not None else None
        ranked = wanted_rank_role_obj is not None
        to_add, to_remove = plan_role_changes(
            member_role_ids,
            signed_in=signed_in,
            battlenet_linked=battlenet_linked,
            linked_role_id=config.linked_role_id,
            battlenet_role_id=config.battlenet_role_id,
            gate_role_id=config.gate_role_id,
            roster_role_id=None if ranked else config.roster_role_id,
            roster_confirmed=roster_confirmed,
            ranked_above_roster_role=self._ranked_above_roster_role(guild, config.roster_role_id, member),
            ledger_exempt=skips_ledger(member.roles),
        )
        rank_add, rank_remove = plan_rank_roles(
            member_role_ids,
            wanted_rank_role_obj.id if wanted_rank_role_obj is not None else None,
            [role.id for role in rank_roles.values()],
        )
        if not to_add and not to_remove and not rank_add and not rank_remove:
            return
        await self._apply_rank_roles(guild, member, rank_add, rank_remove, wanted_rank)
        for role_id in to_add:
            if (role := self._resolve_grantable_role(guild, role_id)) is None:
                continue
            if role_id == config.linked_role_id:
                reason = "Signed in on sidequest-guild.com"
            elif role_id == config.battlenet_role_id:
                reason = "Linked Battle.net"
            elif role_id == config.roster_role_id:
                reason = "Confirmed on the guild roster"
            else:
                reason = "Hasn't signed in on sidequest-guild.com yet"
            try:
                await member.add_roles(role, reason=reason)
            except discord.HTTPException:
                logger.warning(
                    "Failed to grant link role %s to %s in guild %s", role_id, member.id, guild.id, exc_info=True
                )
            else:
                if role_id == config.linked_role_id:
                    # The gate -> guest transition: the member just signed in for the first time. Firing the
                    # welcome DM off the successful grant (rather than a stored flag) makes it idempotent for
                    # free - once granted, plan_role_changes never lists this role in to_add again.
                    await send_guest_welcome_dm(member, self.bot.api)
        remove_roles = [role for role_id in to_remove if (role := guild.get_role(role_id)) is not None]
        if remove_roles:
            try:
                await member.remove_roles(*remove_roles, reason="Link roles sync")
            except discord.HTTPException:
                logger.warning("Failed to remove link role(s) from %s in guild %s", member.id, guild.id, exc_info=True)

    async def _apply_character_nick(
        self, guild: discord.Guild, member: discord.Member, link: MemberLink | None
    ) -> None:
        """Make the one nickname call for ``member`` (``plan_character_nick``), then record it with the API."""
        decide, nick = plan_character_nick(link, member.nick)
        if not decide:
            return
        if nick is not None:
            me = guild.me
            if not me.guild_permissions.manage_nicknames:
                if guild.id not in self._warned_nick_guild_ids:
                    self._warned_nick_guild_ids.add(guild.id)
                    logger.warning("Can't set character nicknames in guild %s: missing Manage Nicknames", guild.id)
                return  # not recorded: it happens once the permission is granted
            self._warned_nick_guild_ids.discard(guild.id)
            # Discord never lets the bot rename the owner or anyone ranked at or above it: record the call anyway,
            # so it isn't retried every minute.
            if member.id != guild.owner_id and member.top_role < me.top_role:
                try:
                    await member.edit(nick=nick, reason="Named after the guild character they joined on")
                except discord.HTTPException:
                    logger.warning("Failed to set %s's nickname in guild %s", member.id, guild.id, exc_info=True)
                    return
        try:
            await self.bot.api.mark_character_nick(guild.id, member.id)
        except APIError:
            # Retried next tick: by then they have a nickname, so that only records the call.
            logger.warning("Failed to record %s's character nickname in guild %s", member.id, guild.id, exc_info=True)

    async def _apply_rank_roles(
        self,
        guild: discord.Guild,
        member: discord.Member,
        to_add: list[int],
        to_remove: list[int],
        rank: str | None,
    ) -> None:
        """Grant/remove rank roles; a role the bot may not touch is skipped and warned about once."""
        reason = f"In-game guild rank: {rank}"
        for role_id in to_add:
            role = guild.get_role(role_id)
            if role is None or not self._may_touch_rank_role(guild, role):
                continue
            try:
                await member.add_roles(role, reason=reason)
            except discord.HTTPException:
                logger.warning(
                    "Failed to grant rank role %s to %s in guild %s", role_id, member.id, guild.id, exc_info=True
                )
        remove = [
            role
            for role_id in to_remove
            if (role := guild.get_role(role_id)) is not None and self._may_touch_rank_role(guild, role)
        ]
        if remove:
            try:
                await member.remove_roles(*remove, reason=reason)
            except discord.HTTPException:
                logger.warning("Failed to remove rank role(s) from %s in guild %s", member.id, guild.id, exc_info=True)

    def _may_touch_rank_role(self, guild: discord.Guild, role: discord.Role) -> bool:
        """Whether the bot may grant or remove the rank role ``role``, warning once per (guild, role) if not."""
        key = (guild.id, role.id)
        if (reason := rank_grant_block_reason(role)) is not None:
            if key not in self._warned_role_ids:
                logger.warning("Rank role %s in guild %s can't be synced: %s", role.id, guild.id, reason)
                self._warned_role_ids.add(key)
            return False
        self._warned_role_ids.discard(key)
        return True

    def _resolve_grantable_role(self, guild: discord.Guild, role_id: int) -> discord.Role | None:
        """``role_id``'s role if the bot may grant it, warning once per (guild, role) otherwise."""
        key = (guild.id, role_id)
        role = guild.get_role(role_id)
        if role is None:
            if key not in self._warned_role_ids:
                logger.warning("Configured link role %s in guild %s no longer exists", role_id, guild.id)
                self._warned_role_ids.add(key)
            return None
        if (reason := grant_block_reason(role)) is not None:
            if key not in self._warned_role_ids:
                logger.warning("Link role %s in guild %s is no longer safe to grant: %s", role_id, guild.id, reason)
                self._warned_role_ids.add(key)
            return None
        self._warned_role_ids.discard(key)
        return role

    # --- Role resets (site account deletion) -------------------------------------------------------------------

    async def _process_role_resets(self, guild: discord.Guild, config: GuildConfigSchema) -> None:
        """Strip every manageable role from, and re-gate, each member with a pending role reset.

        A pending reset is a member who deleted their site account via ``DELETE /api/me``: they keep nothing but
        the gate role, (re)granted right here rather than waiting for the next tick. Other API errors go to
        ``_sync_loop``, which retries next tick.
        """
        try:
            resets: list[RoleResetCandidate] = await self.bot.api.list_role_resets(guild.id)
        except NotFoundError:
            # member-links already answered for this guild, so this is an API from before the route, mid rolling
            # deploy, not "not the site guild". Letting it reach _sync_loop would switch link roles off for good.
            logger.warning("Role resets aren't available from the API yet for guild %s", guild.id)
            return
        if not resets:
            return
        gate_role = (
            self._resolve_grantable_role(guild, config.gate_role_id) if config.gate_role_id is not None else None
        )
        for reset in resets:
            await self._process_role_reset(guild, reset, gate_role)

    async def _process_role_reset(
        self, guild: discord.Guild, reset: RoleResetCandidate, gate_role: discord.Role | None
    ) -> None:
        member = guild.get_member(reset.discord_id)
        if member is None:
            await self._ack_role_reset(guild.id, reset.id)
            return
        remove_ids = plan_role_strip(member.roles, gate_role_id=gate_role.id if gate_role is not None else None)
        remove_roles = [role for role_id in remove_ids if (role := guild.get_role(role_id)) is not None]
        try:
            if remove_roles:
                await member.remove_roles(*remove_roles, reason="Site account deleted")
            if gate_role is not None:
                await member.add_roles(gate_role, reason="Site account deleted")
        except discord.HTTPException:
            logger.warning("Failed to reset roles for %s in guild %s", reset.discord_id, guild.id, exc_info=True)
            return
        await self._ack_role_reset(guild.id, reset.id)

    async def _ack_role_reset(self, guild_id: int, reset_id: UUID) -> None:
        try:
            await self.bot.api.ack_role_reset(guild_id, reset_id)
        except APIError:
            logger.warning("Failed to ack role reset %s in guild %s", reset_id, guild_id, exc_info=True)

    # --- Join / screening listeners ---------------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Apply the member's plan right away, unless they're still mid-screening."""
        if member.bot or member.pending:
            return
        await self._sync_member_now(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Apply the plan once a pending member clears screening, or the moment they're given NPC or Familiar."""
        if after.bot:
            return
        made_exempt = skips_ledger(after.roles) and not skips_ledger(before.roles)
        if made_exempt or completed_screening(before_pending=before.pending, after_pending=after.pending):
            await self._sync_member_now(after)

    async def _sync_member_now(self, member: discord.Member) -> None:
        guild = member.guild
        if guild.id in self._not_site_guild_ids:
            return
        try:
            config = await self.bot.configs.get(guild.id)
            if (
                config.linked_role_id is None
                and config.battlenet_role_id is None
                and config.gate_role_id is None
                and config.roster_role_id is None
            ):
                return
            links_by_discord_id = await self._fetch_links(guild.id)
        except NotFoundError:
            self._not_site_guild_ids.add(guild.id)
            return
        except APIError:
            logger.warning("Link role sync failed for %s in guild %s", member.id, guild.id, exc_info=True)
            return
        await self._apply_member(guild, member, config, links_by_discord_id)

    # --- /linkroles group ---------------------------------------------------------------------------------------

    @linkroles_group.command(name="site", description="Set (or clear) the role granted for signing in on the site.")
    @app_commands.describe(role="Role to grant on sign-in; omit to disable.")
    async def linkroles_site(
        self, interaction: discord.Interaction[SideQuestBot], role: discord.Role | None = None
    ) -> None:
        """Update ``linked_role_id`` after checking the invoker may configure it and the bot may grant it."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        if role is not None:
            reason = autorole_block_reason(interaction.user, role)
            if reason is not None:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        await interaction.client.configs.update(guild.id, GuildConfigUpdate(linked_role_id=role.id if role else None))
        message = f"Members who sign in will get {role.mention}." if role else "Site link role disabled."
        await interaction.response.send_message(message, ephemeral=True)

    @linkroles_group.command(name="battlenet", description="Set (or clear) the role granted for linking Battle.net.")
    @app_commands.describe(role="Role to grant for linking Battle.net; omit to disable.")
    async def linkroles_battlenet(
        self, interaction: discord.Interaction[SideQuestBot], role: discord.Role | None = None
    ) -> None:
        """Update ``battlenet_role_id`` after checking the invoker may configure it and the bot may grant it."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        if role is not None:
            reason = autorole_block_reason(interaction.user, role)
            if reason is not None:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        await interaction.client.configs.update(
            guild.id, GuildConfigUpdate(battlenet_role_id=role.id if role else None)
        )
        message = f"Members who link Battle.net will get {role.mention}." if role else "Battle.net link role disabled."
        await interaction.response.send_message(message, ephemeral=True)

    @linkroles_group.command(name="gate", description="Set (or clear) the role new members get until they sign in.")
    @app_commands.describe(role="Role to grant on join and remove on sign-in; omit to disable.")
    async def linkroles_gate(
        self, interaction: discord.Interaction[SideQuestBot], role: discord.Role | None = None
    ) -> None:
        """Update ``gate_role_id`` after checking the invoker may configure it and the bot may grant it."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        if role is not None:
            reason = autorole_block_reason(interaction.user, role)
            if reason is not None:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        await interaction.client.configs.update(guild.id, GuildConfigUpdate(gate_role_id=role.id if role else None))
        message = f"New members will get {role.mention} until they sign in." if role else "Gate role disabled."
        await interaction.response.send_message(message, ephemeral=True)

    @linkroles_group.command(
        name="roster", description="Set (or clear) the role granted once an officer confirms the member on the roster."
    )
    @app_commands.describe(role="Role to grant on roster confirmation; omit to disable.")
    async def linkroles_roster(
        self, interaction: discord.Interaction[SideQuestBot], role: discord.Role | None = None
    ) -> None:
        """Update ``roster_role_id`` after checking the invoker may configure it and the bot may grant it."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        if role is not None:
            reason = autorole_block_reason(interaction.user, role)
            if reason is not None:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        await interaction.client.configs.update(guild.id, GuildConfigUpdate(roster_role_id=role.id if role else None))
        message = f"Confirmed guild members will get {role.mention}." if role else "Roster role disabled."
        await interaction.response.send_message(message, ephemeral=True)

    # --- Confirm in guild (Discord-only confirm) -----------------------------------------------------------

    async def confirm_discord_member(
        self, interaction: discord.Interaction[SideQuestBot], target: discord.Member, clicker: discord.Member
    ) -> MemberLink | None:
        """Confirm ``target`` on the roster from Discord, creating their ``Member`` row if they have none.

        Builds ``profile`` the same way ``member_profiles``'s push does, then applies the resulting roster role
        right away rather than waiting for the next sync tick. Returns the resulting link on success, replying to
        ``interaction`` itself either way; ``None`` means the caller already has its answer from the reply sent here.
        """
        guild = target.guild
        request = DiscordRosterConfirmRequest(
            actor_discord_id=str(clicker.id), actor_name=clicker.display_name, profile=build_member_profile(target)
        )
        try:
            link = await self.bot.api.confirm_discord_member(guild.id, target.id, request)
        except NotFoundError:
            await interaction.followup.send("This isn't the site's guild.", ephemeral=True)
            return None
        except APIError as exc:
            if exc.status_code == HTTPStatus.FORBIDDEN:
                await interaction.followup.send("Only officers can confirm members.", ephemeral=True)
                return None
            logger.warning("Failed to confirm %s on the roster via Discord", target.id, exc_info=True)
            await interaction.followup.send("Couldn't reach the guild records; try again shortly.", ephemeral=True)
            return None
        config = await self.bot.configs.get(guild.id)
        await self._apply_member(guild, target, config, {target.id: link})
        await interaction.followup.send(f"{target.mention} is confirmed on the roster.", ephemeral=True)
        return link


@app_commands.context_menu(name="Confirm in guild")
@app_commands.guild_only()
async def confirm_in_guild(interaction: discord.Interaction[SideQuestBot], member: discord.Member) -> None:
    """User context-menu command: an officer confirms ``member`` on the roster without their ever signing in.

    Checked twice: here against the clicker's live Discord roles (``WEB_OFFICER_ROLE_IDS``), and again by the API
    against its own record of the clicker's roles, the same defense-in-depth as the signup notice Approve button.
    """
    await interaction.response.defer(ephemeral=True, thinking=True)
    clicker = interaction.user
    if member.bot or member.id == clicker.id or not isinstance(clicker, discord.Member):
        await interaction.followup.send("Pick another member.", ephemeral=True)
        return
    if not holds_any_role({role.id for role in clicker.roles}, _web_settings().OFFICER_ROLE_IDS):
        await interaction.followup.send("Only officers can confirm members.", ephemeral=True)
        return
    cog = interaction.client.get_cog("LinkRolesCog")
    if not isinstance(cog, LinkRolesCog):
        return
    await cog.confirm_discord_member(interaction, member, clicker)


async def setup(bot: SideQuestBot) -> None:
    """Register the cog and the Confirm in guild context-menu command."""
    bot.tree.add_command(confirm_in_guild)
    await bot.add_cog(LinkRolesCog(bot))
