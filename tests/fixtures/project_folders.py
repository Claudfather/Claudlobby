"""Throwaway folders and git projects for the tests of `project look` and what follows it."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from claudlobby import git_projects, project_folder, project_latest

# No tidying up in the background: from a file, which also reaches the git at the other end of a push, and once more for a
# test that reads the person's own settings.
ENV = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
       "GIT_CONFIG_GLOBAL": str(Path(__file__).with_suffix(".gitconfig")), "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
       "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0",
       "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a.invalid",
       "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a.invalid"}


def git(folder, *args):
    subprocess.run(["git", *args], cwd=folder, env=ENV, check=True, capture_output=True)


def files(folder, files):
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def plain(home):
    files(home / "shop", {"index.html": "<h1>Shop</h1>", "src/app.js": "go()"})
    return home / "shop"


@pytest.fixture
def repo(plain):
    git(plain, "init", "-q", "-b", "main")
    commit(plain)
    return plain


def commit(folder, message="Work"):
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", message)


def picture(folder):
    return {path: (path.lstat().st_mtime_ns, path.lstat().st_ctime_ns, path.lstat().st_size)
            for path in [folder, *folder.rglob("*")]}


def out(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, env=ENV, check=True, capture_output=True, text=True).stdout.strip()


#: The merges a person approved, as Claudlobby's own record would answer them.
MERGED: list[tuple[str, str]] = []


@pytest.fixture
def give(home, monkeypatch):
    """Give a folder to the team, and answer its shared repository."""
    MERGED.clear()
    monkeypatch.setattr(project_latest, "_merges", lambda *asked: list(MERGED))

    def give(folder, **looked):
        shared = home / "claudfather-projects/shop.git"
        found = project_folder.look(str(folder), **looked)
        project_folder.copy_in(str(folder), "shop", shared, root=home / "data", expect=found["fingerprint"], **looked)
        return shared
    return give


def team(shared, tmp_path, new=(), gone=(), approved=True):
    """The team's work, merged as the lead's command merges it."""
    clone = tmp_path / "clone"
    if not clone.exists():
        git(tmp_path, "clone", "-q", str(shared), "clone")
    git(clone, "pull", "-q", "origin", "main")
    for name in gone:
        (clone / name).unlink()
    files(clone, dict(new))
    git(clone, "add", "-A", "-f")
    git(clone, "commit", "-q", "-m", "Team")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/work")
    merged = git_projects.merge_into_main(shared, out(clone, "rev-parse", "HEAD"), message="Merge", reflog="Merge",
                                          identity=("L", "l.invalid"))
    if approved:
        MERGED.append(merged)
