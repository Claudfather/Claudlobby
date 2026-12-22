"""bin/test-local.py: the one-command local test run (dev-loop).

These cases build no export and no venv: they check what it selects, that its
run directory goes away when a setup step fails, and that nothing to run is
not reported as a pass.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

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


def test_pins_runs_the_files_that_hold_a_marked_test_and_nothing_else(tl, tmp_path, monkeypatch):
    _write(tmp_path, {
        "tests/test_marked.py": 'import pytest\n@pytest.mark.pin("a list", steps="here")\ndef test_a(): ...\n',
        "tests/deeper/test_method.py": 'class TestB:\n    @pytest.mark.pin("b", steps="here")\n    def test_b(self): ...\n',
        "tests/test_plain.py": '"""Says @pytest.mark.pin( in words."""\ndef test_c(): ...\n',
    })
    monkeypatch.setattr(tl, "REPO", tmp_path)
    assert tl.pinned_test_files() == ["tests/deeper/test_method.py", "tests/test_marked.py"]


def test_pins_with_no_marked_test_is_not_a_pass(tl, monkeypatch, capsys):
    monkeypatch.setattr(tl, "pinned_test_files", lambda: [])
    assert tl.main(["--pins"]) == 5
    assert "nothing was checked" in capsys.readouterr().err


def test_pins_takes_no_other_argument(tl):
    assert tl.main(["--pins", "tests/test_test_local.py"]) == 4


@pytest.mark.parametrize("rc", [0, 1])
def test_pins_says_what_it_leaves_out_and_keeps_every_file_in_its_own_directory(tl, tmp_path, monkeypatch, capsys, rc):
    ran = []

    def run(cmd, cwd, env=None, check=False):
        ran.append((cmd, env))
        return subprocess.CompletedProcess(cmd, rc if "pytest" in cmd else 0)

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "subprocess", SimpleNamespace(run=run, CalledProcessError=subprocess.CalledProcessError))
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--pins"]) == rc
    argv, env = ran[-1]
    assert argv[1:6] == ["-m", "pytest", "-q", "-m", "pin"] and argv[6:] == tl.pinned_test_files()
    assert Path(env["CLAUDLOBBY_TEST_TMPDIR"]).parent == tmp_path  # its own tl-* directory, not the shared root
    out = capsys.readouterr().out
    assert "Not covered: tests/test_front_end_contract.py" in out and ("lists hold." in out) is (rc == 0)
    assert list(tmp_path.glob("tl-*")) == []


def test_the_file_pins_leaves_out_exists_and_every_pin_names_its_list_and_steps(tl):
    assert (REPO / tl.PINS_LEFT_OUT[0]).is_file()
    marks = [node for path in tl.pinned_test_files()
             for node in ast.walk(ast.parse((REPO / path).read_text(encoding="utf-8")))
             if isinstance(node, ast.Call) and ast.unparse(node.func) == "pytest.mark.pin"]
    assert marks
    for mark in marks:
        assert len(mark.args) == 1 and [word.arg for word in mark.keywords] == ["steps"], ast.unparse(mark)
