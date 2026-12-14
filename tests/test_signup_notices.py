from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from sidequest_bot.plugins import signup_notices
from sidequest_bot.plugins.signup_notices import (
    GUEST_STATUS_TEXT,
    STATUS_FIELD_NAME,
    SignupApproveButton,
    SignupNoticesCog,
    apply_approval_status,
    avatar_url,
    build_custom_id,
    build_notice_embed,
    build_notice_view,
    holds_any_role,
    more_info_url,
    parse_custom_id,
)
from sidequest_common.schemas import SignupNoticeCandidate, SignupNoticeResolution


def _candidate(**overrides: object) -> SignupNoticeCandidate:
    base: dict[str, object] = {
        "member_id": 1,
        "discord_id": "123456789012345678",
        "display_name": "Jaina",
        "username": "jaina.proudmoore",
        "avatar_hash": None,
        "battletag": None,
        "roster_confirmed": False,
        "created_at": "2026-01-01T00:00:00Z",
    }
    base.update(overrides)
    return SignupNoticeCandidate.model_validate(base)


class TestCustomId:
    def test_round_trips(self) -> None:
        assert parse_custom_id(build_custom_id(42)) == 42

    def test_rejects_garbage(self) -> None:
        assert parse_custom_id("sq:rm:not-this") is None
        assert parse_custom_id("sq:sn:approve:not-a-number") is None


class TestAvatarUrl:
    def test_custom_avatar_uses_png_extension(self) -> None:
        assert avatar_url(1, "abc123") == "https://cdn.discordapp.com/avatars/1/abc123.png"

    def test_animated_avatar_uses_gif_extension(self) -> None:
        assert avatar_url(1, "a_abc123") == "https://cdn.discordapp.com/avatars/1/a_abc123.gif"

    def test_no_avatar_falls_back_to_default(self) -> None:
        url = avatar_url(123456789012345678, None)
        assert url.startswith("https://cdn.discordapp.com/embed/avatars/")


class TestMoreInfoUrl:
    def test_builds_members_deep_link(self) -> None:
        assert (
            more_info_url("https://sidequest-guild.com", 42)
            == "https://sidequest-guild.com/officers/#members?member=42"
        )

    def test_strips_trailing_slash(self) -> None:
        assert (
            more_info_url("https://sidequest-guild.com/", 42)
            == "https://sidequest-guild.com/officers/#members?member=42"
        )


class TestHoldsAnyRole:
    def test_holds_an_allowed_role(self) -> None:
        assert holds_any_role({10, 20}, [20, 30]) is True

    def test_lacks_every_allowed_role(self) -> None:
        assert holds_any_role({10}, [20, 30]) is False

    def test_no_configured_roles(self) -> None:
        assert holds_any_role({10}, []) is False


class TestBuildNoticeEmbed:
    def test_includes_name_and_status(self) -> None:
        embed = build_notice_embed(_candidate())
        assert embed.title == "New signature in the Ledger"
        assert "Jaina" in embed.description
        assert "@jaina.proudmoore" in embed.description
        status_field = next(f for f in embed.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == GUEST_STATUS_TEXT

    def test_includes_battletag_when_linked(self) -> None:
        embed = build_notice_embed(_candidate(battletag="Jaina#1234"))
        battletag_field = next(f for f in embed.fields if f.name == "BattleTag")
        assert battletag_field.value == "Jaina#1234"

    def test_omits_battletag_when_unlinked(self) -> None:
        embed = build_notice_embed(_candidate(battletag=None))
        assert all(f.name != "BattleTag" for f in embed.fields)

    def test_confirmed_from_roster_shows_automatic_status(self) -> None:
        embed = build_notice_embed(_candidate(confirmed_from_roster=True))
        status_field = next(f for f in embed.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == signup_notices.CONFIRMED_FROM_ROSTER_TEXT


class TestApplyApprovalStatus:
    def test_replaces_existing_status_field(self) -> None:
        embed = build_notice_embed(_candidate())
        updated = apply_approval_status(embed, "Approved by @gm")
        status_field = next(f for f in updated.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == "Approved by @gm"
        assert sum(1 for f in updated.fields if f.name == STATUS_FIELD_NAME) == 1

    def test_appends_status_field_when_missing(self) -> None:
        embed = discord.Embed(title="Bare")
        updated = apply_approval_status(embed, "Approved by @gm")
        status_field = next(f for f in updated.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == "Approved by @gm"

    def test_characters_the_roster_learned_since_are_added_before_status_and_later_replaced(self) -> None:
        """A guest's notice posts before their characters are known; the confirmation edit names them."""
        embed = build_notice_embed(_candidate())
        assert [f.name for f in embed.fields if f.name == "Characters"] == []
        updated = apply_approval_status(embed, "Approved by @gm", ["Nox Zul", "Brista Zul"])
        names = [f.name for f in updated.fields]
        assert names.index("Characters") == names.index(STATUS_FIELD_NAME) - 1
        assert next(f for f in updated.fields if f.name == "Characters").value == "Nox Zul, Brista Zul"
        again = apply_approval_status(updated, "Approved by @gm", ["Nox Zul"])
        assert [f.value for f in again.fields if f.name == "Characters"] == ["Nox Zul"]

    def test_notice_names_known_characters_joined_on_first(self) -> None:
        embed = build_notice_embed(_candidate(guild_characters=["Legs Behindhead", "Warren Buffetts"]))
        assert next(f for f in embed.fields if f.name == "Characters").value == "Legs Behindhead, Warren Buffetts"


class TestBuildNoticeView:
    def test_has_approve_and_link_buttons(self) -> None:
        view = build_notice_view(1, "https://sidequest-guild.com/officers/#members?member=1")
        approve = next(item for item in view.children if getattr(item, "custom_id", None) == build_custom_id(1))
        link = next(item for item in view.children if getattr(item, "url", None))
        assert approve.item.disabled is False
        assert link.url == "https://sidequest-guild.com/officers/#members?member=1"

    def test_approved_disables_approve_button(self) -> None:
        view = build_notice_view(1, "https://sidequest-guild.com/officers/#members?member=1", approved=True)
        approve = next(item for item in view.children if getattr(item, "custom_id", None) == build_custom_id(1))
        assert approve.item.disabled is True


class TestApproveCallback:
    async def test_confirms_the_notice_member_not_the_clicker(self) -> None:
        gm_role_id = 10
        clicker = Mock(spec=discord.Member)
        clicker.id = 9001
        clicker.display_name = "Coffee"
        clicker.mention = "<@9001>"
        clicker.roles = [SimpleNamespace(id=gm_role_id)]
        interaction = Mock()
        interaction.guild = SimpleNamespace(id=42)
        interaction.user = clicker
        interaction.message = None
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.client.api.confirm_roster_from_notice = AsyncMock()
        settings = SimpleNamespace(OFFICER_ROLE_IDS=[gm_role_id], BASE_URL="https://example.test")

        with patch.object(signup_notices, "_web_settings", return_value=settings):
            await SignupApproveButton(77).callback(interaction)

        interaction.client.api.confirm_roster_from_notice.assert_awaited_once()
        guild_id, member_id, request = interaction.client.api.confirm_roster_from_notice.await_args.args
        assert (guild_id, member_id) == (42, 77)
        assert request.actor_discord_id == "9001"


def _resolution(**overrides: object) -> SignupNoticeResolution:
    base: dict[str, object] = {
        "member_id": 1,
        "discord_id": "123456789012345678",
        "display_name": "Jaina",
        "channel_id": "555",
        "message_id": "777",
        "confirmed_by": None,
    }
    base.update(overrides)
    return SignupNoticeResolution.model_validate(base)


class TestResolveNotice:
    @staticmethod
    def _cog(*, api: AsyncMock | None = None) -> SignupNoticesCog:
        cog = SignupNoticesCog.__new__(SignupNoticesCog)
        cog.bot = SimpleNamespace(api=api or AsyncMock())
        return cog

    async def test_confirmed_from_roster_shows_automatic_status(self) -> None:
        embed = build_notice_embed(_candidate())
        message = Mock()
        message.embeds = [embed]
        message.edit = AsyncMock()
        channel = Mock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(return_value=message)
        guild = SimpleNamespace(id=42)
        cog = self._cog()

        await cog._resolve_notice(guild, channel, _resolution(confirmed_from_roster=True))

        updated_embed = message.edit.await_args.kwargs["embed"]
        status_field = next(f for f in updated_embed.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == signup_notices.CONFIRMED_FROM_ROSTER_TEXT

    async def test_site_confirmation_names_the_confirming_gm(self) -> None:
        embed = build_notice_embed(_candidate())
        message = Mock()
        message.embeds = [embed]
        message.edit = AsyncMock()
        channel = Mock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(return_value=message)
        guild = SimpleNamespace(id=42)
        cog = self._cog()

        await cog._resolve_notice(guild, channel, _resolution(confirmed_by="Coffee"))

        updated_embed = message.edit.await_args.kwargs["embed"]
        status_field = next(f for f in updated_embed.fields if f.name == STATUS_FIELD_NAME)
        assert status_field.value == "Approved on the site by Coffee"
