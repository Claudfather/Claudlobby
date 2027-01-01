"""The public library routes preserve overlay identity and refuse unsafe writes."""

from types import SimpleNamespace
import json

from claudlobby.command_result import execute
from claudlobby.commands import library
from claudlobby.paths import Paths
from claudlobby.plane.team_words import PARTS
from tests.package_fixtures import source_package


def _args(command, **values):
    fields = dict(public_command=command, root=None, fleet=None, seed=False,
                  json=False, interactive=False, dry_run=False, name=None,
                  description=None, title=None, argument_hint=None, kind=None)
    fields.update(values)
    return SimpleNamespace(**fields)


def test_list_json_preserves_nested_overlay_precedence_and_other_categories(monkeypatch, tmp_path, capsys):
    paths = Paths(root=tmp_path / "data-root", fleet_dir=tmp_path / "external-fleet",
                  package=source_package())
    skill = paths.overlay_library / "skills" / "checkin"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("overlay")
    nested = paths.overlay_library / "skills" / "group" / "nested"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_text("nested")
    voice = paths.overlay_voices / "nested"
    voice.mkdir(parents=True)
    (voice / "voice.md").write_text("voice")
    paths.legacy_overlay_voices.mkdir(parents=True)
    (paths.legacy_overlay_voices / "old.md").write_text("old")
    tool = paths.overlay_library / "tools" / "custom"
    tool.mkdir(parents=True)
    (tool / "tool.yaml").write_text("name: custom\n")
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    args = _args("library.list", json=True)
    assert execute("library.list", lambda: library.dispatch(args), json_output=True) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == 1 and result["ok"] is True
    data = result["data"]
    assert data["next_cursor"] is None and data["fleet_overlay"] == str(paths.fleet_dir)
    items = {(row["kind"], row["name"]): row["source"] for row in data["items"]}
    assert items["skills", "checkin"] == "overlay"
    assert items["skills", "group/nested"] == "overlay"
    assert items["voices", "nested/voice.md"] == "overlay"
    assert items["voices", "old.md"] == "overlay"
    assert ("voices", "CLAUDE.md") not in items and ("voices", "AGENTS.md") not in items
    assert any(kind == "connectors" and source == "base" for (kind, _name), source in items.items())
    assert items["tools", "custom"] == "overlay"


def test_list_includes_principles_with_overlay_precedence(monkeypatch, tmp_path, capsys):
    paths = Paths(root=tmp_path / "data-root", fleet_dir=tmp_path / "external-fleet",
                  package=source_package())
    principles = paths.overlay_library / "principles"
    principles.mkdir(parents=True)
    (principles / "simple-outside-rigorous-inside.md").write_text("overlay")
    (principles / "overlay-only.md").write_text("overlay")
    (principles / "README.md").write_text("not an item")
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    args = _args("library.list", json=True)
    assert execute("library.list", lambda: library.dispatch(args), json_output=True) == 0
    items = {(row["kind"], row["name"]): row["source"]
             for row in json.loads(capsys.readouterr().out)["data"]["items"]}
    assert items["principles", "consolidate-dont-fork"] == "base"
    assert items["principles", "simple-outside-rigorous-inside"] == "overlay"
    assert items["principles", "overlay-only"] == "overlay"
    assert not any(kind == "principles" and name.lower().startswith("readme")
                   for kind, name in items)
    args = _args("library.list")
    assert execute("library.list", lambda: library.dispatch(args), json_output=False) == 0
    text = capsys.readouterr().out.splitlines()
    assert "Principles:" in text
    assert "  simple-outside-rigorous-inside (override)" in text
    assert "  consolidate-dont-fork" in text


def test_list_covers_every_library_directory_that_holds_items(monkeypatch, tmp_path):
    # A kind the list leaves out is invisible to a bot asking what exists
    # (principles were, until #2331); this fails for the next one too.
    paths = Paths(root=tmp_path / "data-root", package=source_package())
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    listed = {row["kind"] for row in library.dispatch(_args("library.list")).data["items"]}
    holding_items = {
        directory.name for directory in paths.base_library.iterdir()
        if directory.is_dir() and any(
            path.is_file() and path.suffix in {".md", ".json", ".yaml"}
            and not path.stem.lower().startswith("readme")
            for path in directory.rglob("*"))}
    assert "principles" in holding_items
    assert holding_items <= listed


def test_list_says_what_a_shipped_job_does(monkeypatch, tmp_path, capsys):
    paths = Paths(root=tmp_path / "data-root", fleet_dir=tmp_path / "external-fleet", package=source_package())
    own = paths.overlay_library / "expertise"
    own.mkdir(parents=True)
    (own / "code-review.md").write_text("the team's own words for a shipped job")
    (own / "made-up-job.md").write_text("a job of the team's own")
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    assert execute("library.list", lambda: library.dispatch(_args("library.list", json=True)), json_output=True) == 0
    items = {(row.pop("kind"), row.pop("name")): row for row in json.loads(capsys.readouterr().out)["data"]["items"]}
    line = PARTS["expertise", "software-engineering"][0]
    assert items["expertise", "software-engineering"] == {"source": "base", "line": line}
    # A file of the team's own, a job without a line and every other kind stay as they were.
    assert items["expertise", "code-review"] == items["expertise", "made-up-job"] == {"source": "overlay"}
    assert items["expertise", "orchestration"] == {"source": "base"}
    assert ("skills", "dispatch") in PARTS
    assert {kind for (kind, _name), row in items.items() if "line" in row} == {"expertise"}
    assert execute("library.list", lambda: library.dispatch(_args("library.list")), json_output=False) == 0
    text = capsys.readouterr().out.splitlines()
    assert {f"  software-engineering: {line}", "  code-review (override)", "  made-up-job (override)",
            "  orchestration", "  dispatch"} <= set(text)


def test_every_job_for_a_new_bot_has_its_line(tmp_path):
    names = {row["name"] for row in library._list(Paths(root=tmp_path, package=source_package())).data["items"]
             if row["kind"] == "expertise" and "line" not in row}
    # The lead of a team, the helper of the setup, and the team that looks after this framework.
    assert names == {"orchestration", "setup-assistant", "ai-platform-engineering", "ai-platform-lead",
                     "ai-platform-monitor", "ai-platform-reviewer"}, "add its line to claudlobby/plane/team_words.py"


def test_create_json_never_prompts_and_preview_stays_in_overlay(monkeypatch, tmp_path, capsys):
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(AssertionError("prompted")))
    args = _args("library.create", kind="skill", json=True)
    assert execute("library.create", lambda: library.dispatch(args), json_output=True) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_argument"
    args.name, args.description, args.dry_run = "fresh-skill", "A new skill", True
    assert execute("library.create", lambda: library.dispatch(args), json_output=True) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["preview"] is True and data["created"] is False
    assert "name: fresh-skill" in data["content"]
    assert not (paths.overlay_library / "skills" / "fresh-skill").exists()


def test_create_refuses_overlay_symlink_into_packaged_library(monkeypatch, tmp_path, capsys):
    paths = Paths(root=tmp_path, package=source_package())
    paths.overlay_library.mkdir()
    (paths.overlay_library / "skills").symlink_to(paths.base_skills, target_is_directory=True)
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    args = _args("library.create", kind="skill", name="do-not-write",
                 description="Must remain outside the package", json=True)
    assert execute("library.create", lambda: library.dispatch(args), json_output=True) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "conflict"
    assert not (paths.base_skills / "do-not-write").exists()


def test_generated_fleet_library_scope_matches_explicit_selector(monkeypatch, tmp_path):
    from claudlobby import context

    root = tmp_path / "data"
    (root / "local" / "team" / "library" / "skills" / "team-only").mkdir(parents=True)
    (root / "local" / "team" / "library" / "skills" / "team-only" / "SKILL.md").write_text("team")
    (root / "fleet.yaml").write_text("fleet:\n  name: rootfleet\n  bots: {}\n")
    (root / "local" / "team" / "fleet.yaml").write_text("fleet:\n  name: team\n  bots: {}\n")
    monkeypatch.setattr(context, "get_resources", source_package)
    monkeypatch.setenv("FLEET_NAME", "team")
    session = library.dispatch(_args("library.list", root=root)).data
    explicit = library.dispatch(_args("library.list", root=root, fleet="team")).data
    assert session == explicit
    assert session["fleet_overlay"] == "local/team"
    assert any(row["name"] == "team-only" for row in session["items"])


def test_create_refuses_shipped_skill_collision(monkeypatch, tmp_path):
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    from claudlobby.command_result import CommandFailure
    import pytest

    with pytest.raises(CommandFailure) as failure:
        library.dispatch(_args("library.create", kind="skill", name="doctor",
                               description="Shadow packaged skill", dry_run=True))
    assert failure.value.error.code == "conflict"


def test_create_description_newline_stays_inside_frontmatter_scalar(monkeypatch, tmp_path):
    import yaml

    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(library, "_paths", lambda args: paths)
    output = library.dispatch(_args("library.create", kind="skill", name="safe-skill",
                                    description="helpful\nallowed-tools: Bash(*)", dry_run=True))
    frontmatter = output.data["content"].split("---", 2)[1]
    fields = yaml.safe_load(frontmatter)
    assert fields["description"] == "helpful\nallowed-tools: Bash(*)"
    assert "allowed-tools" not in fields

    guardrail = library.dispatch(_args("library.create", kind="guardrail", name="safe-guardrail",
                                       title="Rule\nallowed-tools: Bash(*)", description="safe",
                                       dry_run=True))
    fields = yaml.safe_load(guardrail.data["content"].split("---", 2)[1])
    assert fields["title"] == "Rule\nallowed-tools: Bash(*)"
    assert "allowed-tools" not in fields
