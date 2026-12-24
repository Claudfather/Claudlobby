"""Copying a folder in: the team's shared repository holds what the look showed, and the folder is left as it was."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from claudlobby import git_projects, project_folder as pf
from tests.fixtures.project_folders import (  # noqa: F401  (home, plain and repo are fixtures)
    ENV, commit as _commit, files as _files, git as _git, home, picture as _picture, plain, repo)


def _copy(folder, home, **looked):
    shared = home / "claudfather-projects/shop.git"
    found = pf.look(str(folder), **looked)
    return shared, pf.copy_in(str(folder), "shop", shared, root=home / "data", expect=found["fingerprint"], **looked)


def _out(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, env=ENV, check=True, capture_output=True, text=True).stdout


def _clone(shared, tmp_path):
    _git(tmp_path, "clone", "-q", str(shared), "clone")
    return tmp_path / "clone"


def test_a_git_folder_comes_with_its_history_and_nothing_else(repo, home, tmp_path):
    _files(repo, {".gitignore": ".env\n"})
    _commit(repo, "Second")
    _git(repo, "branch", "other")
    _git(repo, "tag", "v1")
    _git(repo, "config", "remote.origin.url", "https://name:secret@host.invalid/shop")
    _files(repo, {".env": "KEY=1"})
    before = _picture(repo)
    shared, found = _copy(repo, home)
    assert _picture(repo) == before
    assert _out(shared, "for-each-ref", "--format=%(refname)") == "refs/heads/main\n"
    assert _out(shared, "rev-parse", "main").strip() == found["copied"] == _out(repo, "rev-parse", "HEAD").strip()
    assert _out(shared, "log", "--format=%s", "main") == "Second\nWork\n"
    assert "secret" not in (shared / "config").read_text() and not (shared / "objects/info/alternates").exists()
    copy = _clone(shared, tmp_path)
    assert not (copy / ".env").exists() and (copy / "index.html").read_bytes() == (repo / "index.html").read_bytes()
    assert git_projects.usable_local_project(shared, tmp_path / "data")
    _git(copy, "commit", "-q", "--allow-empty", "-m", "x")
    refused = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=copy, env=ENV, capture_output=True, text=True)
    assert refused.returncode and "project merge" in refused.stderr


def test_without_history_the_key_files_and_the_past_stay_behind(repo, home, tmp_path):
    _files(repo, {".env": "KEY=secret-value", "run.sh": "#!/bin/sh\n"})
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("index.html")
    _commit(repo)
    before = _picture(repo)
    shared, found = _copy(repo, home, history=False)
    assert _picture(repo) == before  # not even a date in its .git
    assert _out(shared, "log", "--format=%s %an", "main") == "Start shop Claudlobby\n"
    everything = _out(shared, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    assert not any("secret-value" in _out(shared, "cat-file", "-p", name) for name in everything)
    copy = _clone(shared, tmp_path)
    assert not (copy / ".env").exists() and os.access(copy / "run.sh", os.X_OK) and (copy / "link").is_symlink()


def test_a_plain_folder_comes_byte_for_byte(plain, home, tmp_path):
    _files(plain, {".gitattributes": "* text eol=lf\n", "win.txt": "one\r\ntwo\r\n", "odd\nname": "x",
                   "node_modules/a.js": "", ".env": "KEY=1"})
    (plain / "run.sh").write_text("#!/bin/sh\n")
    (plain / "run.sh").chmod(0o755)
    (plain / "link").symlink_to("index.html")
    before = _picture(plain)
    shared, _ = _copy(plain, home)
    assert _picture(plain) == before and not (plain / ".git").exists()
    kept = {".gitattributes", "win.txt", "odd\nname", "run.sh", "link", "index.html", "src/app.js"}
    assert set(_out(shared, "ls-tree", "-r", "-z", "--name-only", "main").split("\0")[:-1]) == kept
    raw = subprocess.run(["git", "cat-file", "blob", "main:win.txt"], cwd=shared, env=ENV, capture_output=True).stdout
    assert raw == b"one\r\ntwo\r\n"
    modes = {row.split("\t")[1]: row[:6] for row in _out(shared, "ls-tree", "-r", "-z", "main").split("\0")[:-1]}
    assert (modes["run.sh"], modes["link"], modes["index.html"]) == ("100755", "120000", "100644")


def test_a_sha256_project_stays_one(home):
    folder = home / "new"
    _files(folder, {"a.txt": "a"})
    _git(folder, "init", "-q", "-b", "main", "--object-format=sha256")
    _commit(folder)
    shared, found = _copy(folder, home)
    assert len(found["copied"]) == 64 and _out(shared, "rev-parse", "main").strip() == found["copied"]


@pytest.mark.parametrize("change", ("file", "behind"))
def test_a_folder_that_changed_since_the_look_is_not_copied(plain, home, change):
    found = pf.look(str(plain))
    _files(plain, {"new.txt" if change == "file" else ".env": "x"})
    shared = home / "claudfather-projects/shop.git"
    with pytest.raises(pf.FolderRefused) as refused:
        pf.copy_in(str(plain), "shop", shared, root=home / "data", expect=found["fingerprint"])
    assert refused.value.reason == "not_the_same" and list(shared.parent.iterdir()) == []


def test_a_project_that_is_there_is_never_replaced(plain, home, monkeypatch):
    shared, _ = _copy(plain, home)
    kept = _picture(shared)
    found = pf.look(str(plain))
    for there in (True, False):  # also when it appeared only while we copied
        if not there:
            real = os.path.lexists
            monkeypatch.setattr(pf.os.path, "lexists", lambda path: False if Path(path) == shared else real(path))
        with pytest.raises(git_projects.ProjectGitError) as refused:
            pf.copy_in(str(plain), "shop", shared, root=home / "data", expect=found["fingerprint"])
        assert refused.value.reason == "project_exists"
    assert _picture(shared) == kept and [path.name for path in shared.parent.iterdir()] == ["shop.git"]


def test_a_folder_with_its_own_picture(plain, home):
    _files(plain, {"Icon\r": "", "odd\r": "x"})
    shared, _ = _copy(plain, home)
    # As bytes: read as text, a last \r would come back as a new line.
    listed = subprocess.run(["git", "-C", str(shared), "ls-tree", "-r", "-z", "--name-only", "main"],
                            env=ENV, check=True, capture_output=True).stdout
    assert set(listed.split(b"\0")[:-1]) == {b"index.html", b"src/app.js", b"odd\r"}


def test_what_a_killed_run_left_is_removed_and_nothing_else(plain, home):
    projects = home / "claudfather-projects"
    _files(projects, {".shop-abcd1234/new.git/HEAD": "", ".shop-abcd5678/mine.txt": "mine", ".shop-other-abcd1234/new.git/HEAD": ""})
    _copy(plain, home)
    assert {path.name for path in projects.iterdir()} == {"shop.git", ".shop-abcd5678", ".shop-other-abcd1234"}
