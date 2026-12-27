"""What ``bot create`` tells the operator to do next: the printed commands, typed as they are, are ones this computer
takes in its state now. The computer is tests/no_team_start.py's."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import subprocess

import pytest
import yaml

from claudlobby import context, git_update as updater
from claudlobby.standalone import resources
from claudlobby.__main__ import main
from claudlobby.commands import scaffolding
from claudlobby.git_update import read_update
from claudlobby.standalone.installation import _update_route
from claudlobby.paths import Paths
from tests.package_fixtures import source_package
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import DESIGNER as WRITER, _in_use, _second
from tests.test_first_team_prepared_first import _new
from tests.test_newbot import FLEET_WITH_BOTS

SKILL = Path(__file__).resolve().parents[1] / "library/skills/add-bot/SKILL.md"
DESIGNER = ["--name", "designer", "--expertise", "local-project"]


def _typed(case, capsys, *argv):
    """The command as a person types it, with --json: its exit code and its answer. The program that takes it is the one
    the installed launcher picks."""
    program = updater.main if _update_route(list(argv)) else main
    code = program(["--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def _create(case, capsys, team, *more):
    return _typed(case, capsys, "--root", str(case.root), "--fleet", team, "bot", "create", *DESIGNER, *more, "--yes")


def _installed(case, monkeypatch):
    for owner in (context, resources):
        monkeypatch.setattr(owner, "get_resources", lambda **_: case.package(case.target))
    monkeypatch.setattr(updater, "__file__", str(case.installation.bin / "update.py"))


def _printed(answer):
    """The commands among the printed lines, which are the indented ones."""
    return [line.strip() for line in answer["data"]["next_step"].splitlines() if line.startswith("  ")]


def _in_the_skill(case, commands, **placeholders):
    """The add-bot skill hands out the same commands, with a placeholder for each value."""
    values = {**placeholders, "claudlobby ": f"{case.installation.bin}/claudlobby ", "<data-root>": str(case.root)}
    for command in commands:
        for name, value in values.items():
            command = command.replace(value, name)
        assert f"\n{command}\n" in SKILL.read_text(), command


def _refused(case, capsys, team, file, message, hint=None):
    """`bot create` writes nothing, and says why and what to do instead."""
    before = file.read_bytes()
    code, answer = _create(case, capsys, team, "--name", "another")
    assert code == 4 and message in answer["error"]["message"], answer
    assert hint in answer["error"]["hint"] if hint else not answer["error"]["hint"], answer
    assert file.read_bytes() == before


def _bot_add(case, capsys, tmp_path, team):
    """What a refusal names for a team that has started: its own command takes the bot."""
    (tmp_path / "writer.yaml").write_text(yaml.safe_dump({**WRITER, "name": "writer"}))
    code, answer = _typed(case, capsys, "--root", str(case.root), "--fleet", team, "bot", "add", "--config",
                          str(tmp_path / "writer.yaml"))
    assert code == 0 and answer["data"]["review"], answer


def test_on_a_computer_where_nothing_started_they_start_the_team(tmp_path, monkeypatch, capsys):
    case, _prepare = _new(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    file = case.root / "local/web-app/fleet.yaml"
    code, answer = _create(case, capsys, "web-app")
    setup, start = commands = _printed(answer)
    assert code == 0 and answer["data"]["written"]
    _in_the_skill(case, commands, **{"<fleet.yaml>": str(file), "<native-directory>": "NATIVE_DIRECTORY",
                                     "--fleet <name>": "--fleet web-app"})
    code, answer = _typed(case, capsys, *shlex.split(setup.replace("NATIVE_DIRECTORY", str(case.directory)))[1:])
    assert (code, answer["data"]["dispatch"], case.dispatches) == (0, "prepared", [])
    # The prepared start refuses once the team's file changes, so nothing is written now.
    _refused(case, capsys, "web-app", file, "A start on this computer is not finished", "claudlobby host update status")
    # Nor from a checkout of the source, which belongs to no installation.
    with monkeypatch.context() as patch:
        patch.setattr(context, "get_resources", lambda **_: source_package())
        _refused(case, capsys, "web-app", file, "belongs to another installation", "the claudlobby of that installation")
    assert _typed(case, capsys, *shlex.split(start)[1:])[0] == 0 and len(case.dispatches) == 1
    _refused(case, capsys, "web-app", file, "A start on this computer is not finished", "run bot create again")
    assert case.run_job()["phase"] == "done"
    assert "\n    designer:\n" in read_update(case.installation)["candidate_config"]["fleets"]["web-app"]["fleet"]
    _refused(case, capsys, "web-app", file, "The team web-app already runs", "bot add --config FILE")
    _bot_add(case, capsys, tmp_path, "web-app")


def test_on_a_computer_that_runs_they_add_the_team_with_all_it_brings(tmp_path, monkeypatch, capsys):
    case = _in_use(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    (path, content), = _second(case).items()
    file = Path(path)
    file.parent.mkdir()
    file.write_bytes(content)
    code, answer = _create(case, capsys, "docs-site", "--voice-text", "Speak calmly.")
    move, plan = commands = _printed(answer)
    assert code == 0
    _in_the_skill(case, commands, **{"<team-folder>/fleet.yaml <file>": f"{file} FILE", "--config <file>": "--config FILE"})
    # Left where it is, no command takes the team in.
    assert _typed(case, capsys, *shlex.split(plan.replace("FILE", str(file)))[1:])[0] == 4
    outside = tmp_path / "docs site.yaml"
    subprocess.run(move.replace("FILE", shlex.quote(str(outside))), shell=True, check=True)
    argv = shlex.split(plan.replace("FILE", shlex.quote(str(outside))))[1:]
    code, answer = _typed(case, capsys, *argv)
    assert (code, answer["data"]["uses"]) == (0, ["library"]), answer
    assert _typed(case, capsys, *argv, "--start", answer["data"]["review"])[0] == 0
    # Written now, the bot would be missing from this start, and every later update would refuse it.
    _refused(case, capsys, "docs-site", file, "A start on this computer is not finished", "run bot create again")
    assert case.run_job()["phase"] == "done"
    assert "Speak calmly." in (file.parent / "runtime/bots/designer/CLAUDE.md").read_text()


@pytest.mark.parametrize("runs", [False, True])
@pytest.mark.parametrize("place", ["", "local/crew", "local/group/crew", "../vault/crew"])
def test_a_team_that_lies_elsewhere_is_brought_to_its_place_first(tmp_path, runs, place):
    root = tmp_path / "data root"  # a space, so that the commands are ones to paste
    paths = Paths(root, package=source_package(), fleet_dir=(root / place).resolve() if place else None)
    lines = scaffolding._next_step(paths, "crew", runs)
    file = root / "local/crew/fleet.yaml"
    first = shlex.split(next(line for line in lines if line.startswith("  ")))
    assert str(file) in first
    said = [line for line in lines if line.startswith(f"Then move the team to {file.parent}")]
    assert len(said) == (place != "local/crew")
    assert not runs or f"a new file of your own, outside {root}." in lines[-1]
    # Voices of before they moved into library/: a start of the team wouldn't find them beside the file.
    assert not any("voices" in line for line in lines)
    paths.legacy_overlay_voices.mkdir(parents=True)
    assert any(str(file.parent / "library/voices") in line for line in scaffolding._next_step(paths, "crew", runs))
    if said:  # The .env in the data root is every team's, and stays.
        assert "library" in said[0] and "projects.yaml" in said[0] and (".env" in said[0]) == bool(place)


def test_where_it_would_do_harm_nothing_is_written(tmp_path, monkeypatch, capsys):
    case, _prepare = _new(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    file, state = case.root / "local/web-app/fleet.yaml", case.root / "state"
    # It may be a team that runs, whose folder must not be touched.
    (state / "config.json").write_text("{")
    _refused(case, capsys, "web-app", file, "can't take in a team as it is: ")
    with monkeypatch.context() as patch:
        patch.setattr(context, "get_resources", lambda **_: source_package())
        _refused(case, capsys, "web-app", file, "belongs to another installation", "the claudlobby of that installation")
    (state / "config.json").unlink()
    (state / "selected-release.json").write_text("{}")
    _refused(case, capsys, "web-app", file, "an older kind of installation", "Converting an existing sealed host")
    (state / "selected-release.json").unlink()
    # What a first start refuses, for the reason it gives itself.
    for left in ("restored-backup.json", "activations", "migrations"):
        (state / left).mkdir()
        _refused(case, capsys, "web-app", file, "initialization refuses existing activation or recovery evidence")
        (state / left).rmdir()
    with monkeypatch.context() as patch:
        other = {"phase": "prepare", "initialization_scope": {"manifests": [str(case.root / "local/other/fleet.yaml")]}}
        patch.setattr(updater, "read_update", lambda _installation: other)
        _refused(case, capsys, "web-app", file, "A start on this computer is not finished", "claudlobby host update status")
    assert "## Converting an existing sealed host" in (SKILL.parents[3] / "documentation/fleet-update-lifecycle.md").read_text()
    assert _typed(case, capsys, "--root", str(case.root), "host", "update", "status")[0] != 2  # what no parser takes


def test_from_a_checkout_the_installation_comes_first(tmp_path, monkeypatch, capsys):
    root = tmp_path / "root"
    root.mkdir()
    file = root / "fleet.yaml"
    file.write_text(FLEET_WITH_BOTS)
    argv = ["--root", str(root), "bot", "create", *DESIGNER, "--yes"]
    assert main(argv) == 0
    shown = capsys.readouterr().out
    assert f"{root} has no installation yet." in shown and f"\n  claudlobby --root {root} --fleet test fleet setup " in shown
    before = file.read_bytes()
    (root / "state").mkdir()
    (root / "state/runtime-use.lock").touch()  # What step 1 leaves.
    assert main([*argv[:-1], "--name", "another", "--yes"]) == 4
    assert f"{root} belongs to another installation" in capsys.readouterr().err and file.read_bytes() == before


@pytest.mark.parametrize("there", [".env", "nothing"])
def test_without_the_teams_file_it_says_where_that_belongs(tmp_path, monkeypatch, capsys, there):
    """The getting-started guide has the keys written first, and lets the team's file lie anywhere."""
    case, _prepare = _new(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    file = case.root / "local/web-app/fleet.yaml"
    team = file.read_bytes()
    file.unlink()
    if there == ".env":
        (file.parent / ".env").touch()
    else:
        file.parent.rmdir()
    code, answer = _create(case, capsys, "web-app")
    assert code == 4 and str(file.parent) in answer["error"]["message"], answer
    assert "local/TEAM/fleet.yaml in the data root" in answer["error"]["hint"] and not file.exists()
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(team)
    assert _create(case, capsys, "web-app")[0] == 0


def test_what_changes_while_a_person_answers_is_seen(tmp_path, monkeypatch, capsys):
    case, _prepare = _new(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    file = case.root / "local/web-app/fleet.yaml"
    before = file.read_bytes()

    def answer(_question):
        (case.root / "state/config.json").write_text("{")
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr("sys.stdin", type("Terminal", (), {"isatty": staticmethod(lambda: True)})())
    assert main(["--root", str(case.root), "--fleet", "web-app", "bot", "create", *DESIGNER]) == 4
    assert "can't take in a team as it is" in capsys.readouterr().err
    assert file.read_bytes() == before and not file.with_suffix(".yaml.bak").exists()
    # And before it asks anything: a dry run, which never comes to the write, says so too.
    assert main(["--root", str(case.root), "--fleet", "web-app", "bot", "create", *DESIGNER, "--dry-run"]) == 4


@pytest.mark.parametrize("name", ["x; touch HACK", "../out", 2024, ""])
def test_a_name_that_no_start_takes_is_refused(tmp_path, monkeypatch, capsys, name):
    file = tmp_path / "root/fleet.yaml"
    file.parent.mkdir()
    team = yaml.safe_load(FLEET_WITH_BOTS)
    team["fleet"]["name"] = name
    file.write_text(yaml.safe_dump(team))
    before = file.read_bytes()
    code = main(["--root", str(file.parent), "--json", "bot", "create", *DESIGNER, "--yes"])
    answer = json.loads(capsys.readouterr().out)
    assert code == 4 and "No team starts under the name" in answer["error"]["message"], answer
    assert file.read_bytes() == before


def test_a_person_reads_the_same_lines_and_a_dry_run_names_no_command(tmp_path, monkeypatch, capsys):
    case, _prepare = _new(tmp_path, monkeypatch)
    _installed(case, monkeypatch)
    argv = ["--root", str(case.root), "--fleet", "web-app", "bot", "create", *DESIGNER]
    assert main([*argv, "--dry-run"]) == 0
    shown = capsys.readouterr().out
    assert "dry run: no source written." in shown and "host update" not in shown and "fleet setup" not in shown
    assert main([*argv, "--yes"]) == 0
    shown = capsys.readouterr().out
    assert f"/claudlobby --root {case.root} host update continue\n" in shown and " fleet setup --config " in shown
