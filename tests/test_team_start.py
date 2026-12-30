"""A first team added to a computer the newer setup started with no team: its plan, its start, its
finish, and how the computer reads afterwards.

The computer is tests/test_owner_computer_run.py's: started by the computer run through the
updater's own stages, with only the native layer, the operator gate and job dispatch as stand-ins.
The finish's reach (names, registration, the send) is tests/test_plane_owner_setup.py's FakeCard,
and the computer's own waiter is recorded instead of started.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import git_update as updater
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup as guide
from claudlobby.git_projects import ensure_local_project, is_fresh_project
from claudlobby.git_update import read_update
from claudlobby.plane import team_start
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.owner_setup import OwnerSetup, SetupEngine
from claudlobby.plane.owner_source import start_state
from claudlobby.plane.provider_signin import _names
from claudlobby.plane.starter_team import first_team_source, starter_team
from tests.connected_session import CHANGES, change_connection, connect, pair
from tests.test_owner_computer_run import HOST, Computer, lasting_service
from tests.test_plane_owner_setup import ALIAS, FakeCard
from tests.settle_clock import moving_catalog_gate
from tests.test_update_addition import _nothing_pending

#: The live poll's answer for a team whose bots are all up (``sampler.team_live``).
UP = {"live": "up", "down": []}
GOAL = 'Build a "small" page: it lists my reading, newest first, and nothing else'


class Started:
    """A computer the computer run started with no team, Claude linked, its owner and workspace active."""

    def __init__(self, tmp_path, monkeypatch):
        self.computer = computer = Computer(tmp_path, monkeypatch)
        computer.run()
        computer.case.run_job()
        self.case, self.access, self.root = computer.case, computer.access, computer.case.root
        assert start_state(self.root, self.case.installation) == "started"
        self.home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(self.home))
        # Publication scans the new team's registry, as a first install's does.
        monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
        self.root.chmod(0o700)
        env = self.root / ".env"
        env.write_text("CLAUDE_CODE_OAUTH_TOKEN=synthetic\n")
        env.chmod(0o600)
        self.waiters = []
        monkeypatch.setattr(guide, "computer_can_finish", lambda root: True)
        monkeypatch.setattr(guide, "_start_waiter", lambda paths, data: self.waiters.append(data) or True)
        self.card = FakeCard(self.access)
        monkeypatch.setattr(guide, "_CardEffects", lambda *_: self.card)
        self.projects = self.home / first_team_source()["projects"]
        self.project = self.projects / "first-project.git"

    def take(self, name="first-project"):
        """A project of that name that holds the owner's own files: never fresh, never reused."""
        taken = self.projects / f"{name}.git"
        taken.mkdir(parents=True, exist_ok=True)
        (taken / "notes.txt").write_text("mine\n")
        return taken

    def plan(self, goal=GOAL):
        return team_start.plan_team(self.access, goal)

    def start(self, plan=None, goal=GOAL, name=ALIAS):
        plan = plan or self.plan(goal)
        return team_start.start_team(self.access, plan["plan_id"], plan["fingerprint"], goal, name, plan["project"])

    def state(self):
        return start_state(self.root, self.case.installation)

    def team(self):
        return team_start.team_state(self.access, self.case.installation)

    def finish(self, ids, **kwargs):
        """The finish as the computer's own waiter starts it, by the start's binding."""
        binding = [ids["plan_id"], ids["request_id"], ids["config_fingerprint"], ids["target"]]
        return guide.run(SimpleNamespace(finish_setup=binding, target_fleet=None), self.computer.paths(),
                         self.access, None, **kwargs).data

    def kept(self, request_id, team="web-app"):
        """How a card and the start's own read name the changed team file kept beside its place."""
        from claudlobby.plane.starter_team import _plain_home
        return _plain_home(str(updater.set_aside_path(self.root / "local" / team / "fleet.yaml", request_id)))

    def rows(self):
        with sqlite3.connect(self.access.path) as conn:
            if "team_starts" not in _names(conn):
                return []
            return [tuple(row) for row in conn.execute("SELECT request_id, state FROM team_starts ORDER BY created_at")]

    def fleets(self):
        from claudlobby.active_config import read_current_config
        return set(read_current_config(self.root, installation=self.case.installation)["fleets"])


def _ids(record, plan_id):
    return {"plan_id": plan_id, "request_id": record["request_id"],
            "config_fingerprint": record["config_fingerprint"], "target": record["target"]}


def _sent_once(computer, goal=GOAL):
    assert [text for _alias, _request, text in computer.card.sent] == [goal]


def test_a_team_is_added_to_a_started_computer(tmp_path, monkeypatch):
    """Plan, card, start and the computer's own finish: the team runs and its lead gets the goal once."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    assert computer.team() == {"state": "none"}
    with team_start._planning(computer.root):
        assert computer.team() == {"state": "planning"}
        with pytest.raises(AccessDenied, match="busy"):
            computer.plan()
    plan = computer.plan()
    card = plan["card"]
    # The card is composed from the plan's own bytes: the goal word for word, the source's team and folder.
    assert card["goal"] == GOAL and card["fleet"] == first_team_source()["fleet"]
    assert card["project"] == "~/claudfather-projects/first-project.git" and plan["project"] == "first-project"
    package = case.package(computer.computer.revision)
    starter = starter_team(computer.root, package)
    # The starter team shown before a start is the workspace's, with no goal; a team started with a goal
    # differs only in the line about its lead's first message.
    first = "Your lead sends you one first message, asking what to work on."
    assert starter["can"][0] == first
    assert card["team"] == {**{key: starter[key] for key in ("owner", "asks_first", "members")},
                            "can": starter["can"][1:]}
    # A plan writes nothing under local/ and records no update.
    assert not (computer.root / "local/web-app").exists() and read_update(case.installation)["phase"] == "done"
    assert computer.team() == {"state": "planned"} and computer.state() == "started"
    ids = computer.start(plan)
    record = read_update(case.installation)
    assert ids == _ids(record, plan["plan_id"]) and record["phase"] == "quiesce"
    assert computer.rows() == [(ids["request_id"], "dispatched")]
    assert computer.waiters == [{"state": "launch_handoff", "generation": plan["plan_id"],
                                 "request_id": ids["request_id"], "config_fingerprint": ids["config_fingerprint"],
                                 "source_revision": ids["target"]}]
    # The new project is a bare repository whose main holds "Start first-project" and the push guard.
    assert is_fresh_project(computer.project, "first-project") and (computer.project / "hooks/pre-receive").is_file()
    assert not (computer.home / "claudfather-projects/first-team").exists()
    team_file = yaml.safe_load((computer.root / "local/web-app/fleet.yaml").read_text())["fleet"]
    assert team_file["name"] == "web-app" and team_file["defaults"]["projects"] == [
        {"name": "first-project", "origin": {"local": str(computer.project)}, "merge": "ask"}]
    assert not any("projects" in bot for bot in team_file["bots"].values()), "no bot overrides the team's list"
    assert not any(rule.startswith(("Bash(git", "Bash(gh")) and "project merge" not in rule
                   for bot in team_file["bots"].values() for rule in bot.get("tool_permissions", {}).get("allow", []))
    assert "Bash(gh auth *)" in team_file["defaults"]["tool_permissions"]["deny"]
    assert not any(rule.startswith(("Bash(git", "Bash(gh")) for rule in team_file["defaults"]["tool_permissions"]["allow"])
    # From dispatch on the computer reads team_added, and a start is under way.
    assert computer.state() == "team_added"
    assert computer.team() == {"state": "launching", "request_id": ids["request_id"]}
    assert SetupEngine(computer.access)._starter_shown(case.installation) is False
    with pytest.raises(AccessDenied, match="team_exists"):
        computer.plan()
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert computer.fleets() == {"web-app"} and computer.state() == "team_added"
    assert computer.team() == {"state": "goal_unsent", "request_id": ids["request_id"]}
    result = computer.finish(ids, unattended=True)
    assert result["state"] == "setup_complete" and result["request_id"] == ids["request_id"]
    assert result["messages"]["state"] == "allowed" and result["messages"]["goal"] == {"state": "sent"}
    assert computer.card.registered == [ALIAS]
    _sent_once(computer)
    assert computer.team() == {"state": "running", "request_id": ids["request_id"], "goal": {"state": "sent"}}
    # The finish applies once: a second one finds the first send and sends nothing.
    again = computer.finish(ids, unattended=True)
    assert again["messages"] == result["messages"]
    _sent_once(computer)
    assert computer.card.registered == [ALIAS]


def test_a_team_start_reads_its_gates_again_while_the_unit_catalog_still_moves(tmp_path, monkeypatch):
    """Just after an update restarted the computer's services, the unit catalog may still move under the
    operator gate's inventory: the plan's gate reads again until it holds still, and the team starts."""
    computer = Started(tmp_path, monkeypatch)
    reads, waits = moving_catalog_gate(monkeypatch, moves=2)
    plan = computer.plan()
    assert reads[:3] == [computer.root] * 3 and waits == [1.0, 2.0]
    ids = computer.start(plan)
    assert ids == _ids(read_update(computer.case.installation), plan["plan_id"])
    assert computer.rows() == [(ids["request_id"], "dispatched")] and waits == [1.0, 2.0]


def test_the_finish_applies_only_its_own_start(tmp_path, monkeypatch):
    """An unattended finish whose binding names no team start, or another update, is refused and
    applies nothing."""
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    ids = computer.start(plan)
    computer.case.run_job()
    for changed in ({"plan_id": "00000000-0000-4000-8000-0000000000ff"},
                    {"config_fingerprint": "0" * 64}, {"target": "0" * 40}):
        with pytest.raises(CommandFailure):
            computer.finish({**ids, **changed}, unattended=True)
    assert computer.card.sent == [] and computer.card.registered == []


def test_the_plan_picks_the_first_free_project_name(tmp_path, monkeypatch):
    """first-project, then -2 when a non-fresh project holds the name; a fresh one is reused; nothing is made."""
    computer = Started(tmp_path, monkeypatch)
    assert computer.plan()["project"] == "first-project"
    computer.take("first-project")
    plan = computer.plan()
    assert plan["project"] == "first-project-2" and plan["card"]["project"] == "~/claudfather-projects/first-project-2.git"
    computer.take("first-project-2")
    assert computer.plan()["project"] == "first-project-3"
    assert not (computer.projects / "first-project-3.git").exists() and not (computer.root / "local/web-app").exists()
    assert (computer.projects / "first-project.git/notes.txt").read_text() == "mine\n"
    # A fresh repository an earlier start left is reused, not skipped.
    shutil.rmtree(computer.projects / "first-project.git")
    ensure_local_project(computer.project, "first-project")
    assert computer.plan()["project"] == "first-project"
    ids = computer.start()
    assert is_fresh_project(computer.project, "first-project") and ids["request_id"]


def _non_fresh_repository(computer, name="first-project"):
    """A real repository of that name that holds more than its starting commit."""
    from claudlobby import git_projects
    path = computer.projects / f"{name}.git"
    ensure_local_project(path, name)
    main = git_projects._git(path, "rev-parse", "refs/heads/main")
    git_projects._git(path, "update-ref", "refs/heads/work", main)
    assert not is_fresh_project(path, name)
    return path


def test_a_real_repository_that_is_not_fresh_moves_the_plan_on_to_the_next_name(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    _non_fresh_repository(computer)
    assert computer.plan()["project"] == "first-project-2"


def test_a_git_that_times_out_at_the_plan_is_project_unavailable_after_one_attempt(tmp_path, monkeypatch):
    """Git trouble is not a taken name: the plan stops at the first name instead of trying all of them."""
    import subprocess
    from claudlobby import git_projects
    computer = Started(tmp_path, monkeypatch)
    for number in range(1, team_start.MAX_NAMES + 1):
        computer.take("first-project" if number == 1 else f"first-project-{number}")
    calls = []

    def hung(*args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired(args[0], 20)
    monkeypatch.setattr(git_projects.subprocess, "run", hung)
    with pytest.raises(AccessDenied, match="project_unavailable"):
        computer.plan()
    assert len(calls) == 1
    assert computer.team() == {"state": "none"}


def test_a_repository_of_another_owner_is_not_fresh(tmp_path, monkeypatch):
    from claudlobby import git_projects
    path = tmp_path / "first-project.git"
    ensure_local_project(path, "first-project")
    assert is_fresh_project(path, "first-project")
    real = git_projects.Path.lstat

    def other_owner(self, *args, **kwargs):
        stat = real(self, *args, **kwargs)
        return SimpleNamespace(st_mode=stat.st_mode, st_uid=stat.st_uid + 1) if self == path else stat
    monkeypatch.setattr(git_projects.Path, "lstat", other_owner)
    assert not is_fresh_project(path, "first-project")


def test_the_previews_show_the_name_the_start_will_use(tmp_path, monkeypatch):
    """The team and instructions reads name the same free project the plan does, and write nothing."""
    computer = Started(tmp_path, monkeypatch)
    engine = SetupEngine(computer.access)
    monkeypatch.setattr(engine.store, "session", lambda reader: None)
    assert engine._starter_shown(computer.case.installation)
    assert "| first-project |" in engine.instructions("reader", "lead")["text"]
    before = engine.team("reader")["team"]["revision"]
    _non_fresh_repository(computer)
    after = engine.team("reader")["team"]["revision"]
    assert after != before, "the revision follows the composed file, which names the free project"
    text = engine.instructions("reader", "lead")["text"]
    assert "| first-project-2 |" in text and "| first-project |" not in text
    assert computer.plan()["project"] == "first-project-2"
    assert not (computer.projects / "first-project-2.git").exists()


def test_a_projects_folder_that_is_not_a_plain_folder_refuses_project_exists(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    computer.projects.rmdir()  # the folders card made it
    computer.projects.symlink_to(elsewhere)
    with pytest.raises(AccessDenied, match="project_exists"):
        computer.plan()
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("taken", ["after the plan", "after the render"])
def test_a_project_name_taken_since_the_plan_lapses_the_plan(tmp_path, monkeypatch, taken):
    """The name is fixed at the plan; one taken since refuses preview_lapsed and leaves no addition."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    plan = computer.plan()
    finished = read_update(case.installation)["request_id"]
    if taken == "after the plan":
        computer.take()
    else:
        render = updater._check_addition

        def taken_meanwhile(*args, **kwargs):
            render(*args, **kwargs)
            computer.take()
        monkeypatch.setattr(updater, "_check_addition", taken_meanwhile)
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start(plan)
    record = read_update(case.installation)
    # The update that had finished before stands, never the refused addition.
    assert (record["request_id"], record["phase"], record.get("addition_scope")) == (finished, "done", None)
    # Refused after the plan, nothing was written; after the render, the start's row reads cleared.
    assert [state for _rid, state in computer.rows()] == ([] if taken == "after the plan" else ["cleared"])
    assert not (computer.root / "local/web-app/fleet.yaml").exists()
    assert (computer.project / "notes.txt").read_text() == "mine\n"
    assert computer.state() == "started"
    assert computer.team() == {"state": "planned" if taken == "after the plan" else "none"}


def test_a_start_with_another_project_name_than_the_plans_lapses_and_is_checked_after_the_fingerprint(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    for other in ("first-project-2", "First Project", None, "x/y"):
        with pytest.raises(AccessDenied) as refused:
            team_start.start_team(computer.access, plan["plan_id"], plan["fingerprint"], GOAL, ALIAS, other)
        assert refused.value.code == ("preview_lapsed" if other == "first-project-2" else "setup_denied")
    assert read_update(computer.case.installation)["phase"] == "done" and computer.rows() == []
    # The name is compared only once the fingerprint matched: a wrong fingerprint refuses first, whatever the name.
    calls = []
    original = team_start._project
    monkeypatch.setattr(team_start, "_project", lambda name: calls.append(name) or original(name))
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        team_start.start_team(computer.access, plan["plan_id"], "0" * 64, GOAL, ALIAS, "first-project-2")
    assert calls == []
    # A plan kept before the name was carried has no project: it lapses rather than failing.
    with sqlite3.connect(computer.access.path) as conn:
        payload = json.loads(conn.execute("SELECT payload FROM team_plans").fetchone()[0])
        payload["project"] = "~/old"
        conn.execute("UPDATE team_plans SET payload=?", (json.dumps(payload),))
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start(plan)


def test_a_computer_that_cannot_make_the_project_refuses_project_unavailable(tmp_path, monkeypatch):
    """A failing git and a failing folder both end as project_unavailable, with nothing started."""
    from claudlobby import git_projects
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    real = git_projects._run

    def no_git(*args, **kwargs):
        raise git_projects.ProjectGitError("unavailable", "git could not run on the shared repository")
    monkeypatch.setattr(git_projects, "_run", no_git)
    with pytest.raises(AccessDenied, match="project_unavailable"):
        computer.start(plan)
    monkeypatch.setattr(git_projects, "_run", real)
    assert [state for _rid, state in computer.rows()] == ["cleared"] and not (computer.root / "local/web-app/fleet.yaml").exists()
    assert not computer.project.exists(), "a half-made repository is removed again"
    # A failing folder: the projects folder cannot be made.
    plan = computer.plan()
    real_mkdir = git_projects.Path.mkdir

    def failing_mkdir(self, *args, **kwargs):
        if self.name.endswith(".git"):
            raise PermissionError("no space")
        return real_mkdir(self, *args, **kwargs)
    monkeypatch.setattr(git_projects.Path, "mkdir", failing_mkdir)
    with pytest.raises(AccessDenied, match="project_unavailable"):
        computer.start(plan)
    monkeypatch.setattr(git_projects.Path, "mkdir", real_mkdir)
    assert computer.team() == {"state": "none"}
    # Start team can be pressed again: the same computer then starts the team.
    assert computer.start()["request_id"]


def test_git_is_given_a_short_timeout_while_a_start_holds_the_update_lock(tmp_path, monkeypatch):
    from claudlobby import git_projects
    seen = []
    real = git_projects.subprocess.run

    def spying(command, *args, **kwargs):
        if any(str(part).startswith("--git-dir=") and "claudfather-projects" in str(part) for part in command):
            seen.append(kwargs["timeout"])
        return real(command, *args, **kwargs)
    monkeypatch.setattr(git_projects.subprocess, "run", spying)
    computer = Started(tmp_path, monkeypatch)
    computer.start()
    assert seen and set(seen) == {team_start.GIT_SECONDS}


def test_a_plan_that_changed_refuses_preview_lapsed(tmp_path, monkeypatch):
    """The start checks the kept plan and its inputs: another goal, fingerprint or settings file lapse it."""
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start(plan, goal=GOAL + "!")
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start({**plan, "fingerprint": "0" * 64})
    settings = computer.case.settings
    settings.write_text((settings.read_text() if settings.exists() else "") + "# changed\n")
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start(plan)
    assert read_update(computer.case.installation)["phase"] == "done" and computer.rows() == []


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("when", ["before the yes", "after the start's checks", "while the project is made"])
def test_a_team_card_shown_before_the_connection_changed_is_asked_again(tmp_path, monkeypatch, change, when):
    computer = Started(tmp_path, monkeypatch)
    finished = read_update(computer.case.installation)["request_id"]
    plan = computer.plan()
    if when == "before the yes":
        change_connection(computer.access, change)
    else:
        name = "_inputs" if when == "after the start's checks" else "_make_project"
        step = getattr(team_start, name)

        def changed_meanwhile(*args):
            monkeypatch.setattr(team_start, name, step)
            change_connection(computer.access, change)
            return step(*args)
        monkeypatch.setattr(team_start, name, changed_meanwhile)
    with pytest.raises(AccessDenied, match="setup_denied" if change == "ended" else "preview_lapsed"):
        computer.start(plan)
    record = read_update(computer.case.installation)
    assert (record["request_id"], record["phase"], record.get("addition_scope")) == (finished, "done", None)
    assert [row[1] for row in computer.rows()] == (["cleared"] if when == "while the project is made" else [])
    assert computer.state() == "started" and computer.waiters == []
    assert not (computer.root / "local/web-app/fleet.yaml").exists()
    if change != "ended":
        assert computer.start()["request_id"] == computer.rows()[-1][0]  # a fresh card starts the team


def test_a_kept_plan_that_names_no_connection_lapses(tmp_path, monkeypatch):
    """A card from before an update: its plan was stored without one, so the person gets a fresh card."""
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    with sqlite3.connect(computer.access.path) as conn:
        kept = json.loads(conn.execute("SELECT payload FROM team_plans").fetchone()[0])
        del kept["owner_revision"], kept["binding_snapshot"]
        conn.execute("UPDATE team_plans SET payload=?", (json.dumps(kept),))
    with pytest.raises(AccessDenied, match="preview_lapsed"):
        computer.start(plan)
    assert computer.rows() == []


def test_a_started_team_answers_to_its_person_after_they_connect_again(tmp_path, monkeypatch):
    """A finished start as the computer stores it: its name stays the person's own, and nobody else's."""
    from claudlobby.plane.team_answer import _aliases
    computer = Started(tmp_path, monkeypatch)
    ids = computer.start()
    computer.case.run_job()
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    fleet = first_team_source()["fleet"]

    def names():
        return _aliases(computer.access, computer.case.installation)
    assert names() == ({fleet: ALIAS}, {fleet})
    change_connection(computer.access, "the same person")
    assert names() == ({fleet: ALIAS}, {fleet})
    change_connection(computer.access, "another person")
    assert names() == ({}, {fleet})
    change_connection(computer.access, "ended")
    assert names() == ({}, {fleet})
    connect(computer.access, pair(computer.access))
    assert names() == ({fleet: ALIAS}, {fleet})


def _interrupt(*_args, **_kwargs):
    raise KeyboardInterrupt  # what SIGHUP becomes in a run


#: Where a start dies, as a closed tab ends it: (module, function, before it runs or after it).
STOPS = {
    "after its row": (updater, "_write_team_file", "before"),
    "after the team file": (updater, "_write_team_file", "after"),
    "after the render": (updater, "_check_addition", "after"),
    "after the project folder": (team_start, "_make_project", "after"),
    "after finalizing": (updater, "prepare_application_operation", "after"),
    "after dispatch": (updater, "_run_dispatched", "after"),
    "after its mark": (team_start, "_mark", "after"),
}


def _stopped(computer, monkeypatch, stop, begin=None):
    """A start that dies at `stop`: nothing it would have undone is undone. Returns its plan id, or None for
    another start than the one with a goal (`begin`)."""
    module, name, when = STOPS[stop]
    plan = computer.plan() if begin is None else None
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_clear_quietly", lambda store: None)
        patch.setattr(team_start, "_cleared", lambda *_args: None)
        step = getattr(module, name)

        def dying(*args, **kwargs):
            if when == "after":
                step(*args, **kwargs)
            _interrupt()
        patch.setattr(module, name, dying)
        with pytest.raises(KeyboardInterrupt):
            computer.start(plan) if begin is None else begin()
    return plan and plan["plan_id"]


@pytest.mark.parametrize("stop", list(STOPS)[:4])
def test_a_start_stopped_before_finalizing_is_cleared_and_never_counts(tmp_path, monkeypatch, stop):
    """Never handed to the updater: the computer reads started and no start, the next entry clears
    it, "Update this computer" still renders, and a later start adds the team and sends the goal once."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    _stopped(computer, monkeypatch, stop)
    record = read_update(case.installation)
    assert updater.unfinalized_addition(record) and computer.rows() == [(record["request_id"], "prepared")]
    assert computer.state() == "started" and computer.team() == {"state": "none", "line": team_start.NEVER_BEGAN}
    assert team_start.team_added(computer.root, case.installation, record) is False
    assert _nothing_pending(case)
    assert not (computer.root / "local/web-app").exists()
    # The project folder stays, empty, and is reused.
    later = case.add_target()
    done = case.update(later)
    assert done["phase"] == "done" and done["health_errors"] == {} and computer.fleets() == set()
    computer.computer.revision = later
    ids = computer.start()
    assert computer.rows()[0] == (record["request_id"], "cleared")
    case.run_job()
    assert computer.fleets() == {"web-app"} and computer.state() == "team_added"
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    _sent_once(computer)


@pytest.mark.parametrize("stop", list(STOPS)[4:])
def test_a_start_stopped_after_finalizing_goes_on_and_sends_its_goal_once(tmp_path, monkeypatch, stop):
    """Finalized means approved. Undispatched, it reads started and as no start until a plain continue at
    the terminal dispatches it; dispatched, it reads team_added. Either way the team runs, a later
    update renders, and the finish sends the goal once."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    plan_id = _stopped(computer, monkeypatch, stop)
    record = read_update(case.installation)
    assert record.get("finalized", True) and not updater.unfinalized_addition(record)
    if stop == "after finalizing":
        assert record.get("job_dispatch") is None and computer.state() == "started"
        assert team_start.team_added(computer.root, case.installation, record) is False
        assert computer.team() == {"state": "none", "line": team_start.NEVER_BEGAN}
        updater.apply_or_continue(case.installation)
    else:
        assert computer.state() == "team_added"
        assert computer.team() == {"state": "launching", "request_id": record["request_id"]}
    done = case.run_job()
    assert done["phase"] == "done" and computer.fleets() == {"web-app"}
    assert computer.state() == "team_added"
    assert computer.team() == {"state": "goal_unsent", "request_id": record["request_id"]}
    ids = _ids(done, plan_id)
    assert computer.finish(ids)["messages"]["state"] == "allowed"
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    _sent_once(computer)
    assert computer.team()["state"] == "running"
    # Once a later update's record replaces the addition's, the committed team still reads as added
    # (read with such a record: the fixture's native layer cannot run an update over bot units).
    later = {**{key: value for key, value in done.items() if key != "addition_scope"}, "request_id": str(uuid4())}
    assert team_start.team_added(computer.root, case.installation, later) is True


def _edited(computer):
    """The person changes the new team's file."""
    path = computer.root / "local/web-app/fleet.yaml"
    content = path.read_bytes() + b"# mine\n"
    path.write_bytes(content)
    return path, content


@pytest.mark.parametrize("changed", [False, True], ids=["as it was", "its file changed"])
def test_a_prepared_start_that_was_never_handed_over_is_cleared_by_the_next_one(tmp_path, monkeypatch, changed):
    """Prepared to the end and then cut off: nothing is running, so the next plan clears it and shows a card.
    A team file the person changed stays beside its place, the card names it, and it holds nothing up."""
    computer = Started(tmp_path, monkeypatch)
    case, before = computer.case, read_update(computer.case.installation)["request_id"]
    _stopped(computer, monkeypatch, "after finalizing")
    request_id = read_update(case.installation)["request_id"]
    aside = kept = None
    if changed:
        path, content = _edited(computer)
        aside = updater.set_aside_path(path, request_id)
        kept = computer.kept(request_id)
    # While somebody holds the update lock, the start is still being worked on.
    with updater.UpdateStore(case.installation):
        assert computer.team() == {"state": "launching", "request_id": request_id}
        with pytest.raises(AccessDenied, match="busy"):
            computer.plan()
    assert computer.team() == {"state": "none", "line": team_start.NEVER_BEGAN}
    seen, runs = _swept_under_the_lock(computer, monkeypatch), len(case.dispatches)
    plan = computer.plan()
    assert seen and all(seen) and plan["card"].get("kept_file") == kept
    assert computer.rows() == [(request_id, "cleared")] and len(case.dispatches) == runs
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"]) == (before, "done")
    assert not (case.root / "state/update-work/render").exists()
    assert is_fresh_project(computer.project, "first-project")
    # A cleared start is over, whatever is left beside its place.
    assert computer.team() == {"state": "planned"}
    team_start.discard_plan(computer.access, plan["plan_id"])
    assert computer.team() == {"state": "none"} and computer.state() == "started"
    # The old request can never be handed over any more, and a new start runs to its end.
    with pytest.raises(updater.UpdateError, match="This start stopped before anything of it ran"):
        updater.apply_or_continue(case.installation, expected_request_id=request_id)
    ids = computer.start()
    case.run_job()
    computer.finish(ids, unattended=True)
    _sent_once(computer)
    assert computer.fleets() == {"web-app"} and computer.team()["state"] == "running"
    if changed:
        assert aside.read_bytes() == content


@pytest.mark.parametrize("cut", [(updater, "_write"), (updater, "_application_stage"),
                                 (updater, "_discard_candidate_checkout"), (updater, "_clear_team_files")],
                         ids=lambda cut: cut[1])
def test_a_clearing_that_is_cut_off_is_finished_and_never_hands_the_start_over(tmp_path, monkeypatch, cut):
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    _stopped(computer, monkeypatch, "after finalizing")
    request_id, runs = read_update(case.installation)["request_id"], len(case.dispatches)
    _edited(computer)
    owner, name = cut
    real = getattr(owner, name)

    def dying(*args, **kwargs):
        result = real(*args, **kwargs)
        if name != "_application_stage" or args[1] == "retire-render":
            _interrupt()
        return result
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, dying)
        with pytest.raises(KeyboardInterrupt):
            computer.plan()
    assert read_update(case.installation)["request_id"] == request_id
    assert computer.team() == {"state": "none", "line": team_start.NEVER_BEGAN}
    # A plain continue at the terminal finishes the clearing; it hands nothing over.
    assert updater.apply_or_continue(case.installation)["dispatch"] == "closed" and len(case.dispatches) == runs
    # Cleared by somebody else, its changed file is what is left of it (the test below); or by the next plan.
    assert computer.team()["state"] == "failed" and "kept_file" in computer.team()
    assert computer.plan()["card"]["kept_file"] == computer.kept(request_id)
    assert computer.rows() == [(request_id, "cleared")]


def test_a_prepared_addition_that_no_start_here_made_is_never_cleared(tmp_path, monkeypatch):
    """`fleet add` at the terminal prepares the same kind of record; only its own command goes on with it."""
    computer = Started(tmp_path, monkeypatch)
    _stopped(computer, monkeypatch, "after finalizing")
    record = read_update(computer.case.installation)
    with sqlite3.connect(computer.access.path) as conn:
        conn.execute("DELETE FROM team_starts")
    with pytest.raises(AccessDenied, match="busy"):
        computer.plan()
    assert read_update(computer.case.installation) == record


def test_a_prepared_start_that_cannot_be_cleared_names_the_one_way_on(tmp_path, monkeypatch):
    """The record it replaced is gone, so nothing could stand in its place: Start is not offered."""
    computer = Started(tmp_path, monkeypatch)
    _stopped(computer, monkeypatch, "after finalizing")
    request_id = read_update(computer.case.installation)["request_id"]
    (computer.root / f"state/update-before-{request_id}.json").unlink()
    assert computer.team() == {"state": "failed", "request_id": request_id, "line": team_start.ONLY_CONTINUES,
                               "bots": []}
    with pytest.raises(AccessDenied, match="busy"):
        computer.plan()
    updater.apply_or_continue(computer.case.installation)
    assert computer.case.run_job()["phase"] == "done" and computer.fleets() == {"web-app"}


def _saved(computer, **changes):
    """The update record with ``changes``, as the updater would have left it."""
    with updater.UpdateStore(computer.case.installation) as store:
        record = {**store.load(), **changes}
        store.save(record)
    return record


def _began(computer):
    """The updater's job began and its process is gone. Returns the record."""
    import subprocess
    import sys
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    with updater.UpdateStore(computer.case.installation) as store:
        record = store.load()
        record["job_dispatch"] = {**record["job_dispatch"], "state": "entered"}
        updater._begin_progress(record, entering=True)
        record["runner_progress"].update(pid=gone.pid, birth="synthetic")
        store.save(record)
    return record


@pytest.mark.parametrize("ended", ["killed", "never came", "restarted"])
def test_a_start_whose_job_is_gone_reads_failed_and_goes_on_by_its_request(tmp_path, monkeypatch, ended):
    """Killed while it ran, or the computer restarted before it began: failed, and one press goes on."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    plan_id = _stopped(computer, monkeypatch, "after its mark")
    request_id = read_update(case.installation)["request_id"]
    launching = {"state": "launching", "request_id": request_id}
    assert computer.team() == launching
    if ended == "killed":
        monkeypatch.setattr(updater, "_process_rows", lambda: {})
        _began(computer)
    elif ended == "restarted":  # and its number now belongs to a program that is as old as the job would be
        gone = _began(computer)["runner_progress"]["pid"]
        monkeypatch.setattr(updater, "_process_rows", lambda: {gone: (1, 10**9, "python3", False)})
        assert computer.team() == launching
        _saved(computer, job_clock={"pending_at": 1, "entered_at": 1})
    else:
        _saved(computer, job_clock={"pending_at": 1})  # long before this computer last started
    with updater.UpdateStore(case.installation):  # somebody is at work after all
        assert computer.team() == launching
    assert computer.team() == {"state": "failed", "request_id": request_id, "line": team_start.JOB_OVER,
                               "bots": []}
    assert updater.apply_or_continue(case.installation, expected_request_id=request_id)["job"] == {"dispatch": "started"}
    assert computer.team() == launching, "handed over again, a moment ago"
    ids = _ids(case.run_job(), plan_id)
    computer.finish(ids, unattended=True)
    _sent_once(computer)


def _bots_that_stay_down(computer, monkeypatch, why):
    """Run the updater's job with a restore that fails for these bots, each with its own error. Returns its record."""
    from claudlobby import update_operation
    real = update_operation.restore_consumer

    def restore(store, key, adapter, current, **options):
        bot = (store.load()["consumers"][key]["intent"].get("declaration") or {}).get("bot")
        if bot in why:
            raise why[bot]
        return real(store, key, adapter, current, **options)
    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "restore_consumer", restore)
        return computer.case.run_job()


def test_a_failed_start_names_its_bots_and_why(tmp_path, monkeypatch):
    """Each bot that did not come up, with one fixed word; the updater's own text, which can hold a path, stays here."""
    from claudlobby.first_use import FirstUse
    from claudlobby.git_update import UpdateError
    from claudlobby.update_services import WaitsAtFirstUse
    computer = Started(tmp_path, monkeypatch)
    ids = computer.start()
    names = sorted(yaml.safe_load((computer.root / "local/web-app/fleet.yaml").read_text())["fleet"]["bots"])
    first, second, *others = names
    record = _bots_that_stay_down(computer, monkeypatch, {
        first: WaitsAtFirstUse(FirstUse("text-style", "/private/elsewhere")), second: UpdateError("no /private/file")})
    assert record["phase"] == "done" and len(record["health_errors"]) == 2
    now = computer.team()
    assert (now["state"], now["request_id"]) == ("failed", ids["request_id"]) and "/private" not in str(now["bots"])
    assert now["bots"] == [{"name": first, "why": "waits_at_a_question"}, {"name": second, "why": "not_started"}]

    rows = {item["intent"]["declaration"].get("bot"): item for item in record["consumers"].values()
            if item["intent"].get("bot_binding")}
    data = Path(rows[second]["intent"]["bot_binding"][0]) / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / ".spawn").touch()
    (data / ".signed-out").write_text(f"{int(time.time())}\n{(data / '.spawn').stat().st_mtime_ns}\n")

    def second_is(why, restore):
        rows[second]["restore"] = restore
        _saved(computer, consumers=record["consumers"])
        assert computer.team()["bots"][1] == {"name": second, "why": why}
    second_is("not_started", "files")  # it was never started, so the refusal is an earlier session's
    second_is("signed_out", "pending")
    later = time.time() + 60
    os.utime(computer.root / ".env", (later, later))  # another sign-in was saved since
    second_is("not_started", "pending")
    second_is("other", "done")
    rows[second]["intent"]["declaration"]["fleet"] = "another-team"
    _saved(computer, consumers=record["consumers"])
    assert [bot["name"] for bot in computer.team()["bots"]] == [first]
    # The updater's job died before it was done: what it had recorded until then.
    _saved(computer, phase="restore", stage_error=None, job_outcome=None, job_clock={"pending_at": 1, "entered_at": 1})
    now = computer.team()
    assert now["line"] == team_start.JOB_OVER and now["bots"] == [{"name": first, "why": "waits_at_a_question"}]


def test_a_start_that_may_still_come_or_cannot_be_asked_for_is_launching(tmp_path, monkeypatch):
    """Handed over a moment ago, with the lock free and no job to be seen yet: launching. So is a start whose
    job cannot be asked for. The job is only asked for once the lock is free."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    _stopped(computer, monkeypatch, "after its mark")
    launching = {"state": "launching", "request_id": read_update(case.installation)["request_id"]}
    for native in ("inactive", "failed"):  # what the service manager says before the job runs, or after an earlier one
        case.job_state = native
        assert computer.team() == launching
    _saved(computer, job_clock={})  # a record that does not say when
    assert computer.team() == launching
    _began(computer)
    asked = []

    def unreadable():
        asked.append(True)
        raise OSError("synthetic")
    monkeypatch.setattr(updater, "_process_rows", unreadable)
    with updater.UpdateStore(case.installation):
        assert computer.team() == launching and not asked
    assert computer.team() == launching and asked
    monkeypatch.setattr(updater, "_process_rows", lambda: None)
    assert computer.team() == launching
    # The lock itself cannot be read: nobody can say that nobody works on it.
    monkeypatch.setattr(updater, "_process_rows", lambda: {})
    lock = case.root / "state/update.lock"
    os.link(lock, lock.with_name("another-name"))
    assert computer.team() == launching


def test_today_s_guide_refuses_preview_and_launch_on_a_started_computer(tmp_path, monkeypatch):
    """After the session check, before any lock or effect: use_team_run, on started and team_added."""
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    engine = SetupEngine(computer.access)
    request = ("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "0" * 64, "0" * 40)
    for state in ("started", "team_added"):
        assert computer.state() == state
        with pytest.raises(AccessDenied, match="use_team_run"):
            engine.preview(object(), request[0], GOAL)
        with pytest.raises(AccessDenied, match="use_team_run"):
            engine.launch(object(), *request)
        if state == "started":
            computer.start()


def test_the_parts_read_carries_the_start_and_the_revision(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    engine = SetupEngine(computer.access)
    before = engine.state(object())
    assert before["revision"] == computer.computer.revision and before["team"] == {"state": "none", "start": {"state": "none"}, "choices": 1, "requests_waiting": 0, "projects_change": None}
    ids = computer.start()
    computer.case.run_job()
    after = engine.state(object())
    assert after["computer"] == "started" and after["teams"] == 1 and after["provider"]["state"] == "linked"
    assert after["team"] == {"state": "none", "start": {"state": "goal_unsent", "request_id": ids["request_id"]},
                             "choices": 1, "requests_waiting": 0, "projects_change": None}


def test_the_computer_run_keeps_a_computer_whose_team_was_added(tmp_path, monkeypatch):
    """With no intent the run answers computer_ready; its link intent still runs and finds Claude linked."""
    from claudlobby.commands.owner_stdio import StdioRefused
    from claudlobby.plane import owner_setup
    computer = Started(tmp_path, monkeypatch)
    computer.start()
    computer.case.run_job()
    assert computer.state() == "team_added"
    with lasting_service(computer.computer):
        assert computer.computer.run().data == {"state": "computer_ready", "origin": HOST}
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    with pytest.raises(StdioRefused, match="already_linked"):
        guide.run_computer(SimpleNamespace(update_record=None, link_claude=True), computer.computer.paths(),
                           computer.access, consent=object(), profile=computer.computer.profile)


def _edit_row(computer, request_id, **changes):
    """Rewrite fields of the start's own row, as a changed row would read at the finish."""
    with sqlite3.connect(computer.access.path) as conn:
        payload = json.loads(conn.execute("SELECT payload FROM team_starts WHERE request_id=?", (request_id,)).fetchone()[0])
        payload.update(changes)
        conn.execute("UPDATE team_starts SET payload=? WHERE request_id=?", (json.dumps(payload), request_id))


def _swept_under_the_lock(computer, monkeypatch):
    """Record, for each statement that clears start rows, whether the update lock was held."""
    from contextlib import contextmanager
    seen, real = [], computer.access._connection

    @contextmanager
    def watched(**kwargs):
        with real(**kwargs) as conn:
            def trace(sql):
                if sql.startswith("UPDATE team_starts SET state='cleared'"):
                    try:
                        with updater.UpdateStore(computer.case.installation):
                            seen.append(False)
                    except updater.UpdateBusyError:
                        seen.append(True)
            conn.set_trace_callback(trace)
            yield conn
    monkeypatch.setattr(computer.access, "_connection", watched)
    return seen


def test_a_second_entry_never_clears_a_start_in_flight(tmp_path, monkeypatch):
    """Rows are never swept to cleared while the record that stands is their own and was handed over: a second
    device's entry leaves that start alone, so it still reads team_added after its update."""
    computer = Started(tmp_path, monkeypatch)
    case = computer.case
    plan_id = _stopped(computer, monkeypatch, "after dispatch")
    record = read_update(case.installation)
    assert computer.rows() == [(record["request_id"], "prepared")]
    with pytest.raises(AccessDenied, match="team_exists"):
        computer.plan()
    assert computer.rows() == [(record["request_id"], "prepared")]
    done = case.run_job()
    assert computer.state() == "team_added"
    later = {**{key: value for key, value in done.items() if key != "addition_scope"}, "request_id": str(uuid4())}
    assert team_start.team_added(computer.root, case.installation, later) is True
    assert computer.finish(_ids(done, plan_id))["messages"]["state"] == "allowed"


def test_a_start_that_raises_a_plain_update_error_refuses_busy(tmp_path, monkeypatch):
    """An UpdateError the addition raises that has no code of its own (here a team file already there)
    refuses busy, and the addition is cleared."""
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    stray = computer.root / "local/web-app"
    stray.mkdir(parents=True)
    (stray / "fleet.yaml").write_text("stray\n")
    with pytest.raises(AccessDenied, match="busy"):
        computer.start(plan)
    assert read_update(computer.case.installation)["phase"] == "done"
    assert [state for _rid, state in computer.rows()] in ([], ["cleared"])
    assert (stray / "fleet.yaml").read_text() == "stray\n"


def test_a_finish_will_not_send_a_goal_the_team_file_does_not_carry(tmp_path, monkeypatch):
    """The row's goal must be the goal written in the frozen team file: a changed row sends nothing."""
    computer = Started(tmp_path, monkeypatch)
    ids = computer.start()
    computer.case.run_job()
    _edit_row(computer, ids["request_id"], goal=GOAL + " and more")
    result = computer.finish(ids, unattended=True)
    assert result["messages"]["goal"]["state"] == "not_sent"
    assert computer.card.sent == []


def test_a_finish_refuses_an_update_that_carries_another_team_file(tmp_path, monkeypatch):
    """The update's scope must be exactly the row's team file and digest: a changed row applies nothing."""
    computer = Started(tmp_path, monkeypatch)
    ids = computer.start()
    computer.case.run_job()
    _edit_row(computer, ids["request_id"], sha256="0" * 64)
    with pytest.raises(CommandFailure):
        computer.finish(ids, unattended=True)
    assert computer.card.registered == [] and computer.card.sent == []


@pytest.mark.parametrize("changed", ["binding_snapshot", "owner_revision"])
def test_a_finish_after_the_owner_or_workspace_changed_applies_nothing(tmp_path, monkeypatch, changed):
    """The card was approved under one owner and one workspace binding: a finish that finds others
    registers nothing and sends nothing."""
    computer = Started(tmp_path, monkeypatch)
    ids = computer.start()
    computer.case.run_job()
    with sqlite3.connect(computer.access.path) as conn:
        value = json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])[changed]
    _edit_row(computer, ids["request_id"], **{changed: (value + 1 if changed == "owner_revision" else "other")})
    result = computer.finish(ids, unattended=True)
    assert result["messages"]["state"] == "stale"
    assert computer.card.registered == [] and computer.card.sent == []


def test_today_s_guide_checks_the_session_before_naming_the_team_run(tmp_path, monkeypatch):
    """A caller with no connected session is refused by the session check, not told use_team_run."""
    computer = Started(tmp_path, monkeypatch)
    engine = SetupEngine(computer.access)
    with pytest.raises(Exception) as refused:
        engine.preview(SimpleNamespace(token="x", principal="x"), "00000000-0000-4000-8000-000000000001", GOAL)
    assert getattr(refused.value, "code", None) != "use_team_run"


# The parts read's team.start says Running only while core can back it up. A start's row is kept for good and
# says the start finished, not that its team runs now: a team removed from the committed configuration ends it,
# and the owner process's live poll (sampler.team_live) says whether its bots run.

def _running(computer):
    """A team started, run and finished: its start reads running."""
    ids = computer.start()
    computer.case.run_job()
    computer.finish(ids, unattended=True)
    assert computer.team() == {"state": "running", "request_id": ids["request_id"], "goal": {"state": "sent"}}
    return ids


def _committed_now(monkeypatch, fleets):
    """The committed configuration as a later change left it: these teams; None for one that cannot be read."""
    from claudlobby import active_config
    from claudlobby.config_plan import PlanError
    real = active_config.read_current_config

    def read(root, **kwargs):
        if fleets is None:
            raise PlanError("effective configuration is missing or invalid")
        return {**real(root, **kwargs), "fleets": {name: {} for name in fleets}}
    monkeypatch.setattr(active_config, "read_current_config", read)


def test_a_started_team_removed_from_the_configuration_is_over(tmp_path, monkeypatch):
    """Its start reads as nothing started, in the parts read too, so the view never says it runs."""
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    _running(computer)
    _committed_now(monkeypatch, set())
    assert computer.team() == {"state": "none"}
    asked = []
    after = SetupEngine(computer.access, live=lambda fleet: asked.append(fleet) or UP).state(object())
    assert after["teams"] == 0 and after["team"]["start"] == {"state": "none"}
    assert asked == [], "an ended start asks nothing of the live poll"


def test_an_older_settled_start_with_a_newer_team_configuration(tmp_path, monkeypatch):
    """A configuration that replaced the team ends its start; one that still lists it beside another keeps it."""
    computer = Started(tmp_path, monkeypatch)
    ids = _running(computer)
    _committed_now(monkeypatch, {"web-app", "another-team"})
    assert computer.team()["state"] == "running"
    _committed_now(monkeypatch, {"another-team"})
    assert computer.team() == {"state": "none"}
    # A configuration that cannot be read says nothing of the team: the start stands, and only liveness says it runs.
    _committed_now(monkeypatch, None)
    assert team_start.team_state(computer.access, computer.case.installation, live=lambda fleet: None) == {
        "state": "running", "request_id": ids["request_id"], "goal": {"state": "sent"}, "live": "unknown", "down": None}


@contextmanager
def _broken(path, how="damaged"):
    """The file as damage would leave it: other bytes, no permission to read it, or gone. Put back after."""
    kept, mode = path.read_bytes(), path.stat().st_mode
    if how == "damaged":
        path.write_bytes(b"{" * 600)
    elif how == "closed":
        path.chmod(0)
    else:
        path.unlink()
    try:
        yield
    finally:
        if how == "closed":
            path.chmod(mode)
        path.write_bytes(kept)
        path.chmod(mode)


def test_a_running_team_s_computer_says_what_it_cannot_read(tmp_path, monkeypatch):
    """Real files, broken one at a time on a computer whose team runs. No answer is "nothing" for one of them."""
    from claudlobby.plane.db import db_file
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    engine = SetupEngine(computer.access, live=lambda fleet: UP)
    running = {"state": "running", "request_id": _running(computer)["request_id"], "goal": {"state": "sent"}, **UP}
    config, record, database = computer.root / "state/config.json", computer.root / "state/update.json", db_file(computer.root)

    def said():
        state, requests = engine.state(object()), engine.requests(object())
        assert requests == {**requests, "version": 1, "requests": [], "more": False}
        assert (state["team"]["requests_waiting"] is None) == (requests["unread"] != [])
        return (state["computer"], state["teams"], state["team"]["start"], state["team"]["projects_change"],
                state["team"]["requests_waiting"], requests["unread"])

    whole = ("started", 1, running, None, 0, [])
    assert said() == whole, "a team nobody has asked anything of has a true 0"
    for how in ("damaged", *(("closed",) if os.geteuid() else ())):
        with _broken(config, how):
            # Its last update still says that a start added the team, so the computer is still started.
            assert said() == ("started", None, {**running, "down": None}, None, None, None), how
        with _broken(record, how):
            # The team is still listed, so the computer is still started.
            assert said() == ("started", 1, {"state": "unknown"}, {"state": "unknown", "request_id": None}, 0, []), how
    for how in ("damaged", "gone"):
        with _broken(database, how):
            assert said() == ("started", 1, running, None, None, ["web-app"]), how
    assert said() == whole


def test_a_start_that_cannot_be_read_is_unknown_and_nothing_acts_on_it(tmp_path, monkeypatch):
    """``team_state`` raises when it cannot tell, so the run that starts a team and a project change refuse;
    the parts read says ``unknown``. A lease or a configuration that was never made is still ``none``."""
    from claudlobby.plane.owner_access import AccessUnavailable
    from claudlobby.plane.team_projects import _waiting
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    engine, installation = SetupEngine(computer.access), computer.case.installation
    lease, config, record = (computer.root / "state" / name for name in ("team-plan.lock", "config.json", "update.json"))
    shown = lambda: engine.state(object())["team"]["start"]  # noqa: E731

    def unknown():
        assert shown() == {"state": "unknown"}
        with pytest.raises(AccessUnavailable):
            computer.team()
        with pytest.raises(AccessUnavailable):
            _waiting(computer.access, installation)

    assert not lease.exists() and shown() == {"state": "none"}, "no plan was ever made here"
    with _broken(record):
        said = engine.state(object())  # and ``not_started`` beside it says no more than that
        assert (said["computer"], said["teams"], said["team"]["start"]) == ("not_started", 0, {"state": "unknown"})
        assert said["team"]["state"] == "launch_unfinished", "the pair a view goes by: stay in the workspace"
    lease.symlink_to(record)  # a lease this account did not make: nobody can say whether a plan is being made
    unknown()
    lease.unlink()
    _stopped(computer, monkeypatch, list(STOPS)[0])  # reserved, and never handed to the updater
    assert shown() == {"state": "none", "line": team_start.NEVER_BEGAN}
    with _broken(record, "gone"):  # with no record, only the configuration says whether its team was added
        assert shown() == {"state": "none"}
        with _broken(config, "damaged"):
            unknown()
        with _broken(config, "gone"):
            assert shown() == {"state": "none"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 folder")
def test_a_plan_s_lease_in_a_folder_that_cannot_be_opened_is_not_no_plan(tmp_path):
    from claudlobby.plane.owner_access import AccessUnavailable
    state = tmp_path / "state"
    state.mkdir()
    assert team_start._planning_now(tmp_path) is False
    state.chmod(0)
    try:
        with pytest.raises(AccessUnavailable):
            team_start._planning_now(tmp_path)
    finally:
        state.chmod(0o700)


def test_a_started_team_that_stopped_says_so_by_the_owner_door_s_live_poll(tmp_path, monkeypatch):
    """The owner door's parts read carries the view's own live poll: up, then down once the team's bots stop."""
    from tests.test_owner_ssh_api import canonical_app
    computer = Started(tmp_path, monkeypatch)
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    ids = _running(computer)
    app = canonical_app(computer.access, monkeypatch)
    sampler = app.read_app.app.state.sampler
    engine = app.connected_setup.engine
    running = {"state": "running", "request_id": ids["request_id"], "goal": {"state": "sent"}}
    lead, gone, engineer = ({"fleet": "web-app", "bot": bot, "status": status}
                            for bot, status in [("lead", "up"), ("left-the-team", "down"), ("engineer", "down")])
    for panes, live, down in [
            ([], "sampling", None), ([lead], "up", []),
            ([lead, gone, engineer, engineer], "up", ["engineer"]),  # one that is up hides nobody; one that left is not named
            ([{**lead, "status": "down"}, {"fleet": "other", "bot": "lead", "status": "up"}], "down", ["lead"])]:
        sampler._panes = panes
        assert engine.state(object())["team"]["start"] == {**running, "live": live, "down": down}, live
    # Without a live poll (today's guide, the stdio run) the start says nothing of liveness, as before.
    assert computer.team() == running


def test_team_live_reads_the_live_poll_s_cache_for_one_team():
    from claudlobby.plane.sampler import team_live
    from tests.test_plane_two_fleets import _Sampler

    up, down, sampling = ({"fleet": "web-app", "bot": bot, "status": status}
                          for bot, status in [("lead", "up"), ("coder", "down"), ("tester", "sampling")])
    assert team_live(_Sampler([down, up, sampling]), "web-app") == {"live": "up", "down": ["coder"]}
    assert team_live(_Sampler([down]), "web-app") == {"live": "down", "down": ["coder"]}
    assert team_live(_Sampler([down, sampling]), "web-app") == {"live": "sampling", "down": ["coder"]}, "no evidence is not down"
    assert team_live(_Sampler([{**down, "fleet": "other"}]), "web-app") == {"live": "sampling", "down": None}, "not found yet"
    stopped, no_tmux, broken = _Sampler([up]), _Sampler([up]), _Sampler([up])
    stopped.snapshot = lambda: {"panes": [up], "sampler_running": False}
    no_tmux.available = False
    broken.snapshot = lambda: {}["no cache"]
    for poll in (stopped, no_tmux, broken):
        assert team_live(poll, "web-app") is None, "no live poll runs"
