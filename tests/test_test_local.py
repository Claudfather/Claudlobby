"""bin/test-local.py: the one-command local test run (dev-loop).

These cases make no venv: they check what it selects, that its run directory goes
away when a setup step fails or the run is stopped, and that nothing to run is not
reported as a pass.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import constructed_env, git_isolation_env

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
        "tests/test_gone.py": "",
    })
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "tests/test_marked.py", "tests/test_gone.py")
    (tmp_path / "tests/test_gone.py").unlink()  # listed, then removed before it is read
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
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--pins"]) == rc
    argv, env = ran[-1]
    assert "PYTHONDONTWRITEBYTECODE" not in env  # the tests run as on GitHub
    assert argv[1:6] == ["-m", "pytest", "-q", "-m", "pin"] and argv[6:] == tl.pinned_test_files()
    own = Path(env["CLAUDLOBBY_TEST_TMPDIR"])
    assert own.parent == tmp_path  # its own tl-* directory, not the shared root
    assert {step_env["TMPDIR"] for _cmd, step_env in ran} == {str(own / "scratch/tmp")}  # the build's files too
    out = capsys.readouterr().out
    assert "Not covered: tests/test_front_end_contract.py" in out and ("list that ran holds." in out) is (rc == 0)
    assert list(tmp_path.glob("tl-*")) == []


def test_the_file_pins_leaves_out_exists_and_every_pin_names_its_list_and_steps(tl):
    assert (REPO / tl.PINS_LEFT_OUT[0]).is_file()
    marks = []
    for path in tl._git("grep", "-l", "mark.pin", "--", "tests/*.py").splitlines():
        text = (REPO / path).read_text(encoding="utf-8")
        nodes = list(ast.walk(ast.parse(text)))
        found = [n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "pytest.mark.pin"]
        # Any other form (no brackets, `pytestmark = ...`, `from pytest import mark`) would be passed over by --pins.
        uses = sum(isinstance(n, ast.Attribute) and ast.unparse(n).endswith("mark.pin") for n in nodes)
        assert uses == len(found) == len(tl.PIN.findall(text)), path
        marks += found
    assert marks
    for mark in marks:
        assert len(mark.args) == 1 and [word.arg for word in mark.keywords] == ["steps"], ast.unparse(mark)


GOOD_NOTE = "### Fixed — a thing (#1)\n\nWhy.\n"


@pytest.fixture
def branch(tl, tmp_path, monkeypatch):
    """A repository on branch fix/a, one commit past origin/main, with this checkout's checkers."""
    repo = tmp_path / "repo"
    checkers = ("bin/changelog.py", ".github/actions/content-check/content_check.py",
                ".github/content-check-allow.txt", ".github/workflows/verify-rollout.yml",
                ".github/workflows/rollout-check.yml")
    _write(repo, {name: (REPO / name).read_text(encoding="utf-8") for name in checkers})
    _write(repo, {"changelog.d/README.md": "x\n", "CHANGELOG.md": "## [Unreleased]\n", "claudlobby/thing.py": "a = 1\n",
                  "tests/ci_shards.py": "LIMIT = 1\n"})
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "fix/a")
    monkeypatch.setattr(tl, "REPO", repo)

    def commit(files):
        _write(repo, files)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "work")
    return commit


@pytest.mark.parametrize("files, body, says", [
    ({"changelog.d/fix-a.md": GOOD_NOTE}, None, None),
    ({"claudlobby/thing.py": "a = 2\n"}, None, "adds no changelog entry"),
    ({"claudlobby/thing.py": "a = 2\n"}, "Changelog: none — a rename\n\n## Harness\nN/A: a rename\n\n## Rollout check\n"
     "- **Observe:** it runs\n- **Control:** it did not\n- **When:** today\n- **Who:** me\n", None),
    ({"changelog.d/fix-a.md": GOOD_NOTE}, "Words.", 'no "## Harness" section'),
    ({"changelog.d/fix-a.md": GOOD_NOTE}, "## Harness\nN/A: docs\n## Rollout check\nN/A: docs-only\n", None),
    ({"changelog.d/fix-a.md": GOOD_NOTE, "claudlobby/thing.py": "a = 2\n"},
     "## Harness\nN/A: docs\n## Rollout check\nN/A: docs-only\n", "outside docs-paths"),
    ({"changelog.d/fix-a.md": GOOD_NOTE, "claudlobby/thing.py": "a = '/ho" "me/marta/x'\n"}, None, "home-path"),
], ids=["note", "no-note", "opted-out", "no-sections", "docs-only", "not-docs-only", "home-folder"])
def test_push_says_what_githubs_checks_would_say_of_the_last_commit(tl, branch, capsys, files, body, says):
    branch(files)
    assert tl.push_text("main", body) is (says is None)
    out = capsys.readouterr().out
    assert says is None or says in out, out
    assert ("would fail" in out) is (says is not None)


def test_push_judges_a_description_by_the_commit_and_not_by_loose_files(tl, branch, capsys):
    """GitHub sees neither, so a docs-only description holds beside them."""
    branch({"changelog.d/fix-a.md": GOOD_NOTE, "documentation/a.md": "x\n"})
    _write(tl.REPO, {"bin/loose.txt": "never added\n", "claudlobby/thing.py": "a = 'not committed'\n"})
    assert tl.push_text("main", "## Harness\nN/A: docs\n## Rollout check\nN/A: docs-only\n") is True
    out = capsys.readouterr().out
    assert "Rollout check: would pass" in out and "the changelog, content and description checks don't" in out
    _git(tl.REPO, "rm", "-q", "-f", "claudlobby/thing.py")
    _git(tl.REPO, "commit", "-q", "-m", "a deleted file counts")
    assert tl.push_text("main", "## Harness\nN/A: docs\n## Rollout check\nN/A: docs-only\n") is False
    assert "claudlobby/thing.py" in capsys.readouterr().out


def test_push_judges_a_stacked_branch_against_the_branch_below_it(tl, branch, capsys):
    branch({"changelog.d/fix-a.md": GOOD_NOTE})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/fix/a", "HEAD")
    _git(tl.REPO, "checkout", "-q", "-b", "fix/b")
    branch({"changelog.d/fix-b.md": GOOD_NOTE})
    assert tl.push_text("main", None) is False
    assert "--base <that branch>" in capsys.readouterr().out
    assert tl.push_text("fix/a", None) is True


def test_push_notes_a_new_skip_unless_the_limits_move_too(tl, branch):
    branch({"tests/test_new.py": "import pytest\n@pytest.mark.skipif(True, reason='x')\ndef test_a(): ...\n",
            "tests/test_b c.py": "import pytest\n@pytest.mark.skip\ndef test_a(): ...\n"})
    assert tl.new_skips("main") == ["tests/test_b c.py", "tests/test_new.py"]
    branch({"tests/ci_shards.py": "LIMIT = 2\n"})
    assert tl.new_skips("main") == []


def test_push_picks_changed_tests_then_related_ones_and_counts_the_rest(tl, branch, monkeypatch):
    monkeypatch.setattr(tl, "PUSH_SECONDS", 10)
    branch({
        "claudlobby/thing.py": "a = 2\n",
        "tests/test_changed.py": "def helper(): ...\n",
        "tests/test_imports_a_changed_test.py": "from tests.test_changed import helper\n",
        "tests/test_names_it.py": "from claudlobby import thing\n",
        "tests/test_too_slow.py": "from claudlobby import thing\n",
        "tests/test_other.py": "something = 1\n",
        ".test_durations": "{}",
    })
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    branch({
        "claudlobby/thing.py": "a = 3\n", "tests/test_changed.py": "def helper(): return 1\n", "tests/test_new.py": "x = 1\n",
        ".test_durations": json.dumps({"tests/test_changed.py::test_a": 4, "tests/test_changed.py::test_b": 2,
                                       "tests/test_names_it.py::test_a": 1, "tests/test_imports_a_changed_test.py::test_a": 2,
                                       "tests/test_too_slow.py::test_a": 9, "tests/test_other.py::test_a": 0}),
    })
    quick, new, slow, related, more = tl.quick_test_files("main")
    assert (quick, new, slow) == (["tests/test_changed.py"], ["tests/test_new.py"], [])
    assert list(related.items()) == [("tests/test_names_it.py", 1), ("tests/test_imports_a_changed_test.py", 2)]
    assert more == 1


@pytest.mark.parametrize("text, codes, result", [
    (True, [0, 0, 0], 0), (False, [0, 0, 0], 1), (True, [1, 0], 1), (True, [0, 1], 1), (True, [0, 5, 5], 0),
    (True, [0, 2], 2), (True, [2, 0], 2), (True, [0, 0, 1], 1), (True, [0, 0, None], 0), (True, [0, 0, 2], 2),
    (True, [-9, 0], 137), (True, [0, -11], 139), (True, [None, 0, 0], 0), (True, [0, None, 0], 0),
    (True, [0, 0, "failed, then stopped"], 1), (True, [0, 0, "failed, then 2"], 1), (True, ["failed, then stopped", None], 1), (True, ["failed, then 137", 0], 137),
    (True, [0, "failed, then stopped"], 1),
], ids=["all-hold", "text", "pins", "quick", "nothing-selected", "quick-broken", "pins-broken", "slow", "slow-unfinished", "slow-broken",
        "pins-killed", "quick-killed", "pins-unfinished", "quick-unfinished", "slow-failed-then-stopped", "slow-failed", "pins-failed-quick-unfinished", "pins-failed-then-killed",
        "quick-failed-then-stopped"])
def test_push_passes_only_when_every_part_does(tl, tmp_path, monkeypatch, capsys, text, codes, result):
    """One code per pytest run: the pins, the quick files, then the new or slow ones only while nothing has failed.
    None is a run stopped at its limit: unfinished, not failed. One that saw a failure first still counts as failed."""
    ran = []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        ran.append(cmd)
        assert 0 < limit <= tl.PUSH_LIMIT
        code = codes[len(ran) - 1]
        if isinstance(code, str):
            tl._noter(cwd).with_suffix(".failed").write_text("tests/test_slow.py::test_a\n")
            code = int(code.split()[-1]) if code[-1].isdigit() else None
        if code is None:
            raise subprocess.TimeoutExpired(cmd, limit)
        return subprocess.CompletedProcess(cmd, code)

    asked = []
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "say_what_the_base_fails", lambda base, failed, _left: asked.append((base.ref, failed)) or [])
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: text)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (["tests/test_quick.py"], [], ["tests/test_slow.py"], {}, 3))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == result
    assert len(ran) == len(codes)
    assert "pin" in ran[0] and "tests/test_quick.py" in ran[1] and all("tests/test_slow.py" in cmd for cmd in ran[2:])
    out = capsys.readouterr().out
    cut = (None, "failed, then stopped")  # the ways a run ends at its limit
    finished = len(codes) == 3 and codes[2] in (0, 5)  # the slow ones: not cut off, and not stopped at a failure
    all_ran = finished and None not in codes
    saw_a_failure = any(isinstance(code, str) for code in codes)
    assert ("Quick tests NOT finished. Run them: python3 bin/test-local.py tests/test_quick.py" in out) is (codes[1] in cut)
    assert [line.endswith("python3 bin/test-local.py --pins") for line in out.splitlines()
            if "the pinned lists did NOT finish" in line] == [True] * (codes[0] in cut)
    assert asked == ([("origin/main", ["tests/test_slow.py::test_a"])] if saw_a_failure else [])
    assert ("  failed: tests/test_slow.py::test_a" in out) is ("failed, then stopped" in codes)
    assert ("NOT finished. Run them: python3 bin/test-local.py tests/test_slow.py" in out) is not finished
    assert "3 other test file(s) that name a changed file were not run" in out
    assert ("Push it." in out) is (result == 0 and all_ran)
    assert ("nothing found in what ran" in out) is (result == 0 and not all_ran)
    assert ("not ready to push" in out) is (result != 0)
    assert list(tmp_path.glob("tl-*")) == []


@pytest.mark.parametrize("seconds", [30, 300])
def test_push_limit_gives_the_tests_that_long(tl, tmp_path, monkeypatch, seconds):
    now, limits = [0.0], []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" in cmd:
            limits.append(limit)
            now[0] += 10
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (["tests/test_quick.py"], [], [], {}, 0))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push", "--limit", str(seconds)]) == 0
    assert limits == [seconds, seconds - 10]  # the pins, then the quick file


def test_push_limit_is_not_for_the_hook(tl, capsys):
    with pytest.raises(SystemExit) as refused:
        tl.main(["--push", "--hook", "--limit", "300"])
    assert refused.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize("seconds", ["0", "-5"])
def test_push_limit_takes_a_second_or_more(tl, monkeypatch, capsys, seconds):
    monkeypatch.setattr(tl, "push_text", lambda *_args: pytest.fail("the check went on"))
    with pytest.raises(SystemExit) as refused:
        tl.main(["--push", "--limit", seconds])
    assert refused.value.code == 2
    assert "--limit takes 1 second or more" in capsys.readouterr().err


@pytest.mark.parametrize("one_ran", [False, True], ids=["none-ran", "one-ran"])
def test_push_says_when_no_test_ran_to_its_end(tl, tmp_path, monkeypatch, capsys, one_ran):
    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        if one_ran:
            tl._noter(cwd).with_suffix(".ran").touch()
        raise subprocess.TimeoutExpired(cmd, limit)  # every part is cut

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (["tests/test_quick.py"], [], [], {}, 0))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == 0
    out = capsys.readouterr().out
    assert ("no test ran to its end" in out) is not one_ran
    assert out.splitlines()[-1].endswith("The tests named above did not all run.")


@pytest.mark.parametrize("rc, kept, says", [
    (1, ["tests/test_old.py::test_a"], ["fails on origin/main too: tests/test_old.py::test_a", "1 of them passed there"]),
    (0, [], ["2 of them passed there"]),
    (1, ["tests/test_old.py::test_other"], ["2 of them passed there"]),
    (4, ["tests/test_old.py"], ["too: tests/test_old.py::test_a", "too: tests/test_old.py::test_c"]),  # it can't be read there
    (4, [], ["Nothing is known about origin/main for the other 2"]),
    (None, ["tests/test_old.py::test_a"], ["too: tests/test_old.py::test_a", "for the other 1"]),
])
def test_push_says_which_failures_the_base_has_too(tl, branch, tmp_path, capsys, rc, kept, says):
    branch({"tests/test_old.py": "def test_a(): ...\ndef test_c(): ...\n"})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    run, ran = tmp_path / "run", []
    run.mkdir()

    def execute(cmd, cwd, check=False, env=None, limit=None):
        if cmd[0] == "bash":
            return subprocess.run(cmd, check=check)
        if "pytest" in cmd:
            assert (cwd / "tests/test_old.py").is_file()  # the base's own files are there
            assert env["PATH"].startswith(str(run / "base/.venv/bin"))
            ran.append(cmd)
            tl._noter(cwd).with_suffix(".failed").write_text("".join(f"{node}\n" for node in kept))
            if rc is None:
                raise subprocess.TimeoutExpired(cmd, limit)
            return subprocess.CompletedProcess(cmd, rc)
        return subprocess.CompletedProcess(cmd, 0)

    failed = ["tests/test_new.py::test_b", "tests/test_old.py::test_a", "tests/test_old.py::test_c", "tests/test_old.py::test_added"]
    base = tl.Base("origin/main", "uv", run, {"PATH": f"{run / 'export'}/.venv/bin:/bin"}, execute, None)
    tl.say_what_the_base_fails(base, failed, 60)
    assert tl.KEEP_LESS[-1] in ran[0] and ran[0][-3:] == ["--tb=no", *failed[1:3]]  # a test the base lacks is not asked for
    out = capsys.readouterr().out
    assert all(line in out for line in says), out
    assert len(base.unknown) == sum(int(line.split()[-1]) for line in says if "for the other" in line)
    tl.say_what_the_base_fails(tl.Base("origin/main", "uv", run, {"PATH": ""}, None, None), failed, 5)  # no time left: starts nothing
    assert "--on origin/main tests/test_old.py::test_a tests/test_old.py::test_c" in capsys.readouterr().out


@pytest.mark.parametrize("failed, theirs, unknown", [
    (["test_a[new]", "test_b"], [], []), (["test_a[new]", "test_c[old]"], ["test_c[old]"], []), (["TestNew::test_a"], [], []),
    ([f"test_c[{n}]" for n in range(25)], [], [f"test_c[{n}]" for n in range(20, 25)]),
], ids=["a-new-case", "a-new-case-and-the-bases", "in-a-new-class", "many"])
def test_a_case_the_base_lacks_does_not_hide_the_others(tl, branch, tmp_path, failed, theirs, unknown):
    """Real pytest, which runs nothing when it is asked for a case that isn't there."""
    text = ("import pytest\n@pytest.mark.parametrize('x', ['old'])\ndef test_a(x): ...\ndef test_b(): ...\n"
            "@pytest.mark.parametrize('x', ['old'])\ndef test_c(x): assert False\n")
    branch({"tests/test_v.py": text})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")

    def execute(cmd, cwd, env, limit, **options):
        return subprocess.run([sys.executable, *cmd[1:]], cwd=cwd, timeout=60, **options,
                              env=constructed_env(PYTHONPATH=tl._noter(cwd).parent))

    base = tl.Base("origin/main", None, tmp_path, {"PATH": ""}, execute, None)
    base.made = tl.COMMITTED_ONLY = True
    _write(tmp_path / "base", {"tests/test_v.py": text, "pytest.ini": "[pytest]\n"})
    names = [f"tests/test_v.py::{name}" for name in failed]
    assert tl.say_what_the_base_fails(base, names, 60) == [f"tests/test_v.py::{name}" for name in theirs]
    assert base.unknown == [f"tests/test_v.py::{name}" for name in unknown]


def test_on_runs_the_named_tests_on_that_commit(tl, branch, tmp_path, monkeypatch):
    branch({"claudlobby/thing.py": "a = 2\n"})
    ran, real = [], subprocess.run

    def run(cmd, cwd=None, **options):
        if cmd[0] != ".venv/bin/python":
            return real(cmd, cwd=cwd, **options)
        ran.append((cmd, (cwd / "claudlobby/thing.py").read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(tl, "_prepare", lambda *_args: None)
    monkeypatch.setattr(tl.subprocess, "run", run)
    assert tl.main(["--on", "origin/main", "tests/test_gone.py::test_a"]) == 0
    assert ran[-1][0][-1] == "tests/test_gone.py::test_a" and ran[-1][1] == "a = 1\n"
    for wrong in ([], ["-q"], ["--push"], ["--pins"], ["tests/test_gone.py", "--push"]):
        assert tl.main(["--on", "origin/main", *wrong]) == 4


@pytest.mark.parametrize("theirs, seconds, says, same", [
    ({"tests/test_old.py": "ImportError: cannot import name 'gone'"}, 60, "either, with the same error. No test of tests/test_old.py ran, apart from its pins.", True),
    ({"tests/test_old.py": "SyntaxError: invalid syntax"}, 60, "either, but the error is another one", False),
    ({}, 60, "tests/test_old.py loads on origin/main: look at this branch", False),
    (None, 60, "Nothing is known about origin/main. To see if", False),  # its tree could not be made or asked
    ({}, 5, "python3 bin/test-local.py --on origin/main tests/test_old.py", False),
], ids=["same", "another-reason", "loads-there", "no-answer", "no-time"])
def test_push_says_which_files_do_not_load_and_if_the_base_has_that_too(tl, branch, monkeypatch, tmp_path, capsys,
                                                                       theirs, seconds, says, same):
    branch({"tests/test_old.py": "def test_a(): ...\n"})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    asked = []
    monkeypatch.setattr(tl.Base, "pytest", lambda _self, args, _seconds, **_options: asked.append(args) or (None if theirs is None else 1))
    monkeypatch.setattr(tl, "unloaded", lambda _export: theirs)
    base = tl.Base("origin/main", "uv", tmp_path, {"PATH": ""}, None, None)
    broken = {"tests/test_new.py": "NameError: x", "tests/test_old.py": "ImportError: cannot import name 'gone'"}
    assert tl.not_loading_there_either(base, broken, seconds) == (["tests/test_old.py"] if same else [])
    assert set(base.unknown) <= set(broken)
    assert asked == ([["--collect-only", "tests/test_old.py"]] if seconds > 20 else [])
    assert says in capsys.readouterr().out


@pytest.mark.parametrize("pin_fails, there_too, code, later, result", [
    (False, True, 1, [0, 0], 0), (False, True, 1, [0, None], 0), (False, True, 1, [1], 1), (False, False, 1, [0], 1),
    (True, True, 1, [0], 1), (False, True, 137, [0], 137), (False, True, None, [0], 1),
], ids=["not-ours", "not-ours-slow-cut-off", "not-ours-but-a-quick-test-fails", "ours", "a-pin-too", "killed", "cut-off"])
@pytest.mark.parametrize("node", ["tests/test_quick.py", "tests/test_quick.py::TestC"])
def test_a_file_that_does_not_load_refuses_unless_the_base_has_that_too(tl, tmp_path, monkeypatch, capsys,
                                                                       node, pin_fails, there_too, code, later, result):
    ran = []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        ran.append(cmd)
        if len(ran) > 1:
            if later[len(ran) - 2] is None:
                raise subprocess.TimeoutExpired(cmd, limit)
            return subprocess.CompletedProcess(cmd, later[len(ran) - 2])
        tl._noter(cwd).with_suffix(".unloaded").write_text(json.dumps([node, "E   ImportError: x"]) + "\n")
        tl._noter(cwd).with_suffix(".failed").write_text(f"{node}\n" + "tests/test_pin.py::test_a\n" * pin_fails)
        if code is None:
            raise subprocess.TimeoutExpired(cmd, limit)
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "not_loading_there_either", lambda _base, broken, _left: list(broken) if there_too else [])
    compared = []
    monkeypatch.setattr(tl, "say_what_the_base_fails", lambda _base, failed, _left: compared.extend(failed) or [])
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (["tests/test_quick.py", "tests/test_b.py"], [], ["tests/test_slow.py"], {}, 0))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == result
    assert "tests" in ran[0] and "--continue-on-collection-errors" in ran[0]  # every test file is loaded
    assert "tests/test_b.py" in ran[1] and "tests/test_quick.py" not in ran[1]
    assert len(ran) == 1 + len(later)  # the slow ones run only while nothing has failed
    assert compared == ["tests/test_pin.py::test_a"] * pin_fails
    out = capsys.readouterr().out
    assert "1 test file(s) do NOT load:\n  " + node + ": ImportError: x\n" in out
    assert "Push it." not in out and ("nothing found in what ran" in out) is (result == 0)  # that file's tests did not run


@pytest.mark.parametrize("codes, order, result, last", [
    ([0, 0, 0, 0, 0], ["quick", "new", "related", "slow"], 0, "nothing found. Push it."),
    ([0, 0, None, 0, 0], ["quick", "new", "related", "slow"], 0, "nothing found in what ran"),
    ([0, 0, 0, None, 0], ["quick", "new", "related", "slow"], 0, "nothing found in what ran"),
    ([0, 0, 1, 0], ["quick", "new", "related"], 1, "not ready to push"),
    ([0, 0, 0, 1], ["quick", "new", "related"], 1, "not ready to push"),
    ([0, 0, -9, 0], ["quick", "new", "related"], 137, "not ready to push"),
    ([0, 5, 5, 5, 5], ["quick", "new", "related", "slow"], 0, "nothing found. Push it."),
], ids=["all-hold", "new-cut-off", "related-cut-off", "new-fails", "related-fails", "new-killed", "nothing-selected"])
def test_push_runs_a_branchs_own_tests_before_the_related_ones(tl, tmp_path, monkeypatch, capsys, codes, order, result, last):
    now, ran, limits, commands = [0.0], [], [], []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        ran.append([word[len("tests/test_"):-len(".py")] for word in cmd if word.startswith("tests/test_")])
        limits.append(limit)
        commands.append(cmd)
        now[0] += 15
        if codes[len(ran) - 1] is None:
            raise subprocess.TimeoutExpired(cmd, limit)
        return subprocess.CompletedProcess(cmd, codes[len(ran) - 1])

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (
        ["tests/test_quick.py"], ["tests/test_new.py"], ["tests/test_slow.py"],
        {"tests/test_related.py": 5}, 2))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == result
    assert ran[1:] == [[name] for name in order]
    assert "-x" in commands[2] and "-x" not in commands[1] + commands[3]
    assert limits[2] == pytest.approx((tl.PUSH_LIMIT - 30) * tl.NEW_SHARE)  # it leaves time to the ones after it
    out = capsys.readouterr().out
    assert last in out.splitlines()[-1]
    assert "2 other test file(s) that name a changed file were not run" in out
    assert ("New and NOT finished. Run them: python3 bin/test-local.py tests/test_new.py" in out) is (codes[2] not in (0, 5))
    assert ("  NOT finished. Run them: python3 bin/test-local.py tests/test_related.py" in out) is (codes[3] is None)


@pytest.mark.parametrize("pins_take, new, related, ran_after_pins, limit, says", [
    (100, [], {"tests/test_a.py": 1}, [], None, "1 more quick one(s) were NOT run"),
    (60, [], {"tests/test_a.py": 1, "tests/test_b.py": 70}, [["tests/test_a.py"]], None, "NOT run, for want of time or disk. Run them: python3 bin/test-local.py tests/test_b.py"),
    (100, ["tests/test_new.py"], {"tests/test_a.py": 1}, [], None, "New and NOT finished. Run them: python3 bin/test-local.py tests/test_new.py"),
    (40, ["tests/test_new.py"], {}, [["tests/test_new.py"]], 1, None),
], ids=["no-time", "time-for-one", "no-time-for-new", "all-the-time-for-new"])
def test_push_never_passes_quick_tests_it_had_no_time_for(tl, tmp_path, monkeypatch, capsys,
                                                          pins_take, new, related, ran_after_pins, limit, says):
    now, ran, limits = [0.0], [], []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" in cmd:
            now[0] += 1 if ran else pins_take
            ran.append([word for word in cmd if word.startswith("tests/test_")])
            limits.append(limit)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=time.sleep))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: ([], new, [], related, 0))
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == 0
    assert ran[1:] == ran_after_pins
    if limit:  # nothing waits for the rest
        assert limits[1] == tl.PUSH_LIMIT - pins_take
    out = capsys.readouterr().out
    assert ("Push it." in out) is (says is None)
    assert says is None or says in out


A, B, NEW = "tests/test_a.py::test_a", "tests/test_b.py::test_b", "tests/test_new_one.py"


@pytest.mark.parametrize("text, pins, quick, unloaded, theirs, result, last", [
    (True, 0, 0, [], [], 0, "nothing found. Push it."),
    (True, [A], 0, [], [], 10, "not ready to push"),
    (True, [A], 0, [], [A], 0, "fails the tests named above too"),
    (True, [A], [B], [], [A], 10, "not ready to push"),
    (True, None, None, [], [], 11, "nothing found in what ran"),
    (True, 0, None, [], [], 11, "nothing found in what ran"),
    (True, 0, 1, [], [], 3, "broke off (exit 1)"),
    (True, [A], 0, [], [f"? {A}"], 11, "not known whether origin/main fails them too"),
    (True, [A], [B], [], [f"? {A}"], 10, "not ready to push"),
    (True, [NEW], 0, [NEW], [f"? {NEW}"], 11, "not known whether origin/main fails them too"),
    (True, 137, 0, [], [], 3, "broke off (exit 137)"),
    (True, 0, 4, [], [], 3, "broke off (exit 4)"),
    (True, 3, [B], [], [], 10, "not ready to push"),
    (True, [NEW], 0, [NEW], [], 10, "not ready to push"),
    (True, [NEW], 0, [NEW], [NEW], 11, "nothing found in what ran"),
    (True, [A, NEW], 0, [NEW], [NEW], 10, "not ready to push"),
    (True, [A, NEW], 0, [NEW], [A, NEW], 11, "nothing found in what ran"),
], ids=["all-hold", "ours", "the-bases", "one-of-each", "no-time", "quick-cut-off", "failed-namelessly", "unknown",
        "unknown-and-ours", "unknown-does-not-load", "killed", "broken",
        "broken-and-ours", "ours-does-not-load", "the-bases-does-not-load", "ours-beside-that", "all-the-bases"])
def test_the_hook_refuses_only_what_this_branch_does_wrong(tl, tmp_path, monkeypatch, capsys,
                                                           text, pins, quick, unloaded, theirs, result, last):
    """PINS and QUICK: the tests that fail there, or how that run of pytest ended. THEIRS: what the
    base branch fails too, with a `?` where it could not be asked."""
    ran, seconds, exported = [], [], []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        ran.append(cmd)
        if len(ran) > 2:
            return subprocess.CompletedProcess(cmd, 0)
        ends = (pins, quick)[len(ran) - 1]
        if len(ran) == 1 and unloaded:
            tl._noter(cwd).with_suffix(".unloaded").write_text("".join(json.dumps([name, "E   ImportError: x"]) + "\n" for name in unloaded))
        if isinstance(ends, list):
            with tl._noter(cwd).with_suffix(".failed").open("a") as notes:
                notes.writelines(f"{node}\n" for node in ends)
            ends = 1
        if ends is None:
            raise subprocess.TimeoutExpired(cmd, limit)
        return subprocess.CompletedProcess(cmd, ends)

    def compare(base, nodes, left):
        seconds.append(left)
        base.unknown += [node for node in nodes if f"? {node}" in theirs]
        return [node for node in nodes if node in theirs]

    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6))
    monkeypatch.setattr(tl, "say_what_the_base_fails", compare)
    monkeypatch.setattr(tl, "not_loading_there_either", compare)
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, branch: branch == "theirs/name" and text)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: (["tests/test_b.py"], [], [], {}, 0))
    monkeypatch.setattr(tl, "_export_commit", lambda ref, dest, _execute: exported.append(ref) or dest.mkdir(parents=True))
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push", "--hook", "--branch", "theirs/name"]) == result
    assert last in capsys.readouterr().out.splitlines()[-1]
    assert exported == ["HEAD"]  # the commit, not this checkout
    assert all(tl.PUSH_LIMIT < left <= tl.HOOK_LIMIT for left in seconds)


def test_the_hook_refuses_at_once_for_a_text_check(tl, monkeypatch, capsys):
    monkeypatch.setattr(tl, "push_text", lambda *_args: False)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: {}["x"])  # a later step that breaks doesn't lose it
    assert tl.main(["--push", "--hook"]) == tl.REFUSED
    assert "not ready to push" in capsys.readouterr().out


@pytest.mark.parametrize("script, breaks", [
    ("raise RuntimeError('its own fault')", True), ("import sys; print('CANNOT CHECK'); sys.exit(2)", True),
    ("import sys; print('content-check: 1 hit(s)'); sys.exit(1)", False),
])
def test_for_the_hook_a_text_check_that_breaks_is_no_finding(tl, branch, script, breaks):
    branch({".github/actions/content-check/content_check.py": script})
    assert tl.content_problems("main")  # by hand, it is shown as a problem
    tl.COMMITTED_ONLY = True
    with pytest.raises(OSError, match="could not do its work") if breaks else contextlib.nullcontext():
        assert tl.content_problems("main") == ["content-check: 1 hit(s)"]


def test_the_hook_looks_at_the_commit_alone(tl, branch):
    branch({"tests/test_a.py": "a = 1\n"})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    branch({"tests/test_a.py": "a = 2\n"})
    _write(tl.REPO, {"tests/test_untracked.py": "a = 1\n"})
    assert tl.changed_files() == ["tests/test_a.py", "tests/test_untracked.py"]
    tl.COMMITTED_ONLY = True
    assert tl.changed_files() == ["tests/test_a.py"]


@pytest.mark.parametrize("rc, quick", [(0, ["tests/test_quick.py"]), (0, []), (1, ["tests/test_quick.py"]),
                                       (None, [])])  # None: cut, and no test file changes or names the change
def test_push_with_little_disk_runs_the_pins_and_says_what_it_left_out(tl, tmp_path, monkeypatch, capsys, rc, quick):
    ran, seconds = [], []

    def run(cmd, cwd, env=None, check=False, limit=None):
        if "pytest" not in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        ran.append(cmd)
        if rc is None:
            raise subprocess.TimeoutExpired(cmd, limit)
        if rc:
            tl._noter(cwd).with_suffix(".failed").write_text("tests/test_pin.py::test_a\n")
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(tl, "say_what_the_base_fails", lambda _base, _failed, left: seconds.append(left) or [])

    changed = ([], [], [], {}, 0) if rc is None else (
        quick, ["tests/test_new.py"], ["tests/test_slow.py"], {"tests/test_related.py": 1}, 2)
    monkeypatch.setenv("CLAUDLOBBY_TEST_TMPDIR", str(tmp_path))
    monkeypatch.setattr(tl.shutil, "disk_usage", lambda _path: SimpleNamespace(free=tl.PUSH_DISK * 10**6 - 10**6))
    monkeypatch.setattr(tl, "push_text", lambda _base, _body, _branch: True)
    monkeypatch.setattr(tl, "quick_test_files", lambda _base: changed)
    monkeypatch.setattr(tl, "export_working_tree", lambda _repo, dest: dest.mkdir(parents=True) or dest)
    monkeypatch.setattr(tl, "_run_whole_group", run)
    monkeypatch.setattr(tl.shutil, "which", lambda _name: "/bin/true")
    monkeypatch.setattr(tl.signal, "signal", lambda *_args: None)
    assert tl.main(["--push"]) == (rc or 0)
    out = capsys.readouterr().out
    assert len(ran) == 1 and "pin" in ran[0]
    assert seconds == [0] * (rc or 0)  # no time: a second tree would take disk too
    assert "MB of disk is free" in out
    if rc is None:  # nothing is left to name, and the check still did not get through
        assert "Push it." not in out and out.splitlines()[-1].endswith("The tests named above did not all run.")
        monkeypatch.setattr(tl, "_export_commit", lambda _ref, dest, _execute: dest.mkdir(parents=True))
        assert tl.main(["--push", "--hook"]) == tl.UNFINISHED
        return
    assert f"Changed and NOT run. Run them: python3 bin/test-local.py {' '.join([*quick, 'tests/test_new.py'])}\n" in out
    assert "1 more quick one(s) were NOT run, for want of time or disk. Run them: python3 bin/test-local.py tests/test_related.py\n" in out
    assert "2 other test file(s) that name a changed file were not run" in out
    assert "NOT finished. Run them: python3 bin/test-local.py tests/test_slow.py" in out and "Push it." not in out


def test_the_reason_a_file_does_not_load_names_no_tree(tl, tmp_path):
    notes = tl._noter(tmp_path / "export").with_suffix(".unloaded")
    notes.parent.mkdir(parents=True)
    notes.write_text(json.dumps(["tests/test_a.py", f"E   ImportError: no <X at 0x10b> from ({tmp_path}/export/tests/b.py)"]) + "\n")
    assert tl.unloaded(tmp_path / "export") == {"tests/test_a.py": "E   ImportError: no <X at > from (tests/b.py)"}


@pytest.mark.parametrize("ours, theirs, same", [
    ({"test_v.py": "import helper\ndef test_a(: ...\n", "helper.py": "x = 1\n"},
     {"test_v.py": "import helper\ndef test_a(): ...\n", "helper.py": "def x(: ...\n"}, False),  # both end in "SyntaxError: ..."
    ({"test_v.py": "raise ValueError('first line\\nand more')\n"}, {"test_v.py": "raise ValueError('first line\\nand more')\n"}, True),
    ({"test_v.py": "raise ValueError(object())\n"}, {"test_v.py": "raise ValueError(object())\n"}, True),
], ids=["another-file-at-fault", "two-lines", "an-address"])
def test_two_load_errors_are_the_same_only_if_all_pytest_said_is(tl, tmp_path, ours, theirs, same):
    """Real pytest on both trees, as --push asks it."""
    def execute(cmd, cwd, env, limit, **options):
        return subprocess.run([sys.executable, *cmd[1:]], cwd=cwd, timeout=60, **options,
                              env=constructed_env(PYTHONPATH=tl._noter(cwd).parent))

    base = tl.Base("main", None, tmp_path, {"PATH": ""}, execute, None)
    base.made = True
    _write(tmp_path / "export", {**ours, "pytest.ini": "[pytest]\n"})
    _write(tmp_path / "base", {**theirs, "pytest.ini": "[pytest]\n"})
    tl.run_tests(tmp_path / "export", ["-q", "--continue-on-collection-errors"], 60, execute, None)
    base.pytest(["--collect-only", "test_v.py"], 60, stdout=subprocess.DEVNULL)
    assert (tl.unloaded(tmp_path / "export") == tl.unloaded(tmp_path / "base")) is same
    assert tl.unloaded(tmp_path / "export")


def test_a_base_tree_that_cannot_be_made_is_tried_once(tl, tmp_path):
    asked = []

    def execute(cmd, **_options):
        asked.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)

    base = tl.Base("main", "uv", tmp_path, {"PATH": ""}, execute, None)
    assert base.pytest([], 60) is base.pytest([], 60) is None
    assert len(asked) == 1


def test_a_test_with_no_known_time_counts_as_long_as_the_others_in_its_file(tl, branch, monkeypatch):
    monkeypatch.setattr(tl, "PUSH_SECONDS", 10)
    branch({"tests/test_grown.py": "def test_a(): ...\ndef test_b(): ...\ndef test_c(): ...\n",
            "tests/test_one_more.py": "def test_a(): ...\ndef test_b(): ...\n",
            ".test_durations": json.dumps({"tests/test_grown.py::test_a[1]": 2, "tests/test_grown.py::test_a[2]": 2,
                                           "tests/test_one_more.py::test_a": 1})})
    assert tl.quick_test_files("main") == (["tests/test_one_more.py"], [], ["tests/test_grown.py"], {}, 0)


def test_a_test_is_looked_for_on_the_base_by_its_own_name(tl, branch):
    branch({"tests/test_old.py": "class TestB:\n    def test_a(self): ...\n"})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    has = [node for node in ("", "::TestB", "::TestB::test_a", "::TestB::test_a[tests/x.py::TestC::test_d -q]", "::test_ab", "::TestC")
           if tl._on_the_base("origin/main", f"tests/test_old.py{node}")]
    assert has == ["", "::TestB", "::TestB::test_a", "::TestB::test_a[tests/x.py::TestC::test_d -q]"]


def test_a_failure_is_known_even_if_its_run_is_stopped(tl, tmp_path):
    """Real pytest, two workers: one test fails, the others outlast the limit. Pytest's own summary never comes."""
    _write(tmp_path, {"test_it.py": "import time\ndef test_bad(): assert 0\ndef test_b(): time.sleep(600)\ndef test_c(): time.sleep(600)\n",
                      "test_unread.py": "import no_such_module\n",
                      "test_wrong.py": "import pytest\n@pytest.mark.parametrize('a', [1])\ndef test_x(): ...\n", "pytest.ini": "[pytest]\n"})
    here = tl._noter(tmp_path).parent

    def execute(cmd, cwd, env, limit):
        with subprocess.Popen([sys.executable, *cmd[1:]], cwd=cwd, env=env, start_new_session=True) as child:
            deadline = time.monotonic() + 60
            while len(tl.failed_tests(cwd)) < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
            still_going = child.poll() is None
            os.killpg(child.pid, signal.SIGKILL)
        assert still_going
        raise subprocess.TimeoutExpired(cmd, limit)

    env = constructed_env(PYTHONPATH=here)
    assert tl.run_tests(tmp_path, ["-q", "-n", "2", "--continue-on-collection-errors"], 60, execute, env) is None
    assert tl.failed_tests(tmp_path) == ["test_it.py::test_bad", "test_unread.py", "test_wrong.py"]
    assert tl._noter(tmp_path).with_suffix(".ran").exists()  # one test is known to have run to its end
    assert {name: tl._in_a_line(said) for name, said in tl.unloaded(tmp_path).items()} == {
        "test_unread.py": "ModuleNotFoundError: No module named 'no_such_module'",
        "test_wrong.py": "In test_wrong.py::test_x: function uses no argument 'a'"}


def test_push_says_what_no_check_here_covers(tl, branch, capsys):
    branch({"changelog.d/fix-a.md": GOOD_NOTE, "tests/conftest.py": "x = 1\n", "CLAUDE.md": "x\n",
            "tests/test_live.py": "import pytest\npytestmark = pytest.mark.harness\ndef test_a(): ...\n"})
    assert tl.push_text("main", None) is True
    out = capsys.readouterr().out
    assert "none was looked up: CLAUDE.md, tests/conftest.py" in out
    assert "tests/test_live.py holds harness or quarantine tests" in out
    assert "commits this branch lacks" not in out


def test_push_says_when_the_base_has_moved_on(tl, branch, capsys):
    branch({"changelog.d/fix-a.md": GOOD_NOTE})
    _git(tl.REPO, "checkout", "-q", "main")
    branch({"claudlobby/thing.py": "a = 5\n"})
    _git(tl.REPO, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tl.REPO, "checkout", "-q", "fix/a")
    tl.push_text("main", None)
    assert "origin/main has commits this branch lacks" in capsys.readouterr().out


def test_push_does_not_pass_without_what_it_needs(tl, branch, capsys):
    branch({"changelog.d/fix-a.md": GOOD_NOTE})
    assert tl.main(["--push", "--base", "nowhere"]) == 3
    assert "git fetch origin nowhere:" in capsys.readouterr().err
    assert tl.main(["--push"]) == 3  # no .test_durations
    _git(tl.REPO, "checkout", "-q", "--detach")
    assert tl.push_text("main", None) is False
    assert "on no branch" in capsys.readouterr().out


def test_a_step_with_a_limit_is_stopped_at_it(tl):
    with pytest.raises(subprocess.TimeoutExpired):
        tl._run_whole_group(["sleep", "60"], limit=0.2)


@pytest.mark.parametrize("stop", ["INT", "TERM"])
def test_a_stopped_pins_run_leaves_no_files_and_no_process(tmp_path, stop):
    """Stops the command while a setup step's own child is still writing files. `uv` is a
    stand-in, so nothing is installed; it writes for longer than this test waits, then ends."""
    stand_in = tmp_path / "bin/uv"
    stand_in.parent.mkdir()
    stand_in.write_text(
        "#!/bin/bash\n"
        '( i=0; while [ $i -lt 9000 ]; do i=$((i+1)); mkdir -p "$TMPDIR/build"; : > "$TMPDIR/build/$i"; sleep 0.01; done ) &\n'
        "wait\n", encoding="utf-8")
    stand_in.chmod(0o755)
    roots, outside = tmp_path / "roots", tmp_path / "outside"
    roots.mkdir()
    outside.mkdir()
    env = constructed_env(PATH=f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}", CLAUDLOBBY_TEST_TMPDIR=roots,
                          TMPDIR=outside)
    process = subprocess.Popen([sys.executable, REPO / "bin/test-local.py", "--pins"], env=env, cwd=REPO,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               # Started in the background, this run may ignore Ctrl-C and pass that on.
                               preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    try:
        deadline = time.monotonic() + 60
        while not list(roots.glob("tl-*/scratch/tmp/build/*")):
            assert process.poll() is None, process.communicate()[0]
            assert time.monotonic() < deadline, "no setup step wrote into the run's own directory"
            time.sleep(0.05)
        process.send_signal(getattr(signal, f"SIG{stop}"))
        output, _ = process.communicate(timeout=60)  # ends only when every process holding its output has
    finally:
        process.kill()
    assert process.returncode != 0, output
    assert list(roots.iterdir()) == [] and list(outside.iterdir()) == [], output


def test_a_stopped_step_is_over_only_when_all_it_started_has_ended(tl, tmp_path, monkeypatch):
    """Here the first signal misses what the step started, and what it started lives on for half
    a second of further ones. It holds the pipe's other end, so the pipe ends when it does."""
    started, first = tmp_path / "started", []
    kill, wait = os.killpg, subprocess.Popen.wait

    def slow_kill(group, number):
        if number != signal.SIGKILL:
            kill(group, number)
        elif not first:
            first.append((group, time.monotonic()))
            os.kill(group, number)
        elif time.monotonic() > first[0][1] + 0.5:
            kill(group, number)

    def stopped(child, timeout=None):
        monkeypatch.setattr(subprocess.Popen, "wait", wait)
        deadline = time.monotonic() + 60
        while not started.exists():
            assert time.monotonic() < deadline, "the step did not start"
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(tl.os, "killpg", slow_kill)
    monkeypatch.setattr(subprocess.Popen, "wait", stopped)
    ours, theirs = os.pipe()
    try:
        with pytest.raises(KeyboardInterrupt):
            tl._run_whole_group(["bash", "-c", 'sleep 60 & : > "$1"; wait', "_", str(started)], stdout=theirs)
        os.close(theirs)
        assert select.select([ours], [], [], 0)[0], "what the step started still runs"
    finally:
        os.close(ours)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            kill(first[0][0], signal.SIGKILL)


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_failed_pin_names_its_list_and_steps_and_still_fails(workers):
    # Not named test_*, so a scan for pinned tests running beside this one never reads it.
    with tempfile.TemporaryDirectory(prefix="pin-", dir=REPO / "tests") as directory:
        probe = Path(directory) / "probe_pin.py"
        probe.write_text(
            "import pytest\n\n\n"
            '@pytest.mark.pin("the probe list", steps="the probe steps")\n'
            "def test_changed():\n    assert [1] == [2]\n\n\n"
            '@pytest.mark.pin("a list that holds", steps="nowhere")\n'
            "def test_holds():\n    pass\n", encoding="utf-8")
        result = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", workers, str(probe)],
                                cwd=REPO, env=constructed_env(PYTHONPATH=REPO), capture_output=True, text=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "1 failed, 1 passed" in output, output
    assert "the probe list. If the change is meant, refresh it: the probe steps." in output
    assert "a list that holds" not in output
