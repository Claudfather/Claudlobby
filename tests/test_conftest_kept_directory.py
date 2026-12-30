"""Pins for the session directory the suite keeps when a test fails (#3102).

Each pytest session gets a short ct-* directory for its HOME, XDG directories and
TMPDIR (tests/conftest.py, _isolate_plane_session). A session with a failed test
keeps that directory to be read, so the run has to say where it is, whichever
test ran last: the fixture's teardown runs inside the last test's, whose captured
output pytest shows only when that test failed. Each case runs one small child
pytest through the real conftest, with CLAUDLOBBY_TEST_TMPDIR under this test's
own tmp_path, so the child's directory lands where this test can find and remove
it. A kept directory is marked, and each new session keeps the newest three marked
directories and removes unmarked ones that have been idle for six hours.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from tests.conftest import _KEPT_ROOTS, _sweep_session_roots, constructed_env

REPO = Path(__file__).resolve().parents[1]
NAMED = re.compile(r"^retained failed-test files: (.*)$", re.MULTILINE)
# What the conftest's _isolate_home makes in a session directory.
SESSION_DIRECTORIES = {"home", "config", "cache", "state", "data", "tmp"}

PASSES = "def test_passes():\n    pass\n"
FAILS = "def test_fails():\n    assert False\n"
PASSES_LAST = "def test_passes_last():\n    pass\n"
FAILS_LAST = "def test_fails_last():\n    assert False\n"


def _child_session(tmp_path, *tests, flags=(), **variables):
    """Run the tests, in this order, in one child pytest through the real conftest."""
    roots = tmp_path / "roots"
    roots.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kept-directory-", dir=REPO / "tests") as directory:
        probe = Path(directory) / "test_probe.py"
        probe.write_text("\n\n".join(tests))
        env = constructed_env(HOME=tmp_path / "home", PYTHONPATH=REPO,
                              CLAUDLOBBY_TEST_TMPDIR=roots, **variables)
        result = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                                 *flags, str(probe)],
                                cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    return result, roots


def _assert_names_its_kept_directory(result, roots):
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    named = NAMED.findall(output)
    assert len(named) == 1, output
    kept = Path(named[0])
    assert [path.resolve() for path in roots.iterdir()] == [kept], output
    assert kept.name.startswith("ct-") and kept.is_dir()
    assert SESSION_DIRECTORIES <= {path.name for path in kept.iterdir()}
    assert (kept / ".retained").is_file()
    shutil.rmtree(kept)


def _fake_root(parent, name, *, marked_at=None, changed_at):
    """A session root as an earlier session left it."""
    root = parent / name
    (root / "home").mkdir(parents=True)
    if marked_at is not None:
        marker = root / ".retained"
        marker.touch()
        os.utime(marker, (marked_at, marked_at))
    # Last: making the children moved the root's mtime.
    os.utime(root, (changed_at, changed_at))
    return root


@pytest.mark.parametrize("flags", [(), ("-v",), ("-q",)], ids=["default", "verbose", "quiet"])
def test_a_failed_session_names_its_kept_directory_when_its_last_test_passed(flags, tmp_path):
    result, roots = _child_session(tmp_path, FAILS, PASSES_LAST, flags=flags)
    _assert_names_its_kept_directory(result, roots)


def test_a_failed_session_names_its_kept_directory_when_its_last_test_failed(tmp_path):
    result, roots = _child_session(tmp_path, PASSES, FAILS_LAST)
    _assert_names_its_kept_directory(result, roots)


def test_a_passing_session_keeps_nothing_and_names_nothing(tmp_path):
    result, roots = _child_session(tmp_path, PASSES, PASSES_LAST)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "retained failed-test files" not in output
    assert not list(roots.iterdir()), output


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes from a read-only directory")
@pytest.mark.parametrize("flags", [("-n", "0"), ("-n", "4")], ids=["one process", "four workers"])
def test_files_that_cannot_be_deleted_fail_the_session_in_any_worker(flags, tmp_path):
    """CI's `pytest` job keeps this check (CLAUDLOBBY_TEST_DISPOSABLE_HOST is 0
    there) and runs four workers: each has a session directory of its own, and one
    that cannot be deleted must still fail the run though every test passed."""
    leaves = (
        "import os, pathlib\n\n\n"
        "def test_leaves_a_locked_directory():\n"
        "    locked = pathlib.Path(os.environ['TMPDIR'], 'locked')\n"
        "    locked.mkdir()\n"
        "    (locked / 'file').touch()\n"
        "    locked.chmod(0o500)\n"
    )
    others = [f"def test_passes_{number}():\n    pass\n" for number in range(7)]
    try:
        result, _ = _child_session(tmp_path, leaves, *others, flags=flags,
                                   CLAUDLOBBY_TEST_DISPOSABLE_HOST="0")
    finally:
        for locked in (tmp_path / "roots").rglob("locked"):
            locked.chmod(0o700)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "8 passed, 1 error" in output and "PermissionError" in output


def test_a_passing_session_on_a_disposable_host_leaves_its_files_and_names_nothing(tmp_path):
    result, roots = _child_session(tmp_path, PASSES, CLAUDLOBBY_TEST_DISPOSABLE_HOST="1")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "retained failed-test files" not in output
    left, = roots.iterdir()
    # Unmarked, so a later session on this host would sweep it once idle.
    assert SESSION_DIRECTORIES <= {path.name for path in left.iterdir()}
    assert not (left / ".retained").exists()


def test_a_failed_session_on_a_disposable_host_still_names_its_kept_directory(tmp_path):
    result, roots = _child_session(tmp_path, FAILS, PASSES_LAST, CLAUDLOBBY_TEST_DISPOSABLE_HOST="1")
    _assert_names_its_kept_directory(result, roots)


HOUR = 60 * 60


def test_a_new_session_keeps_the_newest_failed_roots(tmp_path):
    now = time.time()
    marked = [_fake_root(tmp_path, f"ct-failed{age}", marked_at=now - age * HOUR,
                         changed_at=now - age * HOUR) for age in range(1, 6)]
    own = _fake_root(tmp_path, "ct-own", changed_at=now)
    _sweep_session_roots(tmp_path, own, now)
    assert sorted(tmp_path.iterdir()) == sorted([*marked[:_KEPT_ROOTS - 1], own])


def test_a_new_session_removes_only_idle_unmarked_roots(tmp_path, tmp_path_factory):
    now = time.time()
    idle = _fake_root(tmp_path, "ct-idle", changed_at=now - 7 * HOUR)
    running = _fake_root(tmp_path, "ct-running", changed_at=now - HOUR)
    (tmp_path / "ct-notes").mkdir()
    os.utime(tmp_path / "ct-notes", (now - 7 * HOUR, now - 7 * HOUR))
    (tmp_path / "ct-file").write_text("")
    target = _fake_root(tmp_path_factory.mktemp("outside"), "ct-target", changed_at=now - 7 * HOUR)
    (tmp_path / "ct-link").symlink_to(target)
    own = _fake_root(tmp_path, "ct-own", changed_at=now - 7 * HOUR)
    _sweep_session_roots(tmp_path, own, now)
    assert not idle.exists()
    assert running.is_dir() and own.is_dir() and (tmp_path / "ct-notes").is_dir()
    assert (tmp_path / "ct-file").is_file()
    assert (tmp_path / "ct-link").is_symlink() and (target / "home").is_dir()


def test_a_root_that_vanishes_while_it_is_swept_fails_nothing(tmp_path, monkeypatch):
    """As on a Mac on 2026-12-23, where it failed the setup of all 465 tests of a worker."""
    now, remove, asked = time.time(), shutil.rmtree, []
    for name in ("ct-one", "ct-two"):
        _fake_root(tmp_path, name, changed_at=now - 7 * HOUR)
    own = _fake_root(tmp_path, "ct-own", changed_at=now)

    def vanishes(root, **options):
        asked.append(root)
        remove(root, **options)
        if len(asked) == 1:
            raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(shutil, "rmtree", vanishes)
    _sweep_session_roots(tmp_path, own, now)
    assert len(asked) == 2 and list(tmp_path.iterdir()) == [own]


def test_a_child_session_sweeps_the_root_it_starts_in(tmp_path):
    roots = tmp_path / "roots"
    roots.mkdir()
    now = time.time()
    stale = _fake_root(roots, "ct-stale", changed_at=now - 7 * HOUR)
    marked = [_fake_root(roots, f"ct-failed{age}", marked_at=now - age * HOUR,
                         changed_at=now - age * HOUR) for age in range(1, 4)]
    result, roots = _child_session(tmp_path, PASSES, PASSES_LAST)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert not stale.exists()
    assert sorted(roots.iterdir()) == marked[:2], output
