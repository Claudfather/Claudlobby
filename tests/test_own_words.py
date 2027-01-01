"""What a person writes as a mission or a job is text in the bot's instructions (``composer._own_words``).

Composed in memory; nothing is started.
"""
import pytest
import yaml

from claudlobby import composer
from claudlobby.config import load_fleet_snapshot
from claudlobby.paths import Paths
from tests.package_fixtures import git_package

ORDINARY = ["Grow the store.", "  Grow the store. \n", "# Shop\n\n- `tea` & <b>mint</b>\n\n```\n12 < 30 -> yes\n```", "Zoë's 茶, 24/7 ~ $5!"]
SIGNS = ["Meet people at Tea@Home.", "@shop", "Tea <!-- mint", "<!-- tea\n\nmint", "``` @a ``` and ```` b", "~~~\n@a\n~~~"]


@pytest.fixture
def composed(tmp_path):
    """``composed(team, bot)``: the instructions of a bot in a team's own file, with these two missions."""
    package = git_package(tmp_path / "data")
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=package)

    def run(team, bot):
        content = yaml.safe_dump({"fleet": {"name": "shop", "manager": "pat", "mission": team, "bots": {
            "pat": {"expertise": ["solo-team"], "mission": bot}}}}).encode()
        fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", content, None)
        return composer.compose_claude_md(fleet.bots["pat"], fleet, paths)

    return run


@pytest.mark.parametrize("text", ORDINARY)
def test_an_ordinary_text_stands_as_it_was_written_and_nothing_is_added(composed, text):
    line = "For all: " + text.strip().replace("\n", " ")
    told = composed(line, text)
    assert f"\n\n## Fleet Mission\n\n{line}\n" in told and f"\n\n## Mission\n\n{text.strip()}\n" in told
    template = (composer.Path(composer.__file__).parents[1] / "templates/claude.md.j2").read_text()
    assert template.count("| trim | own_words }}") == 2
    assert composer._own_words(text.strip()) == text.strip()


@pytest.mark.parametrize("text", SIGNS)
def test_a_text_with_signs_stands_whole_in_a_block_of_its_own(composed, monkeypatch, text):
    team = "For all: " + text.replace("\n", " ")
    told, blocks = composed(team, text), {one: composer._own_words(one) for one in (team, text)}
    for one, block in blocks.items():
        fence = block.split("\n", 1)[0]
        assert set(fence) == {"`"} and len(fence) >= 3 and fence not in one
        assert block == f"{fence}\n{one}\n{fence}" and f"\n\n{block}\n" in told
        told = told.replace(block, one)
    monkeypatch.setattr(composer, "_own_words", lambda text: text)
    assert told == composed(team, text), "nothing else in the file changes"


#: Texts that stand in a block of their own, and texts that stand as they were written.
IN_A_BLOCK = ["```", "``` tea", "~~~ mint", "Tea\n\n```\nmint", "~~~\nmint\n```", "````\nmint\n```",
              "   ```tea", "~~~\u2028~~~", "<pre>tea", "<SCRIPT", "<style>\n\nmint", "Tea\r```\rmint", "<?tea", "<!tea", "# Sell tea", "###", "[tea]: mint",
              "[te\\]a]: <mint and more> 'fresh'", "~~~\n~~~\xa0\nmint", "- tea\n  ```\n```", "<div>\n```\n\n```"]
AS_WRITTEN = ["Sell tea, `mint` too", "Say ``` when done", "``` tea ``` mint", "#tea", "[tea] mint", "<b>tea</b>", "<present> tea",
        "    ```", "```\nmint\n```", "~~~\nmint\n~~~~", "# Tea\n\nMint", "a < b",
        "[Draft]: sell tea to people who like it", "```\n<b>mint</b>\n``` \t"]


@pytest.mark.parametrize("text", IN_A_BLOCK)
def test_a_text_is_always_kept_to_its_own_part(composed, text):
    team = text.replace("\n", " ")
    told = composed(team, text)
    for words in (text.strip(), team.strip()):  # as the template puts them in
        assert f"\n\n{composer._own_words(words)}\n" in told
    assert composer._own_words(text.strip()) != text.strip()


@pytest.mark.parametrize("text", AS_WRITTEN)
def test_an_ordinary_text_needs_no_block(text):
    assert composer._own_words(text) == text


@pytest.mark.parametrize("file", sorted((composer.Path(composer.__file__).parents[1] / "examples/teams").glob("*/fleet.yaml")), ids=lambda path: path.parent.name)
def test_no_ready_made_team_needs_a_block(file):
    fleet = yaml.safe_load(file.read_bytes())["fleet"]
    texts = [str(one["mission"]).strip() for one in (fleet, *fleet["bots"].values()) if one.get("mission")]
    assert texts and [composer._own_words(text) for text in texts] == texts
