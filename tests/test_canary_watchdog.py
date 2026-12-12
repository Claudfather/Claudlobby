"""Fault control and the lifetime of a single canary watchdog sweep."""
import os
from pathlib import Path
import secrets
import subprocess
import sys

import pytest

from claudlobby import canary


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    base = tmp_path.resolve() / "private"
    base.mkdir(mode=0o700)
    monkeypatch.setattr(canary.Canary, "base", property(lambda _: base))
    instance = canary.Canary(secrets.token_hex(10))
    instance.mark()
    return instance


@pytest.mark.parametrize("action", ["crash", "tick"])
def test_no_exercise_without_publication(fixture, action, monkeypatch):
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(canary.CanaryError, match="publication"):
        canary.exercise(fixture.id, action)


def test_crash_requires_a_live_reader_on_the_private_fifo(fixture):
    path = fixture.base / "worker-exit"
    path.write_text("untouched")
    with pytest.raises(canary.CanaryError, match="control"):
        canary._crash_worker(fixture)
    assert path.read_text() == "untouched"
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(OSError):
        canary._crash_worker(fixture)
    reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        canary._crash_worker(fixture)
        assert os.read(reader, 2) == b"x"
    finally:
        os.close(reader)


def test_interrupted_controller_cannot_release_a_live_sweeps_lease(fixture):
    # The process inherits the open file description. Even after the
    # controller closes its copy, down must refuse until that last copy closes.
    with fixture.locked() as lock:
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            pass_fds=(lock,), stdin=subprocess.PIPE, start_new_session=True)
    try:
        with pytest.raises(BlockingIOError):
            with fixture.locked():
                pytest.fail("acquired during a sweep")
    finally:
        child.communicate(timeout=10)
    with fixture.locked():
        assert child.returncode == 0


def test_sweep_rejects_a_foreign_launcher_before_execution(fixture, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("executed"))
    row = dict(fleet="canary", phase="producers", enroll=True,
               admission=dict(mode="oneshot", unit=fixture.prefix + ".keepalive",
                              argv=[str(Path(sys.executable))]))
    with fixture.locked() as lock, pytest.raises(canary.CanaryError, match="unbound"):
        canary._sweep(fixture, row, lock)
