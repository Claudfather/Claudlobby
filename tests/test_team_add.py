"""``fleet add``: the plan a person approves, and what stops it (claudlobby/team_add.py)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update as updater, team_add
from claudlobby.standalone import resources
from claudlobby.command_result import CommandFailure
from claudlobby.commands import operator_context
from claudlobby.commands.fleet_add import fleet_add
from claudlobby.commands.releases import _config_current_drift
from claudlobby.team_add import TeamAddRefused, plan_team, start_team
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _bots, _config, _in_use, _second, _state
from tests.test_update_addition import _computer, _start, _stopped

FIRST = ["web-app/engineer", "web-app/lead", "web-app/reviewer"]
#: The computer replaces the operator gate; this is the real one.
GATE = operator_context.require_operator_context


def _file(case, name="docs-site", **changes):
    return next(iter(_second(case, name, **changes).values()))


def _package(case):
    return case.package(case.target)


def _refused(code, call, *args):
    with pytest.raises(TeamAddRefused) as caught:
        call(*args)
    assert caught.value.code == code, (caught.value.code, str(caught.value))
    return caught.value


def _command(case, tmp_path, monkeypatch, start=None, content=None):
    """The command as a person types it."""
    source = tmp_path / "new-team.yaml"
    source.write_bytes(content if content is not None else _file(case))
    monkeypatch.setattr(resources, "get_resources", lambda **_: _package(case))
    return fleet_add(SimpleNamespace(root=str(case.root), config=str(source), start=start, seed=False, fleet=None))


def test_the_command_says_that_every_running_bot_restarts_then_starts_that_plan(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    plan = _command(case, tmp_path, monkeypatch)
    at = plan.lines.index("Every running bot on this computer finishes its step, stops and starts again:")
    assert plan.lines[at + 1:at + 4] == tuple(f"  {name}" for name in FIRST)
    assert plan.lines[0] == "Team docs-site, led by lead." and plan.lines[1] == f"Mission: {' '.join(plan.data['mission'].split())}"
    assert plan.lines[-1] == f"Nothing has started. To start it, add: --start {plan.data['review']}"
    assert _state(case) == before
    started = _command(case, tmp_path, monkeypatch, start=plan.data["review"])
    assert started.lines[-1] == "Started. Follow it with host update status."
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6


@pytest.mark.every_push(reason="it guards who may start a team")
@pytest.mark.parametrize("step", ["plan", "start"])
def test_a_bot_can_neither_plan_nor_start_a_team(tmp_path, monkeypatch, step):
    case = _in_use(tmp_path, monkeypatch)
    review = _command(case, tmp_path, monkeypatch).data["review"] if step == "start" else None
    before = _state(case)
    monkeypatch.setattr(operator_context, "require_operator_context", GATE)
    monkeypatch.setenv("BOT_NAME", "engineer")
    with pytest.raises(CommandFailure, match="operator shell outside generated bot context"):
        _command(case, tmp_path, monkeypatch, start=review)
    assert _state(case) == before


def test_the_command_names_what_is_not_live(tmp_path, monkeypatch):
    from claudlobby import published_state
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app/fleet.yaml"
    content = path.read_bytes()
    path.write_bytes(content + b"# a note\n")
    with pytest.raises(CommandFailure, match="The team web-app changed and isn't live yet") as caught:
        _command(case, tmp_path, monkeypatch)
    assert (caught.value.data["reason"], caught.value.data["names"]) == ("unpublished_changes", ["web-app"])
    path.write_bytes(content)
    # What differs outside a team's own files is named by its path.
    files = [f"/data/{number}" for number in range(7)]

    def not_live(*_args):
        raise published_state.ChangesNotLive((), files)
    monkeypatch.setattr(team_add, "require_live", not_live)
    with pytest.raises(CommandFailure, match="This computer has changes that aren't live yet") as caught:
        _command(case, tmp_path, monkeypatch)
    assert caught.value.data["files"] == files
    assert caught.value.error.hint == "what isn't live: " + ", ".join(files[:5]) + " and 2 more"


@pytest.mark.parametrize("teams", [True, False])
def test_a_team_file_no_start_has_taken_in_is_named(tmp_path, monkeypatch, teams):
    case = _in_use(tmp_path, monkeypatch) if teams else _computer(tmp_path, monkeypatch)
    review = _command(case, tmp_path, monkeypatch).data["review"]
    waiting = case.root / "local/other/fleet.yaml"
    waiting.parent.mkdir(parents=True)
    waiting.write_bytes(_file(case, "other"))
    before = _state(case)
    for start in (None, review):
        with pytest.raises(CommandFailure, match="no start has taken in: ") as caught:
            _command(case, tmp_path, monkeypatch, start=start)
        assert str(waiting) in caught.value.error.message and caught.value.data["reason"] == "team_file_waiting"
    assert _state(case) == before
    waiting.unlink()  # moved somewhere else: the same plan holds again
    waiting.parent.rmdir()
    assert _command(case, tmp_path, monkeypatch, start=review).lines[-1].startswith("Started.")


def test_a_team_the_registry_lost_refuses_the_start_before_anything_stops(tmp_path, monkeypatch):
    import sqlite3
    from claudlobby.plane.db import db_file
    case = _in_use(tmp_path, monkeypatch)
    review = _command(case, tmp_path, monkeypatch).data["review"]
    connection = sqlite3.connect(db_file(case.root))
    with connection:
        assert connection.execute("UPDATE identity_registry SET alias = 'lost' WHERE kind = 'bot_instance'"
                                  " AND alias LIKE '%engineer'").rowcount == 1
    connection.close()
    before = _state(case)
    with pytest.raises(CommandFailure, match="The team was not started: .*registry"):
        _command(case, tmp_path, monkeypatch, start=review)
    assert _state(case) == before


def test_the_plan_names_the_team_and_every_bot_that_restarts(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    plan = plan_team(_package(case), _file(case))
    assert (plan["team"], plan["lead"], plan["restart"]) == ("docs-site", "lead", FIRST)
    assert [bot["name"] for bot in plan["bots"]] == ["engineer", "lead", "reviewer"]
    # Reads only, and the same file on the same computer is the same plan.
    assert _state(case) == before and plan_team(_package(case), _file(case)) == plan


def test_a_planned_team_starts_and_finishes(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    started = start_team(_package(case), content, plan_team(_package(case), content)["review"])
    # A second press while it runs starts nothing more.
    dispatches = list(case.dispatches)
    _refused("busy", start_team, _package(case), content, started["review"])
    assert case.dispatches == dispatches
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6
    _refused("name_taken", plan_team, _package(case), content)


def test_a_plan_that_no_longer_holds_starts_nothing(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    review = plan_team(_package(case), content)["review"]
    before = _state(case)
    _refused("plan_changed", start_team, _package(case), content + b"# another line\n", review)
    case.settings.write_text("host: {}\n")
    _refused("plan_changed", start_team, _package(case), content, review)
    assert _state(case) == before


@pytest.mark.parametrize("code,content", [
    ("team_file", lambda case: b"fleet: ["),
    ("team_file", lambda case: b"fleet: {name: docs-site}\n"),
    ("team_file", lambda case: _file(case, manager="nobody")),
    ("team_file", lambda case: _file(case, name="../elsewhere")),
    ("name_taken", lambda case: _file(case, name="web-app")),
    ("prefix_taken", lambda case: _file(case, service_prefix="com.claudlobby.web-app")),
], ids=["not yaml", "no bots", "unknown lead", "name leaves the folder", "name", "prefix"])
def test_a_file_that_cannot_be_added_is_refused(tmp_path, monkeypatch, code, content):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    _refused(code, plan_team, _package(case), content(case))
    assert _state(case) == before


KEY = "EXAMPLE_API_KEY=made-up-key-for-this-test\n"


def _bring(folder):
    """What a team's author puts into its folder before the team is added."""
    (folder / "library/expertise").mkdir(parents=True)
    (folder / "library/expertise/site-care.md").write_text(
        "---\ntitle: Site care\ndescription: Keeps the site tidy\n---\n# Site care\n\nCheck every link by hand.\n")
    (folder / "projects.yaml").write_text("projects:\n  site:\n    title: The site\n    repos: [example-org/site]\n"
                                          "    validation: {tier: human}\n")
    (folder / ".env").write_text(KEY)
    (folder / ".env").chmod(0o600)
    # What bot create, the .env writer and the Finder leave.
    for name in ("fleet.yaml.bak", ".env.lock", ".DS_Store", "library/.DS_Store"):
        (folder / name).write_text("left behind\n")
    return folder


def _with_site_care(case):
    body = yaml.safe_load(_file(case))
    body["fleet"]["bots"]["engineer"]["expertise"] = ["site-care"]
    return yaml.safe_dump(body, sort_keys=False).encode()


def _held(folder):
    """All that a folder holds: {path in it: its mode and bytes}."""
    return {str(path.relative_to(folder)): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
            for path in sorted(folder.rglob("*"))}


def test_a_team_starts_with_what_its_folder_already_holds(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder, content = case.root / "local/docs-site", _with_site_care(case)
    assert "expertise 'site-care' not found" in str(_refused("team_file", plan_team, _package(case), content))
    before = _held(_bring(folder))
    good = (folder / "projects.yaml").read_text()
    (folder / "projects.yaml").write_text("projects: [site]\n")
    assert "projects.yaml" in str(_refused("team_file", plan_team, _package(case), content))
    (folder / "projects.yaml").write_text(good)
    plan = _command(case, tmp_path, monkeypatch, content=content)
    assert plan.data["uses"] == [".env", "library", "projects.yaml"]
    assert f"Already in {folder}, and used by the team: .env, library, projects.yaml" in plan.lines
    assert _held(folder) == before
    _command(case, tmp_path, monkeypatch, start=plan.data["review"], content=content)
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6
    # Nothing but the team's own file holds the key, or a digest of that file.
    told = {path: path.read_bytes() for path in case.root.rglob("*") if path.is_file() and not path.is_symlink()}
    told = {path for path, text in told.items() if KEY.strip().encode() in text
            or hashlib.sha256(KEY.encode()).hexdigest().encode() in text}
    assert told == {folder / ".env"} and KEY.strip() not in json.dumps(plan.data)
    bot = folder / "runtime/bots/engineer"
    assert "Check every link by hand." in (bot / "CLAUDE.md").read_text()
    assert "PROJECT_TIER_SITE=human" in (bot / "bot.conf").read_text().replace('"', "").replace("'", "")
    assert {path: held for path, held in _held(folder).items() if path in before} == before


def _wrong(folder, name, what, elsewhere):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if what == "link":
        path.symlink_to(elsewhere / "note.md")
    elif what == "folder link":
        path.symlink_to(elsewhere)
    else:
        {"file": lambda: path.write_text("mine"), "folder": path.mkdir, "pipe": lambda: os.mkfifo(path),
         "locked": lambda: path.touch(0)}[what]()


def test_nothing_else_may_be_in_the_folder(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder, elsewhere = case.root / "local/docs-site", tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "note.md").write_text("mine")
    package, content, before = _package(case), _file(case), _state(case)
    for name, what, said in (
            ("notes.txt", "file", "already has notes.txt."), ("runtime/bots", "folder", "already has runtime."),
            ("fleet.yaml", "file", "docs-site/fleet.yaml already exists."), ("templates", "folder", "already has templates."),
            ("library", "file", "docs-site/library is not a plain folder."),
            ("library", "folder link", "docs-site/library is not a plain folder."),
            (".env", "folder", "docs-site/.env is not a plain file."), (".env", "link", "docs-site/.env is not a plain file."),
            ("projects.yaml", "link", "docs-site/projects.yaml is not a plain file."),
            ("fleet.yaml.bak", "folder", "docs-site/fleet.yaml.bak is not a plain file."),
            (".env.lock", "link", "docs-site/.env.lock is not a plain file."),
            (".DS_Store", "folder", "docs-site/.DS_Store is not a plain file."),
            ("library/skills/.DS_Store", "link", "library/skills/.DS_Store is a link"),
            ("library/skills/note.md", "link", "library/skills/note.md is a link"),
            ("library/voices", "folder link", "library/voices is a link"),
            ("library/pipe", "pipe", "library/pipe is a link or another special file."),
            *([("library/voices/note.md", "locked", "library/voices/note.md can't be read."),
              (".env", "locked", "docs-site/.env can't be read.")] if os.geteuid() else [])):
        _wrong(folder, name, what, elsewhere)
        held = {str(path): path.lstat().st_mode for path in folder.rglob("*")}
        refusal = _refused("folder_taken", plan_team, package, content)
        assert said in str(refusal) and refusal.names == ("docs-site",), (name, what)
        assert {str(path): path.lstat().st_mode for path in folder.rglob("*")} == held
        shutil.rmtree(folder)
    folder.symlink_to(elsewhere)
    assert "is not a plain folder." in str(_refused("folder_taken", plan_team, package, content))
    folder.unlink()
    assert _state(case) == before and (elsewhere / "note.md").read_text() == "mine"


@pytest.mark.parametrize("change", [
    lambda folder: (folder / "library/expertise/site-care.md").write_text("another text\n"),
    lambda folder: (folder / "library/expertise/site-care.md").chmod(0o755),
    lambda folder: (folder / "library/more.md").write_text("new\n"),
    lambda folder: (folder / "library/expertise/site-care.md").rename(folder / "library/expertise/other.md"),
    lambda folder: (folder / "projects.yaml").write_text("projects: {}\n"),
    lambda folder: (folder / "projects.yaml").unlink(),
    lambda folder: (folder / ".env").write_text(KEY),
    lambda folder: (folder / ".env").unlink(),
], ids=["a library file", "its mode", "a new file", "a new name", "projects", "no projects", "the keys", "no keys"])
def test_what_the_review_binds_follows_every_change_in_the_folder(tmp_path, change):
    folder = _bring(tmp_path / "team")
    before = team_add._own(folder)
    for name in ("fleet.yaml.bak", ".env.lock", ".DS_Store", "library/.DS_Store", "library/expertise/.DS_Store"):
        (folder / name).write_text("written again")
    assert team_add._own(folder) == before and list(before) == [".env", "library", "projects.yaml"]
    info = (folder / ".env").stat()
    assert before[".env"] == [info.st_ino, info.st_size, info.st_ctime_ns]
    change(folder)
    assert team_add._own(folder) != before


@pytest.mark.parametrize("edited,when", [(".env", "before the start"), (".env", "after the render"),
                                         # Nothing else would refuse these: the render takes them as they are by then.
                                         ("library/expertise/site-care.md", "before the render"),
                                         ("runtime/bots/engineer/memory/MEMORY.md", "before the render")])
def test_a_folder_that_changed_since_the_plan_starts_nothing(tmp_path, monkeypatch, edited, when):
    case = _in_use(tmp_path, monkeypatch)
    folder, content = _bring(case.root / "local/docs-site"), _with_site_care(case)
    review, before, held = plan_team(_package(case), content)["review"], _state(case), _held(folder)
    real = updater.prepare_candidate_render

    def edit():
        (folder / edited).parent.mkdir(parents=True, exist_ok=True)
        with (folder / edited).open("a") as file:
            file.write("# one more line\n")

    def rendered(*args, **kwargs):
        if when == "before the render":
            edit()
        done = real(*args, **kwargs)
        if when == "after the render":
            edit()
        return done
    if when == "before the start":
        edit()
    monkeypatch.setattr(updater, "prepare_candidate_render", rendered)
    _refused("plan_changed", start_team, _package(case), content, review)
    assert (folder / edited).read_text().endswith("# one more line\n")
    assert _config(case) == before[0] and not (folder / "fleet.yaml").exists() and _state(case)[2:] == before[2:]
    held.pop(edited, None)
    assert {path: was for path, was in _held(folder).items() if path in held} == held


def test_a_page_that_goes_before_the_render_reads_it_asks_for_a_new_plan(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder, content = _bring(case.root / "local/docs-site"), _with_site_care(case)
    review, before, real = plan_team(_package(case), content)["review"], _state(case), updater.prepare_candidate_render

    def gone(*args, **kwargs):
        (folder / "library/expertise/site-care.md").unlink()
        return real(*args, **kwargs)
    monkeypatch.setattr(updater, "prepare_candidate_render", gone)
    _refused("plan_changed", start_team, _package(case), content, review)
    assert _state(case) == before and not (folder / "fleet.yaml").exists()


def test_another_spelling_of_a_running_team_is_that_team(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    if not (case.root / "local/Web-App").exists():
        # A disk that tells the two apart: a second name for the folder stands in for the one name.
        monkeypatch.setattr(Path, "samefile", lambda one, other: one.name.lower() == other.name.lower())
        (case.root / "local/Web-App").mkdir()
    refusal = _refused("name_taken", plan_team, _package(case), _file(case, name="Web-App"))
    assert str(refusal) == "This computer already has a team named web-app."


def test_a_running_team_without_its_folder_is_still_named_as_the_cause(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    _bring(case.root / "local/docs-site")
    (case.root / "local/web-app").rename(tmp_path / "moved")
    assert _refused("unpublished_changes", plan_team, _package(case), _file(case)).names == ("web-app",)


def test_a_start_that_fails_or_is_cleared_takes_back_only_its_own_file(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder, content = _bring(case.root / "local/docs-site"), _with_site_care(case)
    review, before, state = plan_team(_package(case), content)["review"], _held(folder), _state(case)
    seen = []

    def refused(*_args, **_kwargs):
        # This start holds the computer's update lock. A second one of the same team, already past its own look
        # at the folder, is refused there, before it writes.
        seen.append(_held(folder))
        with pytest.raises(updater.UpdateBusyError):
            _start(case, files={str(folder / "fleet.yaml"): content + b"# the second\n"})
        seen.append(_held(folder))
        raise updater.UpdateError("no room")
    with monkeypatch.context() as patch:
        patch.setattr(updater, "prepare_application_operation", refused)
        with pytest.raises(updater.UpdateError, match="no room"):
            start_team(_package(case), content, review)
    assert seen[0] == seen[1] == {**before, "fleet.yaml": seen[0]["fleet.yaml"]} and seen[0]["fleet.yaml"][1] == content
    assert _held(folder) == before and _state(case) == state
    # One cut off part way leaves its file, and the next entry clears it.
    _stopped(case, monkeypatch, "_write_team_file", files={str(folder / "fleet.yaml"): content})
    assert _held(folder) == {**before, "fleet.yaml": seen[0]["fleet.yaml"]}
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    assert _held(folder) == before and _state(case) == state


def test_changes_that_are_not_live_come_first(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app/fleet.yaml"
    path.write_bytes(path.read_bytes() + b"# a note\n")
    refusal = _refused("unpublished_changes", plan_team, _package(case), _file(case))
    assert refusal.names == ("web-app",)
    assert str(refusal) == ("The team web-app changed and isn't live yet. "
                            "Update this computer first, then try again.")


@pytest.mark.parametrize("changed", ["fleet.yaml", "projects.yaml"])
def test_a_team_edited_while_another_starts_is_named_and_waits(tmp_path, monkeypatch, changed):
    """After the last look at what is live, before the new team is composed: the start is refused whole."""
    from claudlobby.published_state import ChangesNotLive
    from tests.test_update_addition import _start
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app" / changed
    before = _state(case)

    def edited(_record):
        path.write_bytes((path.read_bytes() if path.exists() else b"projects: {}\n") + b"# a note\n")
    with pytest.raises(ChangesNotLive, match="The team web-app changed and isn't live yet"):
        _start(case, _second(case), recorded=edited)
    assert b"# a note" in path.read_bytes() and not (case.root / "local/docs-site").exists()
    assert _config(case) == before[0] and case.native.states == before[3] and len(case.dispatches) == before[4]
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"


def test_a_changed_setting_comes_first_too(tmp_path, monkeypatch):
    """Not in any team file: only rendering the committed teams again shows it."""
    from dataclasses import replace
    from claudlobby import composer
    from claudlobby.published_state import ChangesNotLive
    from tests.test_update_addition import _start
    case = _in_use(tmp_path, monkeypatch)
    review = plan_team(_package(case), _file(case))["review"]
    real = composer.render_bot_files

    def changed(bot, *args, **kwargs):
        files = real(bot, *args, **kwargs)
        conf = files["bot.conf"]
        return {**files, "bot.conf": replace(conf, content=conf.content + "# a setting that is not live\n")}
    before = _state(case)
    with monkeypatch.context() as patch:
        patch.setattr(composer, "render_bot_files", changed)
        assert _refused("unpublished_changes", plan_team, _package(case), _file(case)).names == ()
        _refused("unpublished_changes", start_team, _package(case), _file(case), review)
        with pytest.raises(ChangesNotLive):
            _start(case, _second(case))
    assert _state(case) == before


@pytest.mark.parametrize("edited,said", [
    ("local/web-app/library/skills/note/SKILL.md", "The team web-app changed"),
    (".env", "This computer has changes"),  # every team's; the test computer reports no team's own .env
])
def test_an_edit_during_a_connector_download_never_rides_along(tmp_path, monkeypatch, edited, said):
    """The team is composed again after a download, which can take many minutes. What the teams already
    here are made from must still be what it was when everything was last seen live."""
    from claudlobby.published_state import ChangesNotLive
    from tests.test_update_addition import _start
    case = _in_use(tmp_path, monkeypatch)
    path, before = case.root / edited, _state(case)

    def downloading(*_args, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("PLANE_PRUNE_ENABLED=1\n")
        return True
    monkeypatch.setattr(updater, "_install_connectors", downloading)
    with pytest.raises(ChangesNotLive, match=said) as caught:
        _start(case, _second(case))
    assert any(path.is_relative_to(target) for target in caught.value.targets)
    assert path.exists() and not (case.root / "local/docs-site").exists()
    assert _config(case) == before[0] and case.native.states == before[3]


def test_a_key_saved_while_a_team_starts_is_no_edit(tmp_path, monkeypatch):
    """It starts. tests/test_update_addition.py has a `.env` file changed under a team's whole update."""
    from tests.test_update_addition import _start
    case = _in_use(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, "_install_connectors",
                        lambda *_args, **_kwargs: bool((case.root / ".env").write_text("EXAMPLE_API_KEY=made-up\n")))
    _start(case, _second(case))
    started = updater.read_update(case.installation)
    assert started["phase"] == "quiesce" and case.dispatches[-1] == started["request_id"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
def test_an_env_file_that_cannot_be_opened_is_named_and_is_no_change(tmp_path, monkeypatch):
    """Of a bot already here, which the start would stop and could not start again."""
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app/runtime/bots/engineer/.env"
    path.write_text("EXAMPLE_API_KEY=made-up\n")
    review, before = plan_team(_package(case), _file(case))["review"], _state(case)
    path.chmod(0)
    for start in (None, review):
        with pytest.raises(CommandFailure, match=r"engineer/\.env cannot be opened \(Permission denied\).*"
                                                 "make it readable again$"):
            _command(case, tmp_path, monkeypatch, start=start)
    path.chmod(0o600)
    assert _state(case) == before


def test_a_team_that_could_not_be_recorded_is_refused_and_names_the_file(tmp_path, monkeypatch):
    """At the plan and at the start, with the way on that is true there. The review still holds afterwards."""
    case = _in_use(tmp_path, monkeypatch)
    content, path = _file(case), case.root / ".env"
    review, before = plan_team(_package(case), content)["review"], _state(case)
    path.write_text("export PLANE_EMIT_ENABLED=0\n")
    for call in ((plan_team, _package(case), content), (start_team, _package(case), content, review)):
        said = str(_refused("recording_off", *call))
        assert said.startswith(f"PLANE_EMIT_ENABLED=0 in {path} opts fleet docs-site out of the registry scan")
        assert said.endswith("; remove that line, then add the team again.")
    path.unlink()
    assert _state(case) == before
    start_team(_package(case), content, review)
    started = updater.read_update(case.installation)
    assert started["phase"] == "quiesce" and case.dispatches[-1] == started["request_id"]


def test_only_what_waits_counts_as_not_live(tmp_path, monkeypatch):
    from claudlobby.published_state import ChangesNotLive, require_live
    case = _in_use(tmp_path, monkeypatch)
    package, link = _package(case), str(case.root / "runtime/web-app/lead/mounts/old")

    def published(change):
        snapshot = _config(case)
        change(snapshot["owned_outputs"])
        return snapshot
    # A mount that was dropped and published: there is nothing left to render for it.
    require_live(package, published(lambda rows: rows.append({"target": link, "state": {"kind": "absent"}})))
    with pytest.raises(ChangesNotLive) as caught:
        require_live(package, published(lambda rows: rows.append(
            {"target": link, "state": {"kind": "symlink", "target": "/elsewhere"}})))
    assert caught.value.targets == (link,)

    def changed_mode(rows):
        files = next(row["state"]["files"] for row in rows
                     if row["target"].endswith("/.claude/skills") and row["state"]["files"])
        files["note/run.sh"] = {"sha256": "0" * 64, "mode": 0o644}
    with pytest.raises(ChangesNotLive):
        require_live(package, published(changed_mode))


def test_the_file_the_finder_leaves_in_a_teams_own_skill_holds_no_other_team_up(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    package, left = _package(case), case.root / "local/web-app/library/skills/fleet-ops/.DS_Store"
    # A skill of the team's own that is live: the same bytes as the published one.
    shutil.copytree(package.library / "skills/fleet-ops", left.parent)
    plan_team(package, _file(case))
    left.write_text("a window")
    plan_team(package, _file(case))
    monkeypatch.setattr(resources, "get_resources", lambda **_: package)
    drift = _config_current_drift(SimpleNamespace(root=str(case.root), fleet=None, bot=None, seed=False))
    assert drift.lines == ("Committed generated outputs are unchanged.",)
    left.unlink()
    left.symlink_to("SKILL.md")
    _refused("unpublished_changes", plan_team, package, _file(case))


def test_a_refusal_keeps_its_reason(tmp_path, monkeypatch):
    """The stage's own reason sits in the record, which a refusal clears."""
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    review, before = plan_team(_package(case), content)["review"], _state(case)

    def refused(store, **_options):
        record = store.load()
        record["stage_error"] = {"stage": "prepare", "detail": "Traceback\nthe registry no longer matches team web-app\n"}
        store.save(record)
        raise updater.UpdateError("application stage prepare refused; continue the retained operation")
    monkeypatch.setattr(updater, "prepare_application_operation", refused)
    with pytest.raises(updater.UpdateError, match="could not be prepared: the registry no longer matches team web-app"):
        start_team(_package(case), content, review)
    assert _state(case) == before


def test_status_shows_the_last_update_again_after_a_refused_start(tmp_path, monkeypatch):
    from claudlobby.git_update import read_update, status_view
    case = _in_use(tmp_path, monkeypatch)
    finished, path = read_update(case.installation), case.root / "state/update.json"
    os.utime(path, (1_700_000_000, 1_700_000_000))
    # A copy that another start left behind is never the one put back.
    (path.parent / "update-before-another.json").write_text("{}")
    content = _file(case)
    review = plan_team(_package(case), content)["review"]

    def refused(*_args, **_kwargs):
        raise updater.UpdateError("no room")
    with monkeypatch.context() as patch:
        patch.setattr(updater, "prepare_application_operation", refused)
        with pytest.raises(updater.UpdateError, match="no room"):
            start_team(_package(case), content, review)
    status = status_view(read_update(case.installation))["update"]
    assert (status["request_id"], status["phase"]) == (finished["request_id"], "done")
    assert path.stat().st_mtime == 1_700_000_000 and not list(path.parent.glob("update-before-*"))
    # An ordinary update goes on from it, and so does the same team.
    assert case.update(case.add_target())["phase"] == "done"
    package = case.package(updater._head(case.installation))
    start_team(package, content, plan_team(package, content)["review"])
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6
    assert not list((case.root / "state").glob("update-before-*"))


def test_a_start_that_may_have_begun_never_reads_as_not_started(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    review = plan_team(_package(case), content)["review"]

    def unanswered(*_args, **_kwargs):
        raise updater.UpdateError("updater native launch was not acknowledged")
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_dispatch_locked", unanswered)
        refusal = _refused("start_unconfirmed", start_team, _package(case), content, review)
    assert "Run host update continue" in str(refusal)
    # And that is what finishes it.
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6


def test_an_earlier_start_that_stopped_says_how_to_clear_it(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    _stopped(case, monkeypatch, "_write_team_file", files=_second(case))
    assert "stopped part way" in str(_refused("busy", plan_team, _package(case), _file(case)))
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    assert plan_team(_package(case), _file(case))["team"] == "docs-site"


def test_a_setting_changed_while_the_team_starts_waits_for_its_own_update(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    review, before = plan_team(_package(case), content)["review"], _state(case)
    real = updater.prepare_candidate_render

    def changed(*args, **kwargs):
        case.settings.write_text("host: {}\n")
        return real(*args, **kwargs)
    monkeypatch.setattr(updater, "prepare_candidate_render", changed)
    assert str(case.settings) in _refused("unpublished_changes", start_team, _package(case), content, review).files
    assert _state(case) == before


def test_an_update_that_lands_after_the_last_look_asks_for_a_new_plan(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    content = _file(case)
    review, before = plan_team(_package(case), content)["review"], _state(case)
    real = team_add.start_addition
    # What the start finds under its lock is no longer the configuration it was planned on.
    monkeypatch.setattr(team_add, "start_addition",
                        lambda *args, **kwargs: real(*args, **{**kwargs, "previous_config": "0" * 64}))
    _refused("plan_changed", start_team, _package(case), content, review)
    assert _state(case) == before


def test_a_bot_at_its_limit_is_named_before_anything_stops(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder = next(Path(unit["working_directory"]) for unit in _config(case)["units"]
                  if unit["scope"] == "bot" and unit["bot"] == "engineer")
    marker = folder / "data/.limit"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1 2 limit - 1\nsession\n3am\n")
    states = dict(case.native.states)
    refusal = _refused("bot_waiting", plan_team, _package(case), _file(case))
    assert refusal.names == ("web-app/engineer",) and case.native.states == states
    # A mark keepalive stopped writing is an old one.
    old = time.time() - team_add.LIMIT_FRESH_S - 5
    os.utime(marker, (old, old))
    assert plan_team(_package(case), _file(case))["restart"] == FIRST


def test_a_signed_out_bot_is_named_before_anything_stops(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    folder = next(Path(unit["working_directory"]) for unit in _config(case)["units"]
                  if unit["scope"] == "bot" and unit["bot"] == "engineer")
    record = folder / "data/.signed-out"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("1\n1")
    before = _state(case)
    refusal = _refused("bot_signed_out", plan_team, _package(case), _file(case))
    assert refusal.names == ("web-app/engineer",)
    assert str(refusal) == "Signed out of Claude: web-app/engineer. Sign in again and restart it, then try again."
    assert _state(case) == before
    # A bot somebody stopped keeps its record while it is down, and holds nothing up.
    with monkeypatch.context() as patch:
        patch.setattr(team_add, "read_stop", lambda bot_dir: {"by": "operator"} if bot_dir == folder else None)
        assert plan_team(_package(case), _file(case))["team"] == "docs-site"
    record.unlink()
    assert plan_team(_package(case), _file(case))["restart"] == FIRST


def test_the_plan_tells_running_stopping_and_stopped_bots_apart(tmp_path, monkeypatch):
    from claudlobby import stop_request
    from claudlobby.paths import tmux_socket_for_bot
    case = _in_use(tmp_path, monkeypatch)
    folders = {unit["bot"]: Path(unit["working_directory"]) for unit in _config(case)["units"]
               if unit["scope"] == "bot"}
    before = _command(case, tmp_path, monkeypatch)
    assert (before.data["restart"], before.data["stopping"], before.data["stopped"]) == (FIRST, [], [])
    assert not any("stays stopped" in line for line in before.lines)
    monkeypatch.setattr(team_add, "read_stop",
                        lambda bot_dir: {"by": "operator"} if bot_dir == folders["engineer"] else None)
    stop_request.ask(case.root, tmux_socket_for_bot(folders["reviewer"]), request_id="one", fleet="web-app",
                     bot="reviewer", mode=stop_request.AFTER_STEP, by="operator")
    plan = _command(case, tmp_path, monkeypatch)
    assert plan.data["restart"] == ["web-app/lead"]  # as a screen reads it
    assert (plan.data["stopping"], plan.data["stopped"]) == (["web-app/reviewer"], ["web-app/engineer"])
    named = [line for line in plan.lines if "web-app/" in line]  # and as a person does
    assert named == ["  web-app/lead", "  web-app/reviewer (asked to stop: it stays down)",
                     "Stopped now, and stays stopped: web-app/engineer"]
    # The plan read before those stops isn't what would happen now.
    _refused("plan_changed", start_team, _package(case), _file(case), before.data["review"])
    # The stop that was still waiting comes through: nothing the person read changes.
    monkeypatch.setattr(team_add, "read_stop",
                        lambda bot_dir: None if bot_dir == folders["lead"] else {"by": "operator"})
    assert _command(case, tmp_path, monkeypatch).data["review"] == plan.data["review"]


@pytest.mark.parametrize("asked", [["engineer"], ["engineer", "reviewer", "lead"]], ids=["one bot", "the whole team"])
def test_a_bot_that_is_stopping_is_named_and_stays_down(tmp_path, monkeypatch, asked):
    from claudlobby import stop_request
    from claudlobby.paths import tmux_socket_for_bot
    case = _in_use(tmp_path, monkeypatch)
    labels = {unit["bot"]: tmux_socket_for_bot(Path(unit["working_directory"])) for unit in _config(case)["units"]
              if unit["scope"] == "bot" and unit["platform"] == "Linux"}
    review = _command(case, tmp_path, monkeypatch).data["review"]
    for bot in asked:  # as `bot stop` and `fleet stop` do: the lead waits for its team
        stop_request.ask(case.root, labels[bot], request_id="one", fleet="web-app", bot=bot,
                         mode=stop_request.AFTER_STEP, by="operator", team=bot == "lead")
    plan = _command(case, tmp_path, monkeypatch)
    named = sorted(f"web-app/{bot}" for bot in asked)
    assert plan.data["stopping"] == named and plan.data["restart"] == sorted(set(FIRST) - set(named))
    for name in FIRST:
        assert f"  {name}" + (" (asked to stop: it stays down)" if name in named else "") in plan.lines
    # Asked after the plan was read, it undoes that plan: who restarts isn't what the person read.
    with pytest.raises(CommandFailure, match="again"):
        _command(case, tmp_path, monkeypatch, start=review)
    _command(case, tmp_path, monkeypatch, start=plan.data["review"])
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 6
    down = {name for name in FIRST + ["docs-site/engineer", "docs-site/lead", "docs-site/reviewer"]
            if not case.native.states[f"com.claudlobby.{name.replace('/', '.')}.service"].endswith(" active")}
    assert down == set(named)
    # Down is not enough: the update ended well, and each unit is back for its stop to finish.
    assert not updater.read_update(case.installation).get("health_errors")
    assert all((case.directory / f"com.claudlobby.{name.replace('/', '.')}.service").is_file() for name in named)
    # Each stop has begun, so nothing takes it back and the every-minute job finishes it.
    for bot, label in labels.items():
        standing = stop_request.read_request(case.root, label)
        assert (standing is not None and standing.begun) if bot in asked else standing is None


def test_a_team_added_at_the_terminal_leaves_setup_as_it_was(tmp_path, monkeypatch):
    """The setup screens' ``team_added`` asks whether a card's team is here, not whether every team came by card."""
    from tests.test_team_start import Started, _committed_now, _running
    computer = Started(tmp_path, monkeypatch)
    _running(computer)
    assert computer.state() == "team_added"
    # The terminal's addition replaced the card's update record and committed a second team.
    record = computer.root / "state/update.json"
    value = json.loads(record.read_text())
    record.write_text(json.dumps({**value, "request_id": "00000000-0000-4000-8000-0000000000cc"}))
    _committed_now(monkeypatch, {"web-app", "docs-site"})
    assert computer.state() == "team_added"
