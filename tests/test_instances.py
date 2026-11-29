"""Matching a hotfix post's instance bullet names to the instance posts they cover."""

from sidequest_bot.lib.instances import DUNGEONS_HIGH, DUNGEONS_LOW, GUIDE_URLS, resolve_instances


class TestResolveInstances:
    def test_exact_name_matches_itself(self) -> None:
        assert resolve_instances("Uldaman") == ("Uldaman",)

    def test_curly_apostrophe_matches_straight_one(self) -> None:
        assert resolve_instances("Onyxia\u2019s Lair") == ("Onyxia's Lair",)

    def test_leading_the_is_stripped(self) -> None:
        assert resolve_instances("The Deadmines") == ("The Deadmines",)
        assert resolve_instances("Deadmines") == ("The Deadmines",)

    def test_colon_dash_and_bare_separators_are_equivalent(self) -> None:
        assert resolve_instances("Dire Maul: East") == ("Dire Maul: East",)
        assert resolve_instances("Dire Maul - East") == ("Dire Maul: East",)
        assert resolve_instances("Dire Maul East") == ("Dire Maul: East",)

    def test_dire_maul_alone_fans_out_to_every_wing(self) -> None:
        assert resolve_instances("Dire Maul") == ("Dire Maul: East", "Dire Maul: West", "Dire Maul: North")

    def test_scarlet_monastery_alone_fans_out_to_every_wing(self) -> None:
        assert resolve_instances("Scarlet Monastery") == (
            "Scarlet Monastery: Graveyard",
            "Scarlet Monastery: Library",
            "Scarlet Monastery: Armory",
            "Scarlet Monastery: Cathedral",
        )

    def test_blackrock_spire_alone_fans_out_to_lower_and_upper(self) -> None:
        assert resolve_instances("Blackrock Spire") == ("Lower Blackrock Spire", "Upper Blackrock Spire")

    def test_temple_of_atal_hakkar_is_sunken_temple(self) -> None:
        assert resolve_instances("Temple of Atal'Hakkar") == ("Sunken Temple",)
        assert resolve_instances("Sunken Temple") == ("Sunken Temple",)

    def test_onyxia_alone_is_onyxias_lair(self) -> None:
        assert resolve_instances("Onyxia") == ("Onyxia's Lair",)

    def test_stormwind_stockade_and_stockade_are_the_stockade(self) -> None:
        assert resolve_instances("Stormwind Stockade") == ("The Stockade",)
        assert resolve_instances("Stockade") == ("The Stockade",)

    def test_unknown_name_resolves_to_nothing(self) -> None:
        assert resolve_instances("Shen'dralas") == ()
        assert resolve_instances("Warchief's Blessing") == ()


def test_every_dungeon_has_a_guide_and_no_raid_does_yet() -> None:
    assert set(GUIDE_URLS) == set(DUNGEONS_LOW + DUNGEONS_HIGH)
    assert all(url.startswith("https://sidequest-guild.com/dungeons/") for url in GUIDE_URLS.values())
