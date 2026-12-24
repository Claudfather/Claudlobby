"""Throwaway folders and git projects for the tests of `project look` and what follows it."""

from __future__ import annotations

import os
import subprocess

import pytest

ENV = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a.invalid",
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
