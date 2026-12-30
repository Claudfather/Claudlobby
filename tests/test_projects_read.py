"""The ``setup-projects`` read and each bot's copy of a git project (``git_projects.copy_state``)."""

from __future__ import annotations

from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import git_projects as gp, git_update
from claudlobby.config import GitProject, load_fleet_snapshot
from claudlobby.plane import projects_read
from tests.test_project_create import git

TEAM_KEYS = {"fleet", "editable", "projects", "change", "more"}
PROJECT_KEYS = {"name", "origin", "merge", "tier", "removable", "why", "copies"}
CHANGE_KEYS = {"state", "request_id", "line", "busy"}
LOCAL_KEYS = {"name", "path", "teams"}


def clone(origin, destination):
    assert git("clone", "--quiet", str(origin), str(destination)).returncode == 0


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return (tmp_path / "home").resolve()


def shared(home, name):
    path = home / "claudfather-projects" / f"{name}.git"
    gp.create_local_project(path, name)
    return path


# --- one bot's copy ---------------------------------------------------------

def test_a_clone_of_the_origin_is_made(tmp_path, home):
    bare = shared(home, "shop")
    clone(bare, tmp_path / "bot/projects/shop")
    assert gp.copy_state(tmp_path / "bot", GitProject("shop", local=str(bare))) == "made"


def test_a_clone_of_a_github_project_is_made_by_its_url(tmp_path):
    copy = tmp_path / "bot/projects/site"
    assert git("init", "--quiet", str(copy)).returncode == 0
    assert git("remote", "add", "origin", "https://github.com/example-org/site.git", cwd=copy).returncode == 0
    assert gp.copy_state(tmp_path / "bot", GitProject("site", github="example-org/site")) == "made"
    assert gp.copy_state(tmp_path / "bot", GitProject("site", github="example-org/other")) == "other"


@pytest.mark.parametrize(("changing", "state"), [(False, "missing"), (True, "waiting")])
def test_no_copy_is_waiting_only_while_the_change_runs(tmp_path, home, changing, state):
    project = GitProject("shop", local=str(home / "claudfather-projects/shop.git"))
    assert gp.copy_state(tmp_path / "bot", project, changing=changing) == state
    (tmp_path / "bot/projects").mkdir(parents=True)
    assert gp.copy_state(tmp_path / "bot", project, changing=changing) == state


def test_a_copy_that_is_not_the_projects_clone_is_other(tmp_path, home):
    bare, another = shared(home, "shop"), shared(home, "other")
    project = GitProject("shop", local=str(bare))
    projects = tmp_path / "bot/projects"
    (projects / "plain").mkdir(parents=True)
    assert gp.copy_state(tmp_path / "bot", GitProject("plain", local=str(bare))) == "other"  # a folder, not a clone
    (projects / "file").write_text("x")
    assert gp.copy_state(tmp_path / "bot", GitProject("file", local=str(bare))) == "other"
    clone(another, projects / "shop")
    assert gp.copy_state(tmp_path / "bot", project) == "other"  # another URL
    (projects / "shop-link").symlink_to(projects / "shop")
    assert gp.copy_state(tmp_path / "bot", GitProject("shop-link", local=str(another))) == "other"  # a link
    clone(bare, projects / "gitlink")
    (projects / "moved").mkdir()
    (projects / "moved/.git").symlink_to(projects / "gitlink/.git")
    assert gp.copy_state(tmp_path / "bot", GitProject("moved", local=str(bare))) == "other"  # its .git is a link


def test_the_copy_is_read_with_no_ambient_git_configuration_and_a_short_timeout(tmp_path, home, monkeypatch):
    bare = shared(home, "shop")
    clone(bare, tmp_path / "bot/projects/shop")
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    seen = []
    real = subprocess.run

    def run(args, **kwargs):
        seen.append((args, kwargs))
        return real(args, **kwargs)
    monkeypatch.setattr(gp.subprocess, "run", run)
    assert gp.copy_state(tmp_path / "bot", GitProject("shop", local=str(bare))) == "made"
    (args, kwargs), = seen
    config = str(tmp_path / "bot/projects/shop/.git/config")
    assert args[:4] == ["git", "config", "--file", config] and "--no-includes" in args
    env = kwargs["env"]
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "GIT_DIR" not in env and "GIT_CONFIG_COUNT" not in env
    assert kwargs["timeout"] <= 1


def test_a_copy_git_cannot_read_in_time_is_unknown(tmp_path, home, monkeypatch):
    import time
    bare = shared(home, "shop")
    clone(bare, tmp_path / "bot/projects/shop")
    project = GitProject("shop", local=str(bare))
    assert gp.copy_state(tmp_path / "bot", project, deadline=time.monotonic() - 1) == "unknown"
    assert gp.copy_state(tmp_path / "bot", project, deadline=time.monotonic() + 30) == "made"
    seen = []

    def hung(args, **kwargs):
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    monkeypatch.setattr(gp.subprocess, "run", hung)
    assert gp.copy_state(tmp_path / "bot", project, deadline=time.monotonic() + 0.4) == "unknown"
    assert 0 < seen[0] <= 0.4  # the budget caps the call


# --- the read ---------------------------------------------------------------

class Computer:
    """A data root with committed teams (real fleet.yaml text, real bot folders) under a throwaway home."""

    def __init__(self, root, tmp_path, monkeypatch, home):
        self.root, self.tmp, self.home, self.record = Path(root), tmp_path, home, None
        self.teams = {}
        self.package = SimpleNamespace(installation=SimpleNamespace(data_root=self.root))
        from claudlobby import active_config, git_update
        monkeypatch.setattr(active_config, "read_current_config", lambda root, *, installation, revision=None: {"fleets": dict(self.teams)})
        monkeypatch.setattr(active_config, "snapshot_context", self._context)
        monkeypatch.setattr(git_update, "read_update", lambda installation: self.record)

    def team(self, fleet, projects, bots=("lead", "engineer", "reviewer"), projects_yaml=None, bot_projects=None, under="local", edit=None):
        body = {"fleet": {"name": fleet, "manager": "lead", "service_prefix": f"com.example.{fleet}",
                          "defaults": {**({"projects": projects} if projects is not None else {})},
                          "bots": {bot: {"expertise": ["project-team"], **({"projects": bot_projects[bot]} if bot_projects and bot in bot_projects else {})}
                                   for bot in bots}}}
        text = yaml.safe_dump(body)
        directory = self.root / under / fleet if under else self.root
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "fleet.yaml").write_text(edit or text)
        yaml_text = yaml.safe_dump(projects_yaml) if projects_yaml is not None else None
        if yaml_text is not None:
            (directory / "projects.yaml").write_text(yaml_text)
        self.teams[fleet] = {"manifest": str(directory / "fleet.yaml"), "fleet": text, "projects": yaml_text}

    def _context(self, root, fleet, item, *, bot, package):
        config, _ = load_fleet_snapshot(Path(item["manifest"]), item["fleet"].encode(),
                                        item["projects"].encode() if item["projects"] is not None else None)
        return SimpleNamespace(fleet=config, paths=SimpleNamespace(bot_runtime=lambda name: self.tmp / "bots" / fleet / name))

    def bot(self, fleet, bot):
        return self.tmp / "bots" / fleet / bot

    def read(self):
        return projects_read.read_projects(self.root, self.package)


@pytest.fixture
def computer(tmp_path, home, monkeypatch):
    (tmp_path / "data").mkdir()
    return Computer(tmp_path / "data", tmp_path, monkeypatch, home)


def local_entry(path, name):
    return {"name": name, "origin": {"local": str(path)}}


def test_a_team_lists_its_projects_each_bots_copy_and_the_repositories_here(computer, home):
    shop, notes = shared(home, "shop"), shared(home, "notes")
    computer.team("web-app", [local_entry(shop, "shop"), {"name": "site", "origin": {"github": "example-org/site"}}])
    clone(shop, computer.bot("web-app", "lead") / "projects/shop")
    clone(notes, computer.bot("web-app", "engineer") / "projects/shop")
    answer = computer.read()
    assert set(answer) == {"version", "teams", "local", "more", "unread"} and answer["version"] == 1
    assert answer["more"] is False and answer["unread"] == []
    (team,) = answer["teams"]
    assert set(team) == TEAM_KEYS and team["fleet"] == "web-app" and team["editable"] is None and team["more"] is False
    assert team["change"] == {"state": "none", "request_id": None, "line": None, "busy": []} and set(team["change"]) == CHANGE_KEYS
    projects = {project["name"]: project for project in team["projects"]}
    assert set(projects["shop"]) == PROJECT_KEYS and set(projects["site"]) == PROJECT_KEYS
    assert projects["shop"] == {"name": "shop", "origin": {"local": "~/claudfather-projects/shop.git"}, "merge": "ask",
                                "tier": "review", "removable": True, "why": None,
                                "copies": {"lead": "made", "engineer": "other", "reviewer": "missing"}}
    assert projects["site"]["origin"] == {"github": "example-org/site"}
    assert projects["site"]["removable"] is False and projects["site"]["why"] == "github_project"
    assert projects["site"]["copies"] == {"lead": "missing", "engineer": "missing", "reviewer": "missing"}
    assert [row["name"] for row in team["projects"]] == sorted(projects)
    assert answer["local"] == [{"name": "notes", "path": "~/claudfather-projects/notes.git", "teams": []},
                               {"name": "shop", "path": "~/claudfather-projects/shop.git", "teams": ["web-app"]}]
    assert all(set(row) == LOCAL_KEYS for row in answer["local"])


def test_a_declared_projects_yaml_entry_makes_a_local_project_not_removable(computer, home):
    shop, notes = shared(home, "shop"), shared(home, "notes")
    computer.team("web-app", [local_entry(shop, "shop"), local_entry(notes, "notes")],
                  projects_yaml={"projects": {"shop": {"title": "Shop", "repos": [], "validation": {"tier": "preview"}}}})
    projects = {row["name"]: row for row in computer.read()["teams"][0]["projects"]}
    assert (projects["shop"]["removable"], projects["shop"]["why"], projects["shop"]["tier"]) == (False, "project_has_bar", "preview")
    assert (projects["notes"]["removable"], projects["notes"]["why"], projects["notes"]["tier"]) == (True, None, "review")


def test_the_copies_of_a_project_wait_while_its_change_runs(computer, home):
    shop = shared(home, "shop")
    computer.team("web-app", [local_entry(shop, "shop")])
    request = str(uuid4())
    computer.record = {"request_id": request, "phase": "quiesce",
                       "mission_edit": {"kind": "projects", "fleet": "web-app", "change": {"op": "add", "name": "shop", "origin": {"local": str(shop)}}}}
    team = computer.read()["teams"][0]
    assert team["change"] == {"state": "changing", "request_id": request, "line": None, "busy": []}
    assert team["projects"][0]["copies"] == {"lead": "waiting", "engineer": "waiting", "reviewer": "waiting"}


@pytest.mark.parametrize(("extra", "state", "line"), [
    ({"phase": "done"}, "done", False),
    ({"phase": "done", "mission_refused": True}, "refused", False),
    ({"phase": "git", "stage_error": {"stage": "render", "detail": "boom"}}, "failed", True),
    ({"phase": "done", "health_errors": {"unit": "down"}}, "failed", True),
    ({"phase": "publish"}, "changing", False)])
def test_the_change_state_comes_from_the_update_record(computer, home, extra, state, line):
    computer.team("web-app", [local_entry(shared(home, "shop"), "shop")])
    request = str(uuid4())
    computer.record = {"request_id": request, "mission_edit": {"kind": "projects", "fleet": "web-app", "change": {}}, **extra}
    shown = computer.read()["teams"][0]["change"]
    assert (shown["state"], shown["request_id"]) == (state, request) and (shown["line"] is not None) == line
    if line:
        assert ("did not finish" if "stage_error" in extra else "could not start") in shown["line"]
    assert projects_read.change_record(computer.package.installation, computer.root)[1:3] == (state, request)


def test_a_change_that_waited_in_vain_names_the_bots_that_were_at_work(computer, home):
    computer.team("web-app", [local_entry(shared(home, "shop"), "shop")])
    request = str(uuid4())
    computer.record = {"request_id": request, "phase": "done", "mission_refused": True, "waited_out": {"busy": ["web-app/engineer"]},
                       "mission_edit": {"kind": "projects", "fleet": "web-app", "change": {}}}
    assert computer.read()["teams"][0]["change"] == {
        "state": "refused", "request_id": request, "line": None, "busy": ["web-app/engineer"]}


def test_a_mission_edit_or_another_teams_change_says_none(computer, home):
    computer.team("web-app", [local_entry(shared(home, "shop"), "shop")])
    computer.team("other", [local_entry(shared(home, "notes"), "notes")])
    none = {"state": "none", "request_id": None, "line": None, "busy": []}
    computer.record = {"request_id": str(uuid4()), "phase": "quiesce", "mission_edit": {"fleet": "web-app", "mission": "x"}}
    assert [team["change"] for team in computer.read()["teams"]] == [none, none]
    assert projects_read.change_record(computer.package.installation, computer.root) is None
    computer.record = {"request_id": str(uuid4()), "phase": "quiesce", "mission_edit": {"kind": "projects", "fleet": "other"}}
    assert {team["fleet"]: team["change"]["state"] for team in computer.read()["teams"]} == {"web-app": "none", "other": "changing"}
    computer.record = {"request_id": str(uuid4()), "phase": "quiesce"}
    assert projects_read.change_record(computer.package.installation, computer.root) is None


@pytest.mark.parametrize("error", [git_update.UpdateError("damaged"), PermissionError("closed")])
def test_a_record_that_cannot_be_read_is_not_a_record_with_no_change(computer, home, monkeypatch, error):
    """The change may be any team's, so none of them says that it has none."""
    computer.team("web-app", [local_entry(shared(home, "shop"), "shop")])
    monkeypatch.setattr(git_update, "read_update", lambda installation: (_ for _ in ()).throw(error))
    with pytest.raises(projects_read.RecordUnread):
        projects_read.change_record(computer.package.installation, computer.root)
    computer.team("other", [local_entry(shared(home, "notes"), "notes")])
    assert [team["change"] for team in computer.read()["teams"]] == [
        {"state": "unknown", "request_id": None, "line": None, "busy": []}] * 2


def test_a_team_that_cannot_be_read_is_named_and_the_rest_are_listed(computer, home):
    entry = [local_entry(shared(home, "shop"), "shop")]
    computer.team("web-app", entry)
    computer.team("broken", entry)
    computer.team("no-file", entry)
    computer.teams["broken"]["fleet"] = "fleet: ["
    del computer.teams["no-file"]["manifest"]
    answer = computer.read()
    assert [team["fleet"] for team in answer["teams"]] == ["web-app"] and answer["unread"] == ["broken", "no-file"]


def test_editable_says_why_a_teams_projects_cannot_be_changed_here(computer, home):
    shop = shared(home, "shop")
    entry = [local_entry(shop, "shop")]
    computer.team("web-app", entry)
    computer.team("seed", entry, under=None)
    computer.team("own-lists", entry, bot_projects={"engineer": entry})
    computer.team("no-projects", None)
    computer.team("edited", entry)
    (computer.root / "local/edited/fleet.yaml").write_text("# changed\n" + (computer.root / "local/edited/fleet.yaml").read_text())
    answer = computer.read()
    assert {team["fleet"]: team["editable"] for team in answer["teams"]} == {
        "web-app": None, "seed": "team_file_elsewhere", "own-lists": "bot_projects",
        "no-projects": "not_a_project_team", "edited": "team_file_edited"}
    # A team that keeps its file elsewhere still keeps the repository, and the list says so.
    assert "seed" in answer["local"][0]["teams"]


@pytest.mark.parametrize("written", [
    "projects: [{{name: shop, origin: {{local: {path}}}}}]",
    "projects: &ours\n    - name: shop\n      origin: {{local: {path}}}",
    "projects:\n    - &shop\n      name: shop\n      origin: {{local: {path}}}",
], ids=["on one line", "an anchor on the list", "an anchor in it"])
def test_a_list_that_the_change_cannot_take_is_not_offered(computer, home, written):
    from claudlobby.projects_edit import ProjectsRefused, splice_projects
    path = shared(home, "shop")
    text = ("fleet:\n  name: web-app\n  manager: lead\n  service_prefix: com.example.web-app\n  defaults:\n    "
            + written.format(path=path).replace("\n", "\n  ") + "\n  bots:\n    lead: {expertise: [project-team]}\n")
    computer.team("web-app", [local_entry(path, "shop")], bots=("lead",), edit=text)
    computer.teams["web-app"]["fleet"] = text
    (team,) = computer.read()["teams"]
    assert team["editable"] == "team_file_edited" and [row["name"] for row in team["projects"]] == ["shop"]
    # The change itself says the same.
    with pytest.raises(ProjectsRefused, match="^team_file_edited$"):
        splice_projects(text.encode(), {"op": "add", "name": "notes", "origin": {"local": str(path)}})


def test_a_team_lists_at_most_20_projects_and_local_at_most_50(computer, home, monkeypatch):
    names = [f"p{index:02d}" for index in range(21)]
    entries = [local_entry(home / "claudfather-projects" / f"{name}.git", name) for name in names]
    computer.team("web-app", entries)
    computer.team("web-shop", entries[:20])
    folder = home / "claudfather-projects"
    for index in range(55):
        (folder / f"r{index:02d}.git").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(projects_read, "usable_local_project", lambda path, root: True)
    answer = computer.read()
    assert [[row["name"] for row in team["projects"]] for team in answer["teams"]] == [names[:20], names[:20]]
    assert [team["more"] for team in answer["teams"]] == [True, False], "only the team with a 21st has others"
    assert len(answer["local"]) == 50 and answer["more"] is True
    assert answer["local"][0]["name"] == "r00" and answer["local"][-1]["name"] == "r49"
    for index in range(5, 55):
        (folder / f"r{index:02d}.git").rmdir()
    answer = computer.read()
    assert answer["more"] is False and len(answer["local"]) == 5 and answer["teams"][0]["more"] is True


def test_a_repository_that_no_team_can_be_given_is_not_listed(computer, home, monkeypatch):
    shared(home, "good")
    folder = home / "claudfather-projects"
    # One with a hook of its own: the change would refuse it, so it isn't offered.
    hook = shared(home, "hooked") / "hooks/post-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n")
    hook.chmod(0o755)
    subprocess.run(["git", "clone", "--quiet", str(folder / "good.git"), str(folder / "worktree.git")], check=True)
    (folder / "empty.git").mkdir()
    subprocess.run(["git", "init", "--bare", "--quiet", str(folder / "empty.git")], check=True)
    (folder / "linked.git").symlink_to(folder / "good.git")
    (folder / "Bad.git").mkdir()
    (folder / "file.git").write_text("x")
    computer.team("web-app", [local_entry(folder / "good.git", "good")])
    assert [row["name"] for row in computer.read()["local"]] == ["good"]
    real = gp.os.getuid()
    monkeypatch.setattr(gp.os, "getuid", lambda: real + 1)
    assert computer.read()["local"] == []


def test_past_the_time_budget_copies_are_unknown_and_the_rest_of_local_waits(computer, home, monkeypatch):
    shop = shared(home, "shop")
    computer.team("web-app", [local_entry(shop, "shop")])
    clone(shop, computer.bot("web-app", "lead") / "projects/shop")
    monkeypatch.setattr(projects_read, "BUDGET_SECONDS", 0.0)
    answer = computer.read()
    assert answer["teams"][0]["projects"][0]["copies"] == {"lead": "unknown", "engineer": "missing", "reviewer": "missing"}
    assert answer["local"] == [] and answer["more"] is True


def test_a_repository_git_cannot_read_is_skipped_and_the_rest_are_listed(computer, home, monkeypatch):
    folder = home / "claudfather-projects"
    for name in ("alpha", "beta", "gamma"):
        (folder / f"{name}.git").mkdir(parents=True, exist_ok=True)

    def usable(path, root):
        if path.name == "beta.git":
            raise gp.ProjectGitError("git_timeout", "timed out")
        return True
    monkeypatch.setattr(projects_read, "usable_local_project", usable)
    answer = computer.read()
    assert [row["name"] for row in answer["local"]] == ["alpha", "gamma"] and answer["more"] is True


def test_the_deadline_is_checked_for_every_entry_even_ones_that_are_not_listed(computer, home, monkeypatch):
    folder = home / "claudfather-projects"
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(30):
        (folder / f"Junk{index:02d}.git").write_text("x")
    checks = []
    real = projects_read.time.monotonic

    def clock():
        checks.append(1)
        return real() + (100.0 if len(checks) > 5 else 0.0)
    monkeypatch.setattr(projects_read.time, "monotonic", clock)
    answer = computer.read()
    assert answer["local"] == [] and answer["more"] is True


def test_the_budget_is_two_seconds_and_a_call_is_one_second():
    assert projects_read.BUDGET_SECONDS == 2.0 and gp.COPY_READ_SECONDS == 1.0


def test_an_unreadable_committed_configuration_is_unavailable(computer, monkeypatch):
    from claudlobby import active_config
    from claudlobby.config_plan import PlanError
    from claudlobby.plane.owner_access import AccessUnavailable

    def unreadable(root, *, installation, revision=None):
        raise PlanError("unreadable")
    monkeypatch.setattr(active_config, "read_current_config", unreadable)
    with pytest.raises(AccessUnavailable):
        computer.read()
