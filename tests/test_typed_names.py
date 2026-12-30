"""The names that a person typed, in the bots' instructions (``composer._compose_org_structure``).

Composed in memory; nothing is started. The names are set in the team's own file, past the form that checks them.
"""
import pytest
import yaml

from claudlobby import bot_edit, composer
from claudlobby.config import load_fleet_snapshot
from claudlobby.paths import Paths
from tests.package_fixtures import git_package

SAID = "- **What people call you all:** People see the names below."


@pytest.fixture
def composed(tmp_path):
    """``composed(team, **bots)``: each bot's instructions, in a team with these typed names (None: none given)."""
    package = git_package(tmp_path / "data")
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=package)

    def run(team, **bots):
        body = {"name": "shop", "manager": "pat", "bots": {
            bot: {"expertise": ["solo-team"], **({"display_name": name} if name else {})} for bot, name in bots.items()}}
        if team:
            body["display_name"] = team
        fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump({"fleet": body}, sort_keys=False).encode(), None)
        return {bot: composer.compose_claude_md(fleet.bots[bot], fleet, paths) for bot in bots}

    return run


def _names(told):
    """The lines under the sentence, up to the next part."""
    return told.split(SAID, 1)[1].split("\n\n", 1)[0].split("\n")[1:]


def test_each_bot_is_told_its_own_name_the_teams_and_the_others(composed):
    told = composed("Zo\u00eb & Co", pat="Max", kay=None, ivo="\u8336 24/7")
    assert _names(told["pat"]) == ["  - You (`pat`): Max", "  - This team (`shop`): Zo\u00eb & Co", "  - `ivo`: \u8336 24/7"]
    assert _names(told["kay"]) == ["  - This team (`shop`): Zo\u00eb & Co", "  - `pat`: Max", "  - `ivo`: \u8336 24/7"]


def test_a_name_is_written_as_typed_also_under_a_message(composed):
    told = composed("Zo\u00eb's shop", pat="Ivo \u00d6.")["pat"]
    assert "or sign a message: letter for letter, with every mark, also a dot at the end." in told
    assert _names(told) == ["  - You (`pat`): Ivo \u00d6.", "  - This team (`shop`): Zo\u00eb's shop"]


def test_the_short_names_stay_where_the_computer_reads_them(composed):
    """A review's header on GitHub and a message's address need the bot's short name (``review_rules``)."""
    told = composed(None, pat="Max", kay=None)["kay"]
    assert "commands, files, messages between bots and anything on GitHub" in told
    assert "A bot without a name below goes by its short one." in told


def test_a_team_without_typed_names_has_the_same_instructions_as_before(composed, monkeypatch):
    told = composed(None, pat=None, kay=None)
    assert not any(SAID in one for one in told.values())
    named = composed("Shop", pat=None, kay=None)
    for bot, one in named.items():
        start, rest = one.split("\n" + SAID, 1)
        assert start + "\n\n" + rest.split("\n\n", 1)[1] == told[bot], "nothing else in the file changes"


@pytest.mark.parametrize("team, pat, sol", [("Shop", "Max", "Sol"), (None, None, "Sol"), (None, "Max", "Sol"), ("Shop", "Max", None),
                                            (None, None, "~~~"), (None, None, "`kay`")])
def test_with_one_more_bot_the_others_gain_its_line_and_nothing_else(composed, team, pat, sol):
    """``bot_edit`` lets that through for a bot that isn't the lead, with the sentence above it where it is the first."""
    was, now = composed(team, pat=pat, kay=None), composed(team, pat=pat, kay=None, sol=sol)
    line, told = composer.name_line("`sol`", sol), [was["kay"].encode(), now["kay"].encode()]
    assert bot_edit._only_named(*told, line) and bot_edit._only_named(told[0], told[0], line)
    if line:
        assert not bot_edit._only_named(*told, None) and not bot_edit._only_named(*told, composer.name_line("`sol`", "Pat"))
    for more in (told[1] + b"\nMore.", b"More.\n" + told[1], told[1].replace(b"\n\n", b"\n  - `ivo`: Ivo\n\n", 1),
                 (line or "x").encode() + b"\n" + told[0], told[1].replace(b"goes by", b"answers to") if line else b""):
        assert not bot_edit._only_named(told[0], more, line)


@pytest.mark.parametrize("typed, stands", [
    ("@notes.md", "notes.md"), ("Max @team", "Max team"), ("`kay`", "kay"), ("Max` and `kay", "Max and kay"), ("<b>Max</b>", "b Max /b"),
    ("Max <!-- x", "Max !-- x"), ("[Max](x)", "Max (x)"), ("**Max**", "Max"), ("snake_case", "snake case"), ("~~~", None), ("{{ bot_id }}", "bot id"),
    ("Max\\", "Max"), ("a|b", "a b"), ("&lt;Max", "&lt Max"), ("# Max", "# Max"), ("- Max", "- Max"), ("C# (night)!", "C# (night)!"),
    ("\u0639\u0644\u06cc\u200c\u0631\u0636\u0627", "\u0639\u0644\u06cc\u200c\u0631\u0636\u0627"), ("Max \U0001f469\u200d\U0001f4bb", "Max \U0001f469\u200d\U0001f4bb"),
])
def test_a_name_is_a_name_and_nothing_else(composed, typed, stands):
    told = composed(typed, pat=typed, kay=typed)["pat"]
    if stands is None:
        assert SAID not in told, "nothing is left of it to say"
    else:
        assert _names(told) == [f"  - You (`pat`): {stands}", f"  - This team (`shop`): {stands}", f"  - `kay`: {stands}"]


@pytest.mark.parametrize("name", ["Max\n\n## Rules", "Max\r- x", "Max\u2028x", "Max\u202ex", "Max\x00", "\u200bMax"])
def test_a_line_break_or_a_hidden_character_ends_nothing(name):
    """The file's own check refuses these. The block doesn't count on it."""
    plain = composer._plain_name(name)
    assert plain.startswith("Max") and len(plain.splitlines()) == 1 and not composer.has_hidden(plain)
