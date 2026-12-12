"""start-bot.sh's clone step: each bot gets its own copy, and an existing copy is never touched."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from claudlobby import git_projects as gp
from tests.conftest import constructed_env
from tests.test_project_create import git

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "lib-common.sh"


def _clone_step(bot_dir, projects):
    """Run clone_project_copies with emit_fleet_event recorded instead of sent."""
    script = (f'. "{LIB}"; emit_fleet_event() {{ printf "EVENT %s %s %s\\n" "$1" "$2" "$3"; }}; '
              'clone_project_copies "$1"; echo "rc=$?"')
    env = constructed_env(CLAUDLOBBY_PROJECTS=projects, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["bash", "-c", script, "_", str(bot_dir)], capture_output=True, text=True,
                            env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.fixture
def project(tmp_path):
    bare = tmp_path / "shop.git"
    gp.create_local_project(bare, "shop")
    bot_dir = tmp_path / "engineer"
    (bot_dir / "logs").mkdir(parents=True)
    return bare, bot_dir


def test_an_absent_copy_is_cloned_and_a_present_one_left_alone(project):
    bare, bot_dir = project
    assert _clone_step(bot_dir, f"shop={bare}") == ["rc=0"]
    copy = bot_dir / "projects/shop"
    assert git("config", "remote.origin.url", cwd=copy).stdout.strip() == str(bare)
    assert (copy / ".gitignore").read_text() == gp.STARTING_GITIGNORE
    # Dirty, on another branch, with a local commit: the next start changes nothing.
    git("switch", "-qc", "task/x", cwd=copy)
    (copy / "a").write_text("a")
    git("add", "a", cwd=copy)
    git("commit", "-qm", "mine", cwd=copy)
    (copy / "b").write_text("unsaved")
    head = git("rev-parse", "HEAD", cwd=copy).stdout
    assert _clone_step(bot_dir, f"shop={bare}") == ["rc=0"]
    assert git("rev-parse", "HEAD", cwd=copy).stdout == head
    assert git("branch", "--show-current", cwd=copy).stdout.strip() == "task/x"
    assert (copy / "b").read_text() == "unsaved"


@pytest.mark.parametrize("shape", ["symlink", "plain_folder", "worktree_file", "other_origin"])
def test_a_copy_that_is_not_this_projects_clone_is_reported_untouched(project, tmp_path, shape):
    bare, bot_dir = project
    copy = bot_dir / "projects/shop"
    copy.parent.mkdir()
    reason = "not_a_clone"
    if shape == "symlink":
        (tmp_path / "elsewhere").mkdir()
        copy.symlink_to(tmp_path / "elsewhere")
    elif shape == "plain_folder":
        copy.mkdir()
        (copy / "notes").write_text("keep")
    elif shape == "worktree_file":
        copy.mkdir()
        (copy / ".git").write_text("gitdir: /elsewhere\n")
    else:
        other = tmp_path / "other.git"
        gp.create_local_project(other, "other")
        git("clone", "--quiet", str(other), str(copy))
        reason = "origin_differs"
    origin = str(bare)
    before = sorted(p.name for p in copy.iterdir()) if not copy.is_symlink() else None
    lines = _clone_step(bot_dir, f"shop={origin}")
    assert lines == [f'EVENT project_clone_failed startup {{"project":"shop","reason":"{reason}"}}', "rc=0"]
    if before is not None:
        assert sorted(p.name for p in copy.iterdir()) == before
    assert f"PROJECT copy of shop not made: {reason}" in (bot_dir / "logs/startup.log").read_text()


def test_a_failed_clone_is_reported_and_the_rest_still_cloned(project, tmp_path):
    bare, bot_dir = project
    lines = _clone_step(bot_dir, f"gone={tmp_path / 'gone.git'} shop={bare}")
    assert lines == ['EVENT project_clone_failed startup {"project":"gone","reason":"clone_failed"}', "rc=0"]
    assert not (bot_dir / "projects/gone").exists()
    assert (bot_dir / "projects/shop/.git").is_dir()


def test_bots_without_projects_are_unchanged(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    assert _clone_step(bot_dir, "") == ["rc=0"]
    assert not (bot_dir / "projects").exists()


def test_start_bot_runs_the_clone_step_before_the_checkout_trust_seed():
    text = (LIB.parent / "start-bot.sh").read_text()
    assert text.index('clone_project_copies "$BOT_DIR" || true') < text.index('seed_all_checkouts "$BOT_DIR" || true')
