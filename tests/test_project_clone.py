"""start-bot.sh's clone step: each bot gets its own copy, and an existing copy is never touched."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from claudlobby import git_projects as gp
from claudlobby.project_folder_scan import CACHES
from tests.conftest import constructed_env
from tests.test_project_create import git

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "lib-common.sh"
#: A git whose clone is killed partway: the folder and its origin exist, nothing else.
KILLED_CLONE = """#!/bin/sh
if [ "$1" = clone ]; then
    for last; do :; done
    mkdir -p "$last/.git" && printf '[remote "origin"]\\n\\turl = %s\\n' "$4" >"$last/.git/config"
    exit 137
fi
exec REAL "$@"
"""


def _clone_step(bot_dir, projects, **environment):
    """Run clone_project_copies with emit_fleet_event recorded instead of sent."""
    script = (f'. "{LIB}"; emit_fleet_event() {{ printf "EVENT %s %s %s\\n" "$1" "$2" "$3"; }}; '
              'clone_project_copies "$1"; echo "rc=$?"')
    env = constructed_env(CLAUDLOBBY_PROJECTS=projects, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                          **environment)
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


@pytest.mark.parametrize("shape", ["missing", "working_copy", "linked", "in_data_root"])
def test_an_origin_that_is_not_a_shared_repository_is_reported_and_the_rest_cloned(project, tmp_path, shape):
    bare, bot_dir = project
    data = tmp_path / "data"
    origin = tmp_path / "gone.git"
    if shape == "working_copy":
        git("clone", "--quiet", str(bare), str(origin))
    elif shape == "linked":
        origin.symlink_to(bare)
    elif shape == "in_data_root":
        origin = data / "gone.git"
        gp.create_local_project(origin, "gone")
    lines = _clone_step(bot_dir, f"gone={origin} shop={bare}", CLAUDLOBBY_ROOT=data)
    assert lines == ['EVENT project_clone_failed startup {"project":"gone","reason":"not_a_shared_repository"}',
                     "rc=0"]
    assert (bot_dir / "projects/shop/.git").is_dir()
    assert sorted(p.name for p in (bot_dir / "projects").iterdir()) == ["shop"]


def test_an_interrupted_clone_never_passes_for_a_copy(project, tmp_path):
    bare, bot_dir = project
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "git").write_text(KILLED_CLONE.replace("REAL", shutil.which("git")))
    (stub / "git").chmod(0o755)
    killed = _clone_step(bot_dir, f"shop={bare}", PATH=f"{stub}{os.pathsep}{os.environ['PATH']}")
    assert killed == ['EVENT project_clone_failed startup {"project":"shop","reason":"clone_failed"}', "rc=0"]
    assert list((bot_dir / "projects").iterdir()) == []
    # A start that died with the clone leaves only the hidden folder; the next start clones afresh.
    (bot_dir / "projects/.cloning-shop/.git").mkdir(parents=True)
    assert _clone_step(bot_dir, f"shop={bare}") == ["rc=0"]
    assert sorted(p.name for p in (bot_dir / "projects").iterdir()) == ["shop"]
    assert (bot_dir / "projects/shop/.gitignore").read_text() == gp.STARTING_GITIGNORE


#: The Finder's picture file, whose name ends in a line break, never gets into a bot's copy.
LEFT_OUT = sorted({*CACHES} - {"Icon\r"})


def _project_with(tmp_path, *names, **environment):
    """A shared project that has only these files, and a bot's new copy of it."""
    work, bare, bot_dir = tmp_path / "work", tmp_path / "shop.git", tmp_path / "engineer"
    git("init", "-q", "-b", "main", str(work))
    for name in names:
        _write(work / name)
    git("add", "-Af", cwd=work)
    git("commit", "-qm", "start", cwd=work)
    git("clone", "-q", "--bare", str(work), str(bare))
    (bot_dir / "logs").mkdir(parents=True)
    assert _clone_step(bot_dir, f"shop={bare}", **environment) == ["rc=0"]
    copy = bot_dir / "projects/shop"
    assert git("status", "--porcelain", cwd=copy).stdout == ""  # the list itself is no change to the project
    return copy


def _write(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")


def _added(copy):
    """What "add everything" takes in, once packages and caches lie at the top and in a folder."""
    for name in LEFT_OUT:
        for place in ("", "web/"):
            _write(copy / f"{place}{name}{'' if name == '.DS_Store' else '/new'}")
    _write(copy / "page.html")
    git("add", "-A", cwd=copy)
    return git("diff", "--cached", "--name-only", cwd=copy).stdout.split()


def test_a_copy_of_a_project_without_an_ignore_list_leaves_packages_and_caches_out(tmp_path):
    assert _added(_project_with(tmp_path, "index.html")) == ["page.html"]


@pytest.mark.parametrize("kept", ["lib/node_modules/one.js", "Node_Modules/one.js", "lib/node_modules"])
def test_a_name_the_project_has_files_under_is_not_left_out(tmp_path, kept):
    added = [name.lower() for name in _added(_project_with(tmp_path, kept))]  # a Mac keeps the project's spelling
    assert added == ["node_modules/new", "page.html", "web/node_modules/new"]


def test_a_project_with_its_own_ignore_list_decides_for_itself(tmp_path):
    copy = _project_with(tmp_path, ".gitignore")
    assert {f"{name}/new" for name in LEFT_OUT if name != ".DS_Store"} < set(_added(copy))


def test_a_file_that_git_would_overwrite_unasked_stays_in_sight(tmp_path):
    copy = _project_with(tmp_path, "index.html")
    _write(copy / ".env")
    assert git("status", "--porcelain", cwd=copy).stdout == "?? .env\n"


@pytest.mark.parametrize("template", ["no folder", "no line break", "a link", "a linked folder"])
def test_the_list_a_git_template_brings(tmp_path, template):
    """`git init` settings of a person may bring a list, or a link to the one they use everywhere."""
    folder, mine = tmp_path / "template", tmp_path / "mine"
    _write(mine / "exclude")
    folder.mkdir()
    if template == "no line break":
        shutil.copytree(mine, folder / "info")
    elif template == "a link":
        (folder / "info").mkdir()
        (folder / "info/exclude").symlink_to(mine / "exclude")
    elif template == "a linked folder":
        (folder / "info").symlink_to(mine)
    copy = _project_with(tmp_path, "index.html", GIT_TEMPLATE_DIR=folder)
    assert (mine / "exclude").read_text() == "x"
    linked = template.startswith("a link")
    assert ("node_modules/new" in _added(copy)) is linked
    if template == "no line break":
        assert (copy / ".git/info/exclude").read_text().startswith("x\n")


def test_nothing_is_left_out_when_it_is_not_known_what_the_project_has(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "git").write_text(f'#!/bin/sh\n[ "$3" != ls-files ] || exit 1\nexec {shutil.which("git")} "$@"\n')
    (stub / "git").chmod(0o755)
    copy = _project_with(tmp_path, "index.html", PATH=f"{stub}{os.pathsep}{os.environ['PATH']}")
    assert "node_modules/new" in _added(copy)


def test_a_copy_that_was_there_before_gets_no_list(tmp_path):
    copy = _project_with(tmp_path, "index.html")
    (copy / ".git/info/exclude").write_text("mine\n")
    assert _clone_step(copy.parent.parent, f"shop={tmp_path / 'shop.git'}") == ["rc=0"]
    assert (copy / ".git/info/exclude").read_text() == "mine\n"


def test_bots_without_projects_are_unchanged(tmp_path):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    assert _clone_step(bot_dir, "") == ["rc=0"]
    assert not (bot_dir / "projects").exists()


def test_start_bot_runs_the_clone_step_before_the_checkout_trust_seed():
    text = (LIB.parent / "start-bot.sh").read_text()
    clone = text.index('clone_project_copies "$BOT_DIR" || true')
    check = text.index('native_admission start-bot recheck')
    spawn = text.index('bot_session_spawn "$TMUX_SOCKET"')
    assert clone < text.index('seed_all_checkouts "$BOT_DIR" || true') < check
    assert check < spawn < text.index('seed_all_checkouts "$BOT_DIR" "$_NATIVE_ADMISSION_MCP"')
