"""bin/test-local.py: the one-command local test run (dev-loop).

These cases build no export and no venv: they check what it selects, that its
run directory goes away when a setup step fails, and that nothing to run is
not reported as a pass.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import git_isolation_env

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "bin" / "test-local.py"
IDENTITY = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "test"), ("EMAIL", "test@example.invalid"))}


@pytest.fixture
def tl():
    """bin/test-local.py, loaded as a module."""
    spec = importlib.util.spec_from_file_location("test_local", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _plain_git(monkeypatch):
    for key, value in git_isolation_env(os.devnull, **IDENTITY).items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _write(repo, files):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")


def test_changed_test_files_lists_committed_unstaged_and_untracked_tests(tl, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, {"tests/test_committed.py": "a\n", "tests/test_unstaged.py": "a\n",
                  "tests/test_deleted.py": "a\n", "tests/test_untouched.py": "a\n",
                  "claudlobby/x.py": "a\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write(repo, {"tests/test_committed.py": "b\n"})
    (repo / "tests" / "test_deleted.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "work")
    _write(repo, {"tests/test_unstaged.py": "b\n", "tests/test_new.py": "a\n",
                  "claudlobby/x.py": "b\n"})
    monkeypatch.setattr(tl, "REPO", repo)
    assert tl.changed_test_files() == [
        "tests/test_committed.py", "tests/test_new.py", "tests/test_unstaged.py"]


def test_the_run_directory_is_removed_when_setup_fails(tl, tmp_path, monkeypatch):
    made = []

    def failing_export(_repo, dest):
        made.append(dest)
        dest.mkdir(parents=True)
        (dest / "partial").write_text("x", encoding="utf-8")
        raise subprocess.CalledProcessError(1, ["git"])

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "export_working_tree", failing_export)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["tests/test_test_local.py"]) == 3
    assert [d.parent.parent for d in made] == [tmp_path]  # it did make a tl-* dir
    assert list(tmp_path.glob("tl-*")) == []


def test_nothing_to_run_is_not_a_pass(tl, monkeypatch):
    monkeypatch.setattr(tl, "changed_test_files", lambda: [])
    assert tl.main([]) == 5


def test_flags_alone_still_select_changed_files_not_the_whole_suite(tl, monkeypatch):
    """`-q` names no test, so pytest would run the whole suite; select as with no args."""
    asked = []
    monkeypatch.setattr(tl, "changed_test_files", lambda: asked.append(1) or [])
    assert tl.main(["-q"]) == 5
    assert asked == [1]
