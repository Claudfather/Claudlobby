"""Changing a team's projects from the workspace: the plan, the card and the change
(claudlobby/plane/team_projects.py), the computer run's project intent (host_owner_setup._project_run),
and the git reads they stand on (git_projects.usable_local_project, copy_matches, root_commits).

The run's end-to-end cases use tests/test_team_start.py's `Started` computer with its first team
running: the updater's own stages, the real team file and the real reviewed updater
(projects_edit). The open-work reads use tests/test_team_answer.py's real Plane records.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import git_projects as gp, projects_edit, task_operations as tasks, task_permissions as permissions
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.config import GitProject
from claudlobby.git_update import read_update
from claudlobby.plane import mission_read, team_answer, team_projects, team_running, team_start
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.report_payload import ReportPayload
from claudlobby.task_queries import show_task
from tests.test_project_create import git
from tests.test_task_operations import _manager_route
from tests.test_team_answer import Team, _merge_request, estate, tmp_path  # noqa: F401


# --- the git reads --------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return (tmp_path / "home").resolve()


def _shared(home, name):
    path = home / "claudfather-projects" / f"{name}.git"
    gp.create_local_project(path, name)
    return path


def _hand_made(home, name, branch="main", text="mine\n"):
    """A bare repository made by hand, with one commit pushed to ``branch``."""
    path = home / "claudfather-projects" / f"{name}.git"
    path.parent.mkdir(parents=True, exist_ok=True)
    assert git("init", "--quiet", "--bare", str(path)).returncode == 0
    work = home / f"work-{name}"
    assert git("init", "--quiet", str(work)).returncode == 0
    (work / "README").write_text(text)
    git("add", "README", cwd=work)
    assert git("commit", "-qm", "First", cwd=work).returncode == 0
    assert git("push", "-q", str(path), f"HEAD:refs/heads/{branch}", cwd=work).returncode == 0
    return path


def _clone(origin, bot):
    destination = bot / "projects" / origin.name.removesuffix(".git")
    assert git("clone", "--quiet", str(origin), str(destination)).returncode == 0
    return destination


def test_a_hand_made_bare_repository_with_main_is_usable(home, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert gp.usable_local_project(_shared(home, "notes"), data)  # core's own hook is no stranger
    assert gp.usable_local_project(_hand_made(home, "scratch"), data)


def test_a_repository_that_is_not_usable_is_refused(home, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert not gp.usable_local_project(_hand_made(home, "master", branch="master"), data)  # no main
    plain = home / "claudfather-projects" / "plain.git"
    plain.mkdir(parents=True)
    assert not gp.usable_local_project(plain, data)
    assert not gp.usable_local_project(home / "claudfather-projects" / "absent.git", data)
    link = home / "claudfather-projects" / "link.git"
    link.symlink_to(_hand_made(home, "target"))
    assert not gp.usable_local_project(link, data)
    inside = data / "inside.git"
    gp.create_local_project(inside, "inside")
    assert not gp.usable_local_project(inside, data)  # under the data root
    worktree = home / "work-target"
    assert not gp.usable_local_project(worktree / ".git", data)  # not bare


def test_a_push_guard_core_did_not_write_is_left_alone(home, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    hooked = _hand_made(home, "hooked")
    (hooked / "hooks" / "pre-receive").write_text("#!/bin/sh\nexit 0\n")
    assert not gp.usable_local_project(hooked, data)
    elsewhere = _hand_made(home, "elsewhere")
    assert git("--git-dir", str(elsewhere), "config", "core.hooksPath", "/srv/hooks").returncode == 0
    assert not gp.usable_local_project(elsewhere, data)
    ours = _hand_made(home, "ours")
    assert git("--git-dir", str(ours), "config", "core.hooksPath", "hooks").returncode == 0
    assert gp.usable_local_project(ours, data)


def test_a_copy_matches_only_a_clone_of_the_origin_that_holds_its_root(home, tmp_path):
    notes = _shared(home, "notes")
    project = GitProject("notes", local=str(notes))
    roots = gp.root_commits(notes)
    assert len(roots) == 1 and gp.root_commits(_hand_made(home, "empty", branch="other")) == ()
    lead, engineer, reviewer = tmp_path / "lead", tmp_path / "engineer", tmp_path / "reviewer"
    _clone(notes, lead)
    assert gp.copy_matches(lead, project, roots)
    assert not gp.copy_matches(engineer, project, roots)  # no copy
    assert not gp.copy_matches(lead, project, ())  # nothing to prove it by
    _clone(_hand_made(home, "other"), engineer)
    (engineer / "projects" / "other").rename(engineer / "projects" / "notes")
    assert not gp.copy_matches(engineer, project, roots)  # a clone of another URL
    (reviewer / "projects").mkdir(parents=True)
    (reviewer / "projects" / "notes").symlink_to(lead / "projects" / "notes")
    assert not gp.copy_matches(reviewer, project, roots)  # a link
    (reviewer / "projects" / "notes").unlink()
    (reviewer / "projects" / "notes").mkdir()
    assert not gp.copy_matches(reviewer, project, roots)  # not a clone


def test_a_recreated_repository_s_old_copy_never_matches(home, tmp_path, monkeypatch):
    notes = _hand_made(home, "notes")
    project = GitProject("notes", local=str(notes))
    lead = tmp_path / "lead"
    _clone(notes, lead)
    assert gp.copy_matches(lead, project, gp.root_commits(notes))
    import shutil
    shutil.rmtree(notes)
    shutil.rmtree(home / "work-notes")
    notes = _hand_made(home, "notes", text="started again\n")  # same path, a new history
    assert not gp.copy_matches(lead, project, gp.root_commits(notes))


def test_a_copy_read_runs_bare_and_bounded(home, tmp_path, monkeypatch):
    notes = _shared(home, "notes")
    project = GitProject("notes", local=str(notes))
    _clone(notes, tmp_path / "lead")
    roots = gp.root_commits(notes)
    seen = []
    run = subprocess.run

    def spy(args, **kwargs):
        seen.append((args, kwargs["env"], kwargs["timeout"], kwargs["cwd"]))
        return run(args, **kwargs)
    monkeypatch.setattr(gp.subprocess, "run", spy)
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    assert gp.copy_matches(tmp_path / "lead", project, roots) and len(seen) == 2
    for args, env, timeout, cwd in seen:
        assert args[:2] in (["git", "config"], ["git", f"--git-dir={tmp_path / 'lead/projects/notes/.git'}"])
        assert args[1] == "config" or args[2:4] == ["cat-file", "-e"]
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == os.devnull and "GIT_DIR" not in env
        assert timeout <= gp.COPY_READ_SECONDS and cwd == "/"

    def hung(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    monkeypatch.setattr(gp.subprocess, "run", hung)
    with pytest.raises(gp.ProjectGitError):
        gp.copy_matches(tmp_path / "lead", project, ("a" * 40,))


def test_a_hooks_folder_that_is_a_link_or_holds_another_hook_is_refused(home, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    linked = _hand_made(home, "linked")
    import shutil
    shutil.rmtree(linked / "hooks")
    elsewhere = tmp_path / "elsewhere-hooks"
    elsewhere.mkdir()
    (linked / "hooks").symlink_to(elsewhere)
    assert not gp.usable_local_project(linked, data)
    # The guard never writes through a linked hooks folder, even when asked directly.
    with pytest.raises(gp.ProjectGitError):
        gp._guard(linked)
    assert list(elsewhere.iterdir()) == []
    for hook in ("update", "post-receive", "reference-transaction", "proc-receive"):
        other = _hand_made(home, f"with-{hook}")
        (other / "hooks" / hook).write_text("#!/bin/sh\nexit 0\n")
        (other / "hooks" / hook).chmod(0o755)
        assert not gp.usable_local_project(other, data), hook
        (other / "hooks" / hook).chmod(0o644)  # a file git would never run
        assert gp.usable_local_project(other, data), hook
    sample = _hand_made(home, "sample-link")
    (sample / "hooks" / "update.sample").unlink()
    (sample / "hooks" / "update.sample").symlink_to(elsewhere)
    assert not gp.usable_local_project(sample, data)
    plain = _hand_made(home, "no-hooks")
    shutil.rmtree(plain / "hooks")
    assert gp.usable_local_project(plain, data)  # absent is fine: the guard makes a real one
    gp._guard(plain)
    assert (plain / "hooks").is_dir() and not (plain / "hooks").is_symlink()


@pytest.mark.parametrize("borrowed", ["alternates", "commondir", "objects-link"])
def test_a_copy_that_borrows_its_objects_never_matches(home, tmp_path, borrowed):
    notes = _shared(home, "notes")
    project = GitProject("notes", local=str(notes))
    roots = gp.root_commits(notes)
    copy = _clone(_hand_made(home, "other"), tmp_path / "lead")
    git("--git-dir", str(copy / ".git"), "config", "remote.origin.url", project.clone_url)
    copy.rename(tmp_path / "lead" / "projects" / "notes")
    git_dir = tmp_path / "lead" / "projects" / "notes" / ".git"
    assert gp.copy_state(tmp_path / "lead", project) == "made"
    assert not gp.copy_matches(tmp_path / "lead", project, roots)  # its own objects lack the root
    if borrowed == "alternates":
        (git_dir / "objects" / "info").mkdir(exist_ok=True)
        (git_dir / "objects" / "info" / "alternates").write_text(f"{notes / 'objects'}\n")
    elif borrowed == "commondir":
        (git_dir / "commondir").write_text(f"{notes}\n")
    else:
        import shutil
        shutil.rmtree(git_dir / "objects")
        (git_dir / "objects").symlink_to(notes / "objects")
    assert not gp.copy_matches(tmp_path / "lead", project, roots)


def test_a_copy_s_origin_reads_as_text_only_when_it_is_plain(home, tmp_path):
    notes = _shared(home, "notes")
    project = GitProject("notes", local=str(notes))
    git_dir = _clone(notes, tmp_path / "lead") / ".git"
    assert gp.copy_state(tmp_path / "lead", project) == "made"
    assert gp.plain_origin_url(git_dir) == project.clone_url  # what git itself reads
    config = (git_dir / "config").read_text()
    head = '[remote "origin"]'
    for text, expected in [
        (config.replace(head, '[Remote "origin"]').replace("\turl =", "\tURL ="), project.clone_url),
        ("# note\n" + config, project.clone_url),
        (config.replace(head, '[remote "Origin"]'), None),  # the subsection is case-sensitive
        (config.replace(head, "[remote.origin]"), None),
        (config.replace(head, head + " url = /elsewhere"), None),
        (config + '[remote "origin"]\n\turl = /elsewhere\n', None),
        (config.replace(f"url = {notes}", f'url = "{notes}"'), None),
        (config.replace(f"url = {notes}", f"url = {notes} # here"), None),
        (config.replace(f"url = {notes}", f"url = {notes}\\"), None),
        (config + "not an entry!\n", None),
    ]:
        (git_dir / "config").write_text(text)
        assert gp.plain_origin_url(git_dir) == expected, text
    (git_dir / "config").write_text(config)
    (git_dir / "config").rename(git_dir / "real-config")
    (git_dir / "config").symlink_to(git_dir / "real-config")
    assert gp.plain_origin_url(git_dir) is None
    assert gp.plain_origin_url(tmp_path / "absent") is None


def test_a_git_timeout_never_extends_an_enclosing_one():
    with gp.git_timeout(2):
        with gp.git_timeout(20):
            assert gp._TIMEOUT.get() == 2
        with gp.git_timeout(1):
            assert gp._TIMEOUT.get() == 1


# --- the plan's refusals, in order ----------------------------------------------------------------

class Plan:
    """Every reading ``plan_change`` makes, as stand-ins that each refuse when told to."""

    def __init__(self, tmp_path, monkeypatch):
        self.refuse = set()
        self.bots = [{"bot": bot, "fleet": "web-app", "step": "none"} for bot in ("engineer", "lead", "reviewer")]
        self.calls = []
        self.access = SimpleNamespace(root=tmp_path, _now=lambda: 1000.0)
        self.package = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path))
        from claudlobby import git_update

        def owner(access):
            if "setup_denied" in self.refuse:
                raise AccessDenied("setup_denied")
            return (7, "binding")
        monkeypatch.setattr(team_answer, "_owner", owner)
        monkeypatch.setattr(team_start, "_committed", lambda root, installation: set() if "no_team" in self.refuse else {"web-app"})
        monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "quiesce", "request_id": "1"} if "busy" in self.refuse else None)
        monkeypatch.setattr(team_start, "team_state", lambda access, installation: {
            "state": "goal_unsent" if "goal_unsent" in self.refuse else "running"})
        monkeypatch.setattr(team_start, "finish_waits", lambda access, installation, state: state["state"] == "goal_unsent")

        def preview(package, fleet, op, name, *, origin=None):
            self.calls.append(("preview", op, name, origin))
            if "engine" in self.refuse:
                raise projects_edit.ProjectsRefused("last_project")
            projects = sorted({"first-project", name}) if op == "add" else ["first-project"]
            return ({"fleet": fleet, "change": {"op": op, "name": name, "origin": origin or {"local": str(team_projects.project_path(name))}},
                     "projects": projects, "restart": ["web-app/a-stopped-one"], "other_teams": False,
                     "request_id": "11111111-1111-4111-8111-111111111111"}, lambda authority: "review:" + authority)
        monkeypatch.setattr(projects_edit, "preview_unlabelled", preview)

        def restarting(access, package, fleet, _only=None):
            if "too_many_bots" in self.refuse:
                raise AccessDenied("too_many_bots")
            return self.bots
        monkeypatch.setattr(team_projects, "restarting", restarting)

        def usable(path, data_root):
            if "project_unavailable" in self.refuse:
                raise gp.ProjectGitError("unavailable", "x")
            return "not_a_project" not in self.refuse
        monkeypatch.setattr(gp, "usable_local_project", usable)

        def project(name):
            if "project_exists" in self.refuse:
                raise AccessDenied("project_exists")
            return team_projects.project_path(name)
        monkeypatch.setattr(team_start, "_project", project)
        monkeypatch.setattr(team_start, "_in_teams", lambda access, package: set())
        def copies(access, package, fleet, name, path, roots, *, deadline):
            self.calls.append(("copies", roots))
            if "copy_differs" in self.refuse:
                raise AccessDenied("copy_differs")
            if "unreadable" in self.refuse:
                raise AccessDenied("unreadable")
            return {}, frozenset()
        monkeypatch.setattr(team_projects, "_copies", copies)

        def in_use(access, package, fleet, name, *, deadline):
            self.calls.append(("in_use",))
            if "unreadable" in self.refuse:
                raise AccessDenied("unreadable")
            return "Ship the shop" if "project_in_use" in self.refuse else None
        monkeypatch.setattr(team_projects, "_in_use", in_use)

    def plan(self, intent, name="notes", fleet="web-app"):
        return team_projects.plan_change(self.access, self.package, intent, fleet, name)


ORDER = {
    "add_project": ["setup_denied", "no_team", "busy", "goal_unsent", "engine", "too_many_bots", "not_a_project",
                    "copy_differs"],
    "new_project": ["setup_denied", "no_team", "busy", "goal_unsent", "engine", "too_many_bots", "project_exists",
                    "copy_differs"],
    "remove_project": ["setup_denied", "no_team", "busy", "goal_unsent", "engine", "too_many_bots", "project_in_use"],
}


@pytest.mark.parametrize("intent", sorted(ORDER))
def test_each_refusal_comes_in_the_run_s_order(tmp_path, monkeypatch, intent, home):
    plan = Plan(tmp_path, monkeypatch)
    order = ORDER[intent]
    for index, refusal in enumerate(order):
        plan.refuse = set(order[index:])
        with pytest.raises(AccessDenied) as refused:
            plan.plan(intent)
        assert refused.value.code == ("last_project" if refusal == "engine" else refusal), (intent, refusal)
    plan.refuse = set()
    assert plan.plan(intent).card["name"] == "notes"


def test_git_trouble_and_unreadable_work_refuse_on_their_own(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    plan.refuse = {"project_unavailable"}
    with pytest.raises(AccessDenied, match="^project_unavailable$"):
        plan.plan("add_project")
    plan.refuse = {"unreadable"}
    with pytest.raises(AccessDenied, match="^unreadable$"):
        plan.plan("remove_project")
    # Open work refuses only a Remove: an Add or a New restarts the bots, and the card says so.
    plan.refuse = {"project_in_use"}
    assert plan.plan("add_project").card and plan.plan("new_project").card
    with pytest.raises(team_projects.ProjectInUse) as refused:
        plan.plan("remove_project")
    assert refused.value.code == "project_in_use" and refused.value.title == "Ship the shop"


@pytest.mark.parametrize("intent", ["add_project", "new_project"])
def test_reads_past_their_budget_refuse_unreadable(tmp_path, monkeypatch, intent, home):
    plan = Plan(tmp_path, monkeypatch)
    monkeypatch.setattr(team_projects, "READ_SECONDS", 0)
    with pytest.raises(AccessDenied, match="^unreadable$"):
        plan.plan(intent)


def test_an_open_work_title_is_one_bounded_line(monkeypatch):
    from claudlobby.commands import owner_stdio
    assert team_projects.bounded_title("Ship\x00 the\nshop\u202e ") == "Ship the shop"
    title = team_projects.ProjectInUse("\U0001f600" * 100_000 + "\x1b[2J").title
    assert len(title) == team_projects.TITLE_LIMIT and title.endswith("\u2026") and title.isprintable()
    frame = owner_stdio.wire({"code": "project_in_use", "task_title": title, "retry": False, "state": "error",
                              "version": 1, "type": "error", "seq": 9, "session_id": "s" * 32})
    assert len(frame) < owner_stdio.OUTPUT_BYTES


@pytest.mark.parametrize("intent, fleet, name", [("move_to_project", "web-app", "notes"), ("add_project", "-x", "notes"),
                                                 ("add_project", "web-app", "Notes"), ("add_project", "web-app", None)])
def test_a_change_the_intent_cannot_carry_is_invalid(tmp_path, monkeypatch, intent, fleet, name, home):
    plan = Plan(tmp_path, monkeypatch)
    with pytest.raises(AccessDenied, match="^invalid_request$"):
        team_projects.plan_change(plan.access, plan.package, intent, fleet, name)
    assert plan.calls == []


@pytest.mark.parametrize("intent", sorted(ORDER))
def test_the_card_has_exactly_its_keys(tmp_path, monkeypatch, intent, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan(intent)
    card = change.card
    assert tuple(sorted(card)) == team_projects.CARD_KEYS
    assert card["origin"] == {"local": "~/claudfather-projects/notes.git"} and card["name"] == "notes"
    assert ("notes" in card["projects"]) is (intent != "remove_project")
    assert card["bots"] == plan.bots and card["request_id"] == "11111111-1111-4111-8111-111111111111"
    assert card["expires_at"] == 1000.0 + 600 == change.expires_at and card["fleet"] == "web-app"
    origin = {"local": str(team_projects.project_path("notes"))} if intent != "remove_project" else None
    assert plan.calls[0] == ("preview", "add" if intent != "remove_project" else "remove", "notes", origin)
    assert plan.calls[1:] == ([("in_use",)] if intent == "remove_project" else [("copies", None)])


# --- after the yes ----------------------------------------------------------------------------------

def _digest(change, expires_at=None, card=None):
    """The card's digest as the guide shows it: its action, the card and the proposal's expiry."""
    from claudlobby.stdio_json import wire
    proposal = {"action": change.intent, "scope": card or change.card,
                "expires_at": change.expires_at if expires_at is None else expires_at}
    return hashlib.sha256(wire(proposal).rstrip(b"\n")).hexdigest()


def _approve(change):
    change.approved(_digest(change), change.expires_at)


def test_the_label_binds_the_owner_the_binding_the_request_and_the_approved_card(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan("new_project")
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        change.authority()  # no yes yet
    shown = _digest(change)
    other_card = {**change.card, "projects": ["first-project"]}
    for digest, expires_at in ((None, change.expires_at), ("D" * 64, change.expires_at), ("d" * 63, change.expires_at),
                               (1, change.expires_at), ("d" * 64, change.expires_at), (shown, None), (shown, True),
                               (shown, change.expires_at + 1), (_digest(change, card=other_card), change.expires_at),
                               (_digest(change, change.expires_at + 1), change.expires_at + 1)):
        with pytest.raises(AccessDenied, match="^invalid_request$"):
            change.approved(digest, expires_at)
    # The yes binds this very card: its digest is recomputed from the card, at an expiry no later than its own.
    change.approved(_digest(change, change.expires_at - 5), change.expires_at - 5)
    change.approved(shown, change.expires_at)
    expected = "workspace-card:" + hashlib.sha256(json.dumps(
        [7, "binding", change.request_id, shown], separators=(",", ":")).encode()).hexdigest()
    assert change.authority() == change.authority() == expected
    other = plan.plan("new_project")
    other.approved(_digest(other, other.expires_at - 1), other.expires_at - 1)
    assert other.authority() != expected
    # The owner is read fresh each time: a change of owner or binding lapses it.
    monkeypatch.setattr(team_answer, "_owner", lambda access: (8, "binding"))
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        change.authority()
    plan.refuse = {"setup_denied"}
    monkeypatch.setattr(team_answer, "_owner", lambda access: (_ for _ in ()).throw(AccessDenied("setup_denied")))
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        change.authority()


@pytest.mark.parametrize("intent, changed, code", [
    ("new_project", "owner", "preview_lapsed"), ("add_project", "owner", "preview_lapsed"),
    ("remove_project", "owner", "preview_lapsed"),
    ("new_project", "copy_differs", "copy_differs"), ("add_project", "copy_differs", "copy_differs"),
    ("add_project", "unreadable", "unreadable"),
])
def test_stands_says_what_the_card_stood_on_that_changed(tmp_path, monkeypatch, intent, changed, code, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan(intent)
    change.stands()
    if changed == "owner":
        monkeypatch.setattr(team_answer, "_owner", lambda access: (8, "binding"))
    else:
        plan.refuse = {changed}
    with pytest.raises(AccessDenied) as refused:
        change.stands()
    assert refused.value.code == code and type(refused.value) is AccessDenied


def test_stands_reads_copies_with_the_card_s_roots_and_leaves_open_work_to_the_lock(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan("add_project")
    change.added.roots = ("a" * 40,)
    del plan.calls[:]
    change.stands()
    assert plan.calls == [("copies", ("a" * 40,))]  # the roots read for the card, never read again
    remove = plan.plan("remove_project")
    del plan.calls[:]
    plan.refuse = {"project_in_use"}
    remove.stands()
    assert plan.calls == []


def _applied(monkeypatch, plan, intent, *, raises=None, previous=None, reserved=None):
    """``apply`` with the reviewed updater as a stand-in that records its call, then raises ``raises``."""
    from claudlobby import git_update
    change = plan.plan(intent)
    _approve(change)
    calls = []
    records = iter([previous, reserved])
    monkeypatch.setattr(git_update, "read_update", lambda installation: next(records, None))

    def apply_projects(package, fleet, edit, request_id, review, *, authorize, guard):
        calls.append((fleet, edit, request_id, review, authorize()))
        with guard():
            pass
        if raises is not None:
            raise raises
        return {"phase": "quiesce"}
    monkeypatch.setattr(projects_edit, "apply_projects", apply_projects)
    return change, calls


def test_apply_dispatches_the_reviewed_change_under_the_card_s_label(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    change, calls = _applied(monkeypatch, plan, "new_project")
    assert change.apply() == {"state": "projects_changing", "request_id": change.request_id}
    label = change.authority()
    assert calls == [("web-app", change.change, change.request_id, "review:" + label, label)]


@pytest.mark.parametrize("raises, previous, code", [
    (projects_edit.ProjectsRefused("busy", "busy"), None, "busy"),
    (projects_edit.ProjectsRefused("preview_lapsed", "changed"), None, "preview_lapsed"),
    (projects_edit.ProjectsRefused("team_file_edited"), None, "preview_lapsed"),
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"), None, "preview_lapsed"),
    # A candidate check that refuses this team's projects change again: something else waits.
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"),
     {"mission_refused": True, "mission_edit": {"kind": "projects", "fleet": "web-app"}}, "needs_update"),
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"),
     {"mission_refused": True, "mission_edit": {"kind": "projects", "fleet": "web-app"},
      "stage_error": {"stage": "prepare", "detail": "another team"}}, "needs_update"),
    # One that ended because a bot was at work had passed that check: this is the first time.
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"),
     {"mission_refused": True, "mission_edit": {"kind": "projects", "fleet": "web-app"},
      "stage_error": {"stage": "quiesce", "detail": "a bot was at work"}}, "preview_lapsed"),
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"),
     {"mission_refused": True, "mission_edit": {"fleet": "web-app"}}, "preview_lapsed"),  # a mission edit's
    (projects_edit.ProjectsRefused("preview_lapsed", "conflict"),
     {"mission_refused": True, "mission_edit": {"kind": "projects", "fleet": "other"}}, "preview_lapsed"),
    (projects_edit.ProjectsRefused("preview_lapsed", "changed"),
     {"mission_refused": True, "mission_edit": {"kind": "projects", "fleet": "web-app"}}, "preview_lapsed"),
])
def test_apply_says_what_the_updater_refused(tmp_path, monkeypatch, raises, previous, code, home):
    plan = Plan(tmp_path, monkeypatch)
    change, _calls = _applied(monkeypatch, plan, "add_project", raises=raises, previous=previous)
    with pytest.raises(AccessDenied) as refused:
        change.apply()
    assert refused.value.code == code


def test_a_failure_after_the_change_was_reserved_is_unconfirmed(tmp_path, monkeypatch, home):
    from claudlobby.git_update import UpdateError
    plan = Plan(tmp_path, monkeypatch)
    change, _ = _applied(monkeypatch, plan, "add_project", raises=UpdateError("dispatch"),
                         reserved={"request_id": "11111111-1111-4111-8111-111111111111"})
    with pytest.raises(AccessDenied, match="^change_unconfirmed$"):
        change.apply()
    change, _ = _applied(monkeypatch, plan, "add_project", raises=UpdateError("authorize refused"), reserved=None)
    with pytest.raises(UpdateError):
        change.apply()


def test_a_run_that_is_stopped_after_the_change_was_reserved_is_unconfirmed(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    change, _ = _applied(monkeypatch, plan, "add_project", raises=KeyboardInterrupt(),
                         reserved={"request_id": "11111111-1111-4111-8111-111111111111"})
    with pytest.raises(AccessDenied, match="^change_unconfirmed$"):
        change.apply()
    # Before that nothing was taken on, and the run ends as any other that is stopped.
    change, _ = _applied(monkeypatch, plan, "add_project", raises=KeyboardInterrupt(), reserved=None)
    with pytest.raises(KeyboardInterrupt):
        change.apply()


@pytest.mark.parametrize("intent, refusal", [("remove_project", "project_in_use"), ("add_project", "copy_differs"),
                                             ("new_project", "copy_differs"), ("new_project", "goal_unsent"),
                                             ("remove_project", "unreadable"), ("new_project", "preview_lapsed"),
                                             ("remove_project", "too_many_bots")])
def test_under_the_update_lock_the_change_is_checked_again(tmp_path, monkeypatch, intent, refusal, home):
    """Just before the change is reserved: the open work, the old copies and an unsent goal, each by its code, and the
    bots that restart: all of them must be on the card."""
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan(intent)
    lead = tmp_path / "bots" / "lead"
    if change.added is not None:
        change.added.bots = {"lead": lead}
    with change._locked():
        pass
    if refusal == "copy_differs":
        (lead / "projects" / "notes").mkdir(parents=True)  # a copy made since the copies were read
    elif refusal == "preview_lapsed":
        plan.bots = plan.bots[1:]
        with change._locked():
            pass  # one of them was stopped since
        plan.bots = [*plan.bots, {"bot": "writer", "fleet": "other", "step": "none"}]
    else:
        plan.refuse = {refusal}
    del plan.calls[:]
    with pytest.raises(AccessDenied) as refused:
        with change._locked():
            pytest.fail("reserved")
    assert refused.value.code == ("preview_lapsed" if refusal == "too_many_bots" else refusal)
    if refusal == "project_in_use":
        assert type(refused.value) is team_projects.ProjectInUse and refused.value.title == "Ship the shop"
    if intent != "remove_project":
        assert plan.calls == []  # under the lock no git and no copy read runs for an Add or a New


@pytest.mark.parametrize("change_copy", ["link", "alternates", "git-link", "origin", "origin-twice", "config-link"])
def test_under_the_lock_a_copy_read_before_must_keep_its_shape(tmp_path, monkeypatch, change_copy, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan("add_project")
    lead = tmp_path / "bots" / "lead"
    git_dir = lead / "projects" / "notes" / ".git"
    (git_dir / "objects").mkdir(parents=True)
    origin = f'[remote "origin"]\n\turl = {team_projects.project_path("notes")}\n'
    (git_dir / "config").write_text("[core]\n\tbare = false\n" + origin)
    change.added.bots, change.added.present = {"lead": lead}, frozenset({lead})
    with change._locked():
        pass
    if change_copy == "link":
        import shutil
        shutil.rmtree(lead / "projects" / "notes")
        (lead / "projects" / "notes").symlink_to(tmp_path)
    elif change_copy == "alternates":
        (git_dir / "objects" / "info").mkdir()
        (git_dir / "objects" / "info" / "alternates").write_text("/elsewhere\n")
    elif change_copy == "origin":
        # The bot points its copy elsewhere after the copies were read: a text read, no git, sees it.
        (git_dir / "config").write_text('[remote "origin"]\n\turl = /elsewhere/notes.git\n')
    elif change_copy == "origin-twice":
        (git_dir / "config").write_text(origin + '[remote "origin"]\n\turl = /elsewhere/notes.git\n')
    elif change_copy == "config-link":
        (tmp_path / "config").write_text(origin)
        (git_dir / "config").unlink()
        (git_dir / "config").symlink_to(tmp_path / "config")
    else:
        import shutil
        shutil.rmtree(git_dir)
        git_dir.symlink_to(tmp_path)
    with pytest.raises(AccessDenied, match="^copy_differs$"):
        with change._locked():
            pytest.fail("reserved")


@pytest.mark.parametrize("intent", ["add_project", "new_project"])
def test_a_repository_made_again_after_the_card_lapses_before_anything_is_written(tmp_path, monkeypatch, intent, home):
    plan = Plan(tmp_path, monkeypatch)
    monkeypatch.setattr(team_start, "_project", lambda name: team_projects.project_path(name))
    path = team_projects.project_path("notes")
    if intent == "new_project":
        gp.create_local_project(path, "notes")  # an earlier New's fresh repository, which a New reuses
    else:
        _hand_made(home, "notes")
    change = plan.plan(intent)
    assert change.added.roots == gp.root_commits(path) and len(change.added.roots) == 1
    import shutil
    import time
    shutil.rmtree(path)
    if intent == "new_project":
        time.sleep(1.1)  # the starting commit's time is all that tells two fresh repositories apart
        gp.create_local_project(path, "notes")
        assert gp.is_fresh_project(path, "notes") and gp.root_commits(path) != change.added.roots
    else:
        shutil.rmtree(home / "work-notes")
        _hand_made(home, "notes", text="started again\n")
    (path / "hooks" / "pre-receive").unlink(missing_ok=True)
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        change.prepare()
    assert not (path / "hooks" / "pre-receive").exists()  # no guard written on the other repository


def test_a_repository_still_the_card_s_is_prepared(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    path = _hand_made(home, "notes")
    change = plan.plan("add_project")
    assert change.prepare() is True and (path / "hooks" / "pre-receive").read_text() == gp._PRE_RECEIVE


def test_a_new_project_s_folder_swapped_for_a_link_lapses(tmp_path, monkeypatch, home):
    plan = Plan(tmp_path, monkeypatch)
    change = plan.plan("new_project")
    _approve(change)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    folder = home / "claudfather-projects"
    if folder.exists():
        folder.rmdir()
    folder.symlink_to(elsewhere)
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        change.prepare()
    assert list(elsewhere.iterdir()) == []


def test_the_ready_ending_keeps_the_word_and_its_bound():
    ending = guide._installed_ending
    assert ending(StdioRefused("busy"), prefix="ready_") == "ready_busy"
    assert ending(KeyboardInterrupt(), prefix="ready_") == "ready_cancelled"
    assert ending(RuntimeError(), prefix="ready_") == "ready_internal_error"
    assert ending(StdioRefused("scope_changed")) == "installed_scope_changed"


# --- the open work in a project (real Plane records) ----------------------------------------------

@pytest.fixture
def team(estate, tmp_path, monkeypatch):  # noqa: F811
    return Team(estate, tmp_path, monkeypatch)


def test_open_work_in_the_project_keeps_it(team):
    from claudlobby.workstream_operations import apply as workstream_apply

    def in_use():
        return team_projects._in_use(team.access, team.package, "example", "shop", deadline=_soon())

    assert in_use() is None
    task = tasks.admit(team.lead, str(uuid4()), title="Shop work", project_key="shop")
    assert in_use() == "Shop work"
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="Not now")
    assert in_use() is None
    # An open workstream in the project blocks only while it holds open work.
    opened = workstream_apply(team.lead, "open", {"title": "Shop stream", "id": None, "project": "shop",
                                                   "owner": None, "next": None}, request_id=str(uuid4()))
    assert in_use() is None
    held = tasks.admit(team.lead, str(uuid4()), title="In the stream", workstream_id=opened.workstream_ids[0])
    assert in_use() == "In the stream"
    tasks.withdraw(team.lead, str(uuid4()), held.task_id, reason="Not now")
    assert in_use() is None
    # A request waiting on a merge into the project: its task needs no project of its own.
    task, _commit, _permission = _merge_request(team)
    assert in_use() == "Add the shop page"
    assert team_projects._in_use(team.access, team.package, "example", "notes", deadline=_soon()) is None
    # Nobody can approve it once its task has ended, and an ended task never opens again.
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="Not now")
    assert in_use() is None


def test_a_merge_asked_before_anybody_had_the_task_keeps_the_project_while_the_task_is_open(team):
    """Nobody can approve it while a bot has the task. Handed back, it can be approved again."""
    task = tasks.admit(team.lead, str(uuid4()), title="Asked early")
    asked = permissions.request_permission(team.lead, str(uuid4()), task.task_id, reason="Ready",
                                           scope=gp.merge_scope("shop", "task/early", "c" * 40)).permission

    def reads():
        now = show_task(team.conn, task.task_id, fleet_uid=team.lead.fleet_uid)
        return (permissions.asks_for_open_work(now, asked),
                team_projects._in_use(team.access, team.package, "example", "shop", deadline=_soon()))
    assert reads() == (True, "Asked early")
    given = tasks.assign(team.lead, str(uuid4()), task.task_id, bot_id="engineer")
    assert reads() == (False, "Asked early")
    tasks.return_assignment(team.engineer, str(uuid4()), given.assignment_id, ReportPayload("blocked", reason="Not mine"),
                            route=_manager_route(team.engineer))
    assert reads() == (True, "Asked early")


def test_open_work_that_cannot_be_read_refuses(team, monkeypatch):
    monkeypatch.setattr(team_answer, "_bindings", lambda root, package, fleet: (_ for _ in ()).throw(OSError()))
    with pytest.raises(AccessDenied, match="^unreadable$"):
        team_projects._in_use(team.access, team.package, "example", "shop", deadline=_soon())


def test_a_request_that_cannot_be_read_refuses(team):
    """It may wait on a merge into this project: nobody can say it does not."""
    _task, _commit, permission = _merge_request(team)
    receipts = team.lead.root / "state/requests" / team.lead.fleet_uid
    kept = [path for path in receipts.iterdir() if permission.request_event_id in path.read_text()]
    assert kept
    for path in kept:
        path.write_text("{")
    with pytest.raises(AccessDenied, match="^unreadable$"):
        team_projects._in_use(team.access, team.package, "example", "shop", deadline=_soon())


def test_open_work_not_read_in_time_refuses(team):
    import time
    with pytest.raises(AccessDenied, match="^unreadable$"):
        team_projects._in_use(team.access, team.package, "example", "shop", deadline=time.monotonic() - 1)


def _soon():
    import time
    return time.monotonic() + 30


# --- the run, end to end, on a started computer whose first team runs ------------------------------

class Channel:
    """The typed channel's side: each card recorded, answered yes (its digest kept) unless told no."""

    def __init__(self, *, decline=False, during=None):
        self.decline, self.during = decline, during
        self.cards, self.scopes, self.expiries = [], [], []
        self.approved = self.approved_expires_at = None

    def approve(self, action, scope, *, original=True, expires_at=None, long=False):
        self.cards.append(action)
        self.long = long
        self.scopes.append(scope)
        self.expiries.append(expires_at)
        if self.during is not None:
            self.during()
        if self.decline:
            raise StdioRefused("declined")
        from claudlobby.stdio_json import wire
        self.approved_expires_at = expires_at
        self.approved = hashlib.sha256(wire({"action": action, "scope": scope, "expires_at": expires_at}).rstrip(b"\n")).hexdigest()
        return original

    def emit(self, kind, **body):
        pytest.fail("the project run sent a state")

    def check_cancel(self):
        pass


@pytest.fixture
def running(tmp_path, monkeypatch):  # noqa: F811
    from tests.test_team_run import Channel as TeamChannel, _goal_unsent, _linux, _run
    from tests.test_team_start import Started
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    _goal_unsent(computer)
    _run(computer, {}, TeamChannel())
    assert computer.team()["state"] == "running"
    # The stages' own package is the started computer's, at the revision it now runs.
    computer.case.native.package = computer.case.package(computer.computer.revision)
    return computer


def _project(computer, intent, name, channel=None, fleet="web-app"):
    channel = channel if channel is not None else Channel()
    return guide.run_computer(SimpleNamespace(update_record=None, project={"intent": intent, "fleet": fleet, "name": name}),
                              computer.computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                              profile=computer.computer.profile).data


def _refused(computer, intent, name, code, channel=None):
    channel = channel if channel is not None else Channel()
    with pytest.raises(StdioRefused) as refused:
        _project(computer, intent, name, channel)
    assert refused.value.code == code, refused.value.code
    return refused.value


def _owner_rows(computer):
    with sqlite3.connect(f"{computer.access.path.as_uri()}?mode=ro", uri=True) as conn:
        return list(conn.iterdump())


def _declared(computer):
    path = computer.root / "local" / "web-app" / "fleet.yaml"
    return [item["name"] for item in yaml.safe_load(path.read_bytes())["fleet"]["defaults"]["projects"]]


def _told(computer):
    """What the overview read tells of the team's last project change."""
    return mission_read.missions(computer.root, computer.case.installation)["web-app"]["projects_change"]


def test_new_then_remove_a_project_on_one_card_each(running):
    computer = running
    owners, before = _owner_rows(computer), read_update(computer.case.installation)
    channel = Channel()
    data = _project(computer, "new_project", "notes", channel)
    record = read_update(computer.case.installation)
    assert data == {"state": "projects_changing", "request_id": record["request_id"]} != before["request_id"]
    assert channel.cards == ["new_project"]
    (card,) = channel.scopes
    assert tuple(sorted(card)) == team_projects.CARD_KEYS and channel.expiries == [card["expires_at"]]
    assert card["origin"] == {"local": "~/claudfather-projects/notes.git"} and card["fleet"] == "web-app"
    assert card["name"] == "notes" and card["projects"] == ["first-project", "notes"]
    assert card["request_id"] == record["request_id"]
    assert channel.long
    assert sorted((bot["fleet"], bot["bot"]) for bot in card["bots"]) == [
        ("web-app", "engineer"), ("web-app", "lead"), ("web-app", "reviewer")]
    told = {"request_id": record["request_id"], "does": "add", "name": "notes", "busy": []}
    assert _told(computer) == {**told, "state": "changing"}
    # Before the update lock, the guarded repository was made; it still holds only its first commit.
    repo = computer.projects / "notes.git"
    assert gp.is_fresh_project(repo, "notes") and gp.usable_local_project(repo, computer.root)
    edit = record["mission_edit"]
    assert edit["kind"] == "projects" and edit["change"] == {"op": "add", "name": "notes", "origin": {"local": str(repo)}}
    owner = team_answer._owner(computer.access)
    assert edit["authority"] == "workspace-card:" + hashlib.sha256(json.dumps(
        [owner[0], owner[1], card["request_id"], channel.approved], separators=(",", ":")).encode()).hexdigest()
    done = computer.case.run_job()
    assert done["phase"] == "done" and not done.get("health_errors")
    assert _declared(computer) == ["first-project", "notes"] and _told(computer) == {**told, "state": "done"}
    assert done["registry_scans"] == {"web-app": "recorded"}  # `plane registry` shows the change at once (#3768)
    # No grant was read or written: the owner's records are as they were.
    assert _owner_rows(computer) == owners
    # A second New of the same name is already added; then the Remove.
    _refused(computer, "new_project", "notes", "already_added")
    channel = Channel()
    data = _project(computer, "remove_project", "notes", channel)
    assert channel.cards == ["remove_project"] and channel.scopes[0]["projects"] == ["first-project"]
    assert channel.scopes[0]["origin"] == {"local": "~/claudfather-projects/notes.git"}
    assert data["state"] == "projects_changing"
    assert computer.case.run_job()["phase"] == "done"
    assert _declared(computer) == ["first-project"] and repo.is_dir()  # the repository stays
    _refused(computer, "remove_project", "first-project", "last_project")
    _refused(computer, "remove_project", "notes", "not_added")
    assert _owner_rows(computer) == owners


def test_new_then_remove_from_the_installed_checkout_and_its_candidate_worktree(running, monkeypatch,
                                                                                tmp_path):  # noqa: F811
    """As on a computer: the prepare stage reads the installed checkout, the render a fresh worktree of
    the same revision made under another umask, beside a previous update's (projects_edit's own test)."""
    from tests.test_projects_edit import from_git_checkouts

    computer = running
    _, outcomes = from_git_checkouts(computer.case, computer.case.native.package, tmp_path / "checkouts",
                                     monkeypatch)
    assert _project(computer, "new_project", "notes")["state"] == "projects_changing"
    assert computer.case.run_job()["phase"] == "done" and _declared(computer) == ["first-project", "notes"]
    assert _project(computer, "remove_project", "notes")["state"] == "projects_changing"
    assert computer.case.run_job()["phase"] == "done" and _declared(computer) == ["first-project"]
    assert outcomes == [None, None]


def test_add_puts_core_s_guard_on_a_hand_made_repository(running, monkeypatch):
    computer = running
    scratch = _hand_made(Path.home().resolve(), "scratch")
    bots = team_projects._team_bots(computer.access, computer.case.package(computer.computer.revision), "web-app")
    _clone(scratch, Path(next(iter(bots.values()))))  # a copy already there is read against the roots
    roots, read = gp.root_commits, []

    def counted(path):
        read.append(path)
        return roots(path)
    monkeypatch.setattr(gp, "root_commits", counted)
    channel = Channel()
    assert _project(computer, "add_project", "scratch", channel)["state"] == "projects_changing"
    assert read == [scratch, scratch]  # for the card, and once more before the lock (never in it)
    assert channel.cards == ["add_project"] and channel.scopes[0]["origin"] == {"local": "~/claudfather-projects/scratch.git"}
    assert (scratch / "hooks/pre-receive").read_text() == gp._PRE_RECEIVE
    config = {key: git("--git-dir", str(scratch), "config", "--get", key).stdout.strip() for key, _ in gp._GUARDS}
    assert config == dict(gp._GUARDS)
    assert computer.case.run_job()["phase"] == "done" and _declared(computer) == ["first-project", "scratch"]


def test_add_refuses_what_it_cannot_take(running):
    computer = running
    home = Path.home().resolve()
    _refused(computer, "add_project", "absent", "not_a_project")
    _hand_made(home, "master", branch="master")
    _refused(computer, "add_project", "master", "not_a_project")
    hooked = _hand_made(home, "hooked")
    (hooked / "hooks/pre-receive").write_text("#!/bin/sh\nexit 0\n")
    _refused(computer, "add_project", "hooked", "not_a_project")
    assert (hooked / "hooks/pre-receive").read_text() == "#!/bin/sh\nexit 0\n"  # left as it was
    _refused(computer, "add_project", "first-project", "already_added")
    _refused(computer, "new_project", "first-project", "already_added")


def test_an_old_copy_in_the_way_refuses_copy_differs(running):
    computer = running
    bots = team_projects._team_bots(computer.access, computer.case.package(computer.computer.revision), "web-app")
    old = Path(next(iter(bots.values()))) / "projects" / "notes"
    old.mkdir(parents=True)
    _refused(computer, "new_project", "notes", "copy_differs")  # no repository yet: any copy is in the way
    assert not (computer.projects / "notes.git").exists()
    old.rmdir()
    notes = _hand_made(Path.home().resolve(), "notes")
    _clone(_hand_made(Path.home().resolve(), "elsewhere"), old.parent.parent)
    (old.parent / "elsewhere").rename(old)
    _refused(computer, "add_project", "notes", "copy_differs")
    import shutil
    shutil.rmtree(old)
    _clone(notes, old.parent.parent)  # a clone of the repository itself is reused
    assert _project(computer, "add_project", "notes")["state"] == "projects_changing"


def test_a_team_waiting_for_its_goal_refuses_goal_unsent(tmp_path, monkeypatch):  # noqa: F811
    from tests.test_team_run import _goal_unsent, _linux
    from tests.test_team_start import Started
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    _goal_unsent(computer)
    before = read_update(computer.case.installation)
    _refused(computer, "new_project", "notes", "goal_unsent")
    assert read_update(computer.case.installation) == before and not (computer.projects / "notes.git").exists()


@pytest.mark.parametrize("changed", ["owner_revision", "binding_snapshot"])
def test_a_project_change_does_not_wait_for_a_start_of_another_owner_or_link(tmp_path, monkeypatch, changed):  # noqa: F811
    """No finish can send that start's goal any more, so waiting for it would never end: a real change is made."""
    from tests.test_team_run import _goal_unsent, _linux
    from tests.test_team_start import Started, _edit_row
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    request_id = _goal_unsent(computer)
    computer.case.native.package = computer.case.package(computer.computer.revision)
    _refused(computer, "new_project", "notes", "goal_unsent")
    _edit_row(computer, request_id, **{changed: 99 if changed == "owner_revision" else "other"})
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}
    assert _project(computer, "new_project", "notes")["state"] == "projects_changing"
    assert computer.card.sent == []


def test_a_team_started_with_no_goal_and_not_finished_refuses_goal_unsent(tmp_path, monkeypatch):  # noqa: F811
    """``unfinished`` waits like ``goal_unsent``: before the card, and again under the update lock."""
    from claudlobby.plane import team_projects
    from tests.test_team_run import _linux, _run
    from tests.test_team_start import Started
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    _run(computer, {})
    computer.case.run_job()
    assert computer.team()["state"] == "unfinished"
    before = read_update(computer.case.installation)
    _refused(computer, "new_project", "notes", "goal_unsent")
    assert read_update(computer.case.installation) == before and not (computer.projects / "notes.git").exists()
    # The check under the update lock, with the first one out of the way.
    monkeypatch.setattr(team_projects, "_waiting", lambda access, installation: None)
    _refused(computer, "new_project", "notes", "ready_goal_unsent")


def test_a_change_after_the_card_lapses_and_makes_nothing(running, monkeypatch):
    computer = running
    before = read_update(computer.case.installation)
    owner = team_answer._owner

    def changed():
        monkeypatch.setattr(team_answer, "_owner", lambda access: (owner(access)[0], "another binding"))
    channel = Channel(during=changed)
    _refused(computer, "new_project", "notes", "preview_lapsed", channel)
    assert channel.cards == ["new_project"]
    assert read_update(computer.case.installation) == before and not (computer.projects / "notes.git").exists()
    monkeypatch.setattr(team_answer, "_owner", owner)
    # A no or no answer changes nothing either.
    _refused(computer, "new_project", "notes", "declined", Channel(decline=True))
    assert read_update(computer.case.installation) == before and not (computer.projects / "notes.git").exists()


def test_a_refusal_once_the_repository_is_ready_says_so_and_a_second_new_reuses_it(running, monkeypatch):
    computer = running
    before = read_update(computer.case.installation)
    apply = projects_edit.apply_projects

    def busy(*args, **kwargs):
        raise projects_edit.ProjectsRefused("busy", "busy")
    monkeypatch.setattr(projects_edit, "apply_projects", busy)
    _refused(computer, "new_project", "notes", "ready_busy")
    repo = computer.projects / "notes.git"
    assert gp.is_fresh_project(repo, "notes") and read_update(computer.case.installation) == before
    monkeypatch.setattr(projects_edit, "apply_projects", apply)
    assert _project(computer, "new_project", "notes")["state"] == "projects_changing"
    assert gp.is_fresh_project(repo, "notes")


def test_a_bot_that_runs_and_is_not_on_the_card_ends_the_change(running, monkeypatch):
    computer, looks = running, []
    before, restarting = read_update(computer.case.installation), team_projects.restarting

    def one_starts(*args):
        looks.append(1)
        return [row for row in restarting(*args) if len(looks) > 1 or row["bot"] != "reviewer"]
    monkeypatch.setattr(team_projects, "restarting", one_starts)
    channel = Channel()
    _refused(computer, "new_project", "notes", "ready_preview_lapsed", channel)
    assert [row["bot"] for row in channel.scopes[0]["bots"]] == ["engineer", "lead"] and len(looks) == 2
    assert read_update(computer.case.installation) == before


def test_the_card_names_every_teams_bots_but_the_stopped_ones_its_own_first(monkeypatch):
    names = json.loads(Path(__file__).with_name("fixtures").joinpath("team-projects-keys.json").read_text())["card"]
    stand = {"shop": {"ivo": "running", "kay": "stopping"}, "bakery": {"lou": "running", "max": "stopped"},
             "web-app": {"engineer": "running", "lead": "running", "reviewer": "stopped"}}
    monkeypatch.setattr(team_start, "_committed", lambda root, installation: stand)
    monkeypatch.setattr(team_running, "_bots", lambda root, package, fleet: [
        team_running._Bot(name, Path(name), name == "lead", name, state, None) for name, state in stand[fleet].items()])
    monkeypatch.setattr(team_running, "_looked_at", lambda root, fleet, bots: [
        replace(bot, step="running" if bot.name == "lou" else "none") for bot in bots])
    bots = team_projects.restarting(SimpleNamespace(root=None), SimpleNamespace(installation=None), "web-app")
    assert names["botsTeamFirst"] and [(row["fleet"], row["bot"], row["step"]) for row in bots] == [
        ("web-app", "engineer", "none"), ("web-app", "lead", "none"), ("bakery", "lou", "running"),
        ("shop", "ivo", "none"), ("shop", "kay", "none")]
    assert all(sorted(row) == names["botKeys"] and row["step"] in names["botSteps"] for row in bots)
    monkeypatch.setattr(team_projects, "RESTART_LIMIT", 4)
    with pytest.raises(AccessDenied, match="^too_many_bots$"):
        team_projects.restarting(SimpleNamespace(root=None), SimpleNamespace(installation=None), "web-app")


def test_a_name_taken_after_the_card_lapses(running, monkeypatch):
    computer = running

    def taken():
        computer.take("notes")
    _refused(computer, "new_project", "notes", "preview_lapsed", Channel(during=taken))
    assert (computer.projects / "notes.git" / "notes.txt").read_text() == "mine\n"


def test_a_remove_with_open_work_names_it(running, monkeypatch):
    computer = running
    monkeypatch.setattr(team_projects, "_in_use", lambda access, package, fleet, name, **_: "Ship the shop")
    refused = _refused(computer, "remove_project", "first-project", "last_project")
    assert refused.data == {}
    assert _project(computer, "new_project", "notes")["state"] == "projects_changing"  # open work: Add and New go on
    computer.case.run_job()
    refused = _refused(computer, "remove_project", "notes", "project_in_use")
    assert refused.data == {"task_title": "Ship the shop"}
