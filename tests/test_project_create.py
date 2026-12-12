"""A new local project's shared repository, and `fleet setup --template project-team`."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest
import yaml

from claudlobby import git_projects as gp
from claudlobby.command_result import CommandFailure


def git(*args, cwd=None, **environment):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid", **environment}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


def test_a_new_project_holds_one_starting_commit_and_its_guards(tmp_path):
    bare = tmp_path / "projects" / "first-project.git"
    gp.create_local_project(bare, "first-project")
    assert git("rev-parse", "--is-bare-repository", cwd=bare).stdout.strip() == "true"
    assert git("symbolic-ref", "HEAD", cwd=bare).stdout.strip() == "refs/heads/main"
    assert git("for-each-ref", "--format=%(refname)", cwd=bare).stdout.split() == ["refs/heads/main"]
    assert git("log", "--format=%s%x00%P", "main", cwd=bare).stdout == "Start first-project\x00\n"
    assert git("show", "main:.gitignore", cwd=bare).stdout == gp.STARTING_GITIGNORE
    assert git("ls-tree", "--name-only", "main", cwd=bare).stdout.split() == [".gitignore"]
    for key, value in (("receive.denyNonFastForwards", "true"), ("receive.denyDeletes", "true"),
                       ("core.logAllRefUpdates", "always"), ("core.hooksPath", "hooks")):
        assert git("config", key, cwd=bare).stdout.strip() == value
    assert os.access(bare / "hooks/pre-receive", os.X_OK)
    assert (bare / "logs/refs/heads/main").read_text().endswith("\tStart first-project\n")
    assert oct(bare.stat().st_mode & 0o777) == "0o700"
    assert gp.is_fresh_project(bare, "first-project") and not gp.is_fresh_project(bare, "other")


def test_creation_is_create_only_and_a_failure_leaves_nothing(tmp_path, monkeypatch):
    bare = tmp_path / "x.git"
    bare.mkdir()
    (bare / "keep").write_text("mine")
    with pytest.raises(gp.ProjectGitError) as refused:
        gp.create_local_project(bare, "x")
    assert refused.value.reason == "project_exists" and (bare / "keep").read_text() == "mine"

    real = gp._git

    def broken(git_dir, *args, **kwargs):
        if args[0] == "commit-tree":
            raise gp.ProjectGitError("unavailable", "no")
        return real(git_dir, *args, **kwargs)

    monkeypatch.setattr(gp, "_git", broken)
    with pytest.raises(gp.ProjectGitError):
        gp.create_local_project(tmp_path / "y.git", "y")
    assert not (tmp_path / "y.git").exists()


def test_the_guards_refuse_forced_pushes_and_branch_deletion(tmp_path):
    bare = tmp_path / "shared.git"
    gp.create_local_project(bare, "shop")
    work = tmp_path / "work"
    assert git("clone", "--quiet", str(bare), str(work)).returncode == 0
    (work / "a").write_text("a")
    git("add", "a", cwd=work)
    git("commit", "-qm", "a", cwd=work)
    assert git("push", "-q", "origin", "HEAD:refs/heads/task/one", cwd=work).returncode == 0
    git("commit", "-q", "--amend", "-m", "rewritten", cwd=work)
    assert git("push", "-qf", "origin", "HEAD:refs/heads/task/one", cwd=work).returncode != 0
    assert git("push", "-q", "origin", ":refs/heads/task/one", cwd=work).returncode != 0
    assert not gp.is_fresh_project(bare, "shop")


def test_no_push_moves_main_and_the_merge_still_does(tmp_path):
    bare = tmp_path / "shared.git"
    gp.create_local_project(bare, "shop")
    start = gp.branch_tip(bare, "main")
    work = tmp_path / "work"
    git("clone", "--quiet", str(bare), str(work))
    (work / "a").write_text("a")
    git("add", "a", cwd=work)
    git("commit", "-qm", "unreviewed", cwd=work)
    commit = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    # Neither a plain push nor one whose own configuration names other hooks.
    elsewhere = tmp_path / "pusher.gitconfig"
    elsewhere.write_text(f"[core]\n\thooksPath = {tmp_path / 'none'}\n")
    for spec, environment in (("HEAD", {}), ("HEAD:refs/heads/main", {"GIT_CONFIG_GLOBAL": str(elsewhere)})):
        pushed = git("push", "-q", "origin", spec, cwd=work, **environment)
        assert pushed.returncode != 0 and "project merge" in pushed.stderr
    assert gp.branch_tip(bare, "main") == start
    assert git("push", "-q", "origin", "HEAD:refs/heads/task/a", cwd=work).returncode == 0
    merged = gp.merge_into_main(bare, commit, message="Merge", reflog="test merge",
                                identity=("Lead", "lead@example.invalid"))
    assert merged == (start, commit) and gp.branch_tip(bare, "main") == commit


def test_ensure_reuses_only_an_untouched_project(tmp_path):
    bare = tmp_path / "shop.git"
    assert gp.ensure_local_project(bare, "shop") == "created"
    (bare / "hooks/pre-receive").unlink()
    assert gp.ensure_local_project(bare, "shop") == "reused"
    assert os.access(bare / "hooks/pre-receive", os.X_OK)  # reuse sets the guards again
    work = tmp_path / "work"
    git("clone", "--quiet", str(bare), str(work))
    (work / "a").write_text("a")
    git("add", "a", cwd=work)
    git("commit", "-qm", "work", cwd=work)
    git("push", "-q", "origin", "HEAD:refs/heads/task/a", cwd=work)
    with pytest.raises(gp.ProjectGitError, match="already exists"):
        gp.ensure_local_project(bare, "shop")
    link = tmp_path / "link.git"
    link.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(gp.ProjectGitError):
        gp.ensure_local_project(link, "link")


def test_project_team_template_declares_the_new_project(tmp_path):
    from claudlobby.commands.setup import _template_config, _template_content

    content = _template_config("project-team", "web-app", None, "Build it", project_new="first-project")
    body = yaml.safe_load(content)["fleet"]
    path = str(Path.home().resolve() / "claudfather-projects" / "first-project.git")
    assert body["defaults"]["projects"] == [{"name": "first-project", "origin": {"local": path}, "merge": "ask"}]
    assert body["name"] == "web-app" and body["mission"].startswith("Approved goal: Build it.")
    assert not (Path.home() / "claudfather-projects").exists()  # the template alone writes nothing
    for kwargs, message in (({"project_new": "Bad Name"}, "--project-new NAME"),
                            ({}, "--project-new NAME"),
                            ({"project_new": "x", "project_directory": str(tmp_path)}, "does not accept"),
                            ({"project_new": "x", "repository": "o/r"}, "does not accept")):
        repository = kwargs.pop("repository", None)
        with pytest.raises(CommandFailure, match=message):
            _template_content("project-team", "web-app", repository, "Build it", **kwargs)
    with pytest.raises(CommandFailure, match="does not accept --project-new"):
        _template_content("local-project", "web-app", None, "Build it", project_directory=str(Path.home() / "w"),
                          project_new="x")


def test_setup_starts_the_project_before_the_declaration(tmp_path, monkeypatch):
    from claudlobby.commands import setup

    path = Path.home().resolve() / "claudfather-projects" / "first-project.git"
    assert setup._start_project(path, "first-project") == "created"
    assert setup._start_project(path, "first-project") == "reused"
    (path / "refs/heads/other").write_text(gp.branch_tip(path, "main") + "\n")
    with pytest.raises(CommandFailure, match="holds other work") as refused:
        setup._start_project(path, "first-project")
    assert refused.value.error.code == "conflict"


def test_setup_parsers_offer_the_template_and_its_flag():
    import argparse
    from claudlobby.commands._setup_parsers import register_fleet_setup

    parser = argparse.ArgumentParser()
    register_fleet_setup(parser.add_subparsers())
    args = parser.parse_args(["setup", "--template", "project-team", "--project-new", "first-project",
                              "--goal", "g", "--install-directory", "/x"])
    assert (args.template, args.project_new) == ("project-team", "first-project")
