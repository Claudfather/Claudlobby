"""fleet-pulse pages a bot a usage limit still holds after its reset (#996).

keepalive's LIMIT verdict writes data/.limit (first seen, reset epoch, screen;
then the limit's name and its printed reset), re-stamped every tick. Held is
expected until the reset, so that pages nobody; still held after the reset and
keepalive's resume window, with no tool call since, is the outage #996 lost
hours to, which read as idle. It pages usage_limit_held in place of
activity_stuck. Drives the REAL sweep (one stub: tg-post.sh) against a
throwaway plane, as tests/test_fleet_pulse_events_plane.py does.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager

import pytest

from tests.test_fleet_pulse_events_plane import (
    LIB,
    _pulse,
    _pulse_lib,
    _two_dead_bots,
    needs_tmux,
)
from tests.plane_fixtures import ro


def _held(bot_dir, *, first: int, reset: int | str, text: str, tool_call: int):
    (bot_dir / "data" / ".limit").write_text(
        f"{first} {reset} limit -\nsession limit\n{text}\n"
    )
    marker = bot_dir / "data" / ".last-tool-call"
    marker.touch()
    os.utime(marker, (tool_call, tool_call))
    # keepalive is still watching the bot (#2862: activity_stuck judges only a
    # watched bot)
    (bot_dir / "data" / ".observed").touch()


def _events(root, event):
    with ro(root) as conn:
        return [
            (alias, json.loads(detail))
            for alias, detail in conn.execute(
                "SELECT subject_alias, detail FROM events WHERE event = ? ORDER BY ingest_seq",
                (event,),
            ).fetchall()
        ]


@needs_tmux
def test_a_bot_held_past_its_reset_pages_usage_limit_held_not_activity_stuck(
    tmp_path, *, scratch_plane_env
):
    root, paths = _two_dead_bots(tmp_path)
    now = int(time.time())
    # w1: the limit reset 20 minutes ago and the bot never resumed.
    _held(
        paths.runtime_bots / "w1",
        first=now - 3600,
        reset=now - 1200,
        text="10:50pm (America/New_York)",
        tool_call=now - 7200,
    )
    # w2: held, but its reset is an hour away: expected, so nothing pages.
    _held(
        paths.runtime_bots / "w2",
        first=now - 60,
        reset=now + 3600,
        text="11:59pm (America/New_York)",
        tool_call=now - 7200,
    )
    libdir = _pulse_lib(tmp_path, tmp_path / "pages")
    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 30
    held = []
    while time.monotonic() < deadline and not held:
        held = _events(root, "usage_limit_held")
        time.sleep(0.25)
    assert [alias.rsplit("/", 1)[-1] for alias, _d in held] == ["w1"], held
    data = held[0][1]["data"]
    assert (
        data["reset_epoch"] == now - 1200
        and data["reset"] == "10:50pm (America/New_York)"
    )
    assert data["limit"] == "session limit" and data["resume"] == "off"
    [since] = (root / "state/pulse").glob("*w1.limit_alerted.since")
    assert since.read_text() == f"{now - 3600}|0\n"  # the limit's own start (#1089)
    # Both bots have gone two hours without a tool call, past the 1800 s
    # threshold: without the limit both would read activity_stuck.
    assert [a for a, _d in _events(root, "activity_stuck")] == []


@needs_tmux
@pytest.mark.parametrize(
    "value,reset_ago,w1_pages", [("01750", 1100, False), ("090", 170, True)]
)
@pytest.mark.parametrize(
    "key,other",
    [
        ("KEEPALIVE_LIMIT_RESUME_GRACE_S", "OBSERVABILITY_USAGE_LIMIT_SLACK_S"),
        ("OBSERVABILITY_USAGE_LIMIT_SLACK_S", "KEEPALIVE_LIMIT_RESUME_GRACE_S"),
    ],
    ids=["grace", "slack"],
)
def test_a_leading_zero_in_a_wait_after_the_reset_is_read_in_base_10(
    tmp_path, key, other, value, reset_ago, w1_pages, *, scratch_plane_env
):
    """With the other wait at 0, w1 is due 60 s plus this one after the reset. w2 is long
    past due and is judged after w1, so its page shows the sweep got there."""
    root, paths = _two_dead_bots(tmp_path)
    now = int(time.time())
    w1 = paths.runtime_bots / "w1"
    with (w1 / "bot.conf").open("a") as conf:
        conf.write(f"{key}={value}\n{other}=0\n")
    for bot, ago in ((w1, reset_ago), (paths.runtime_bots / "w2", 1200)):
        _held(
            bot,
            first=now - 3600,
            reset=now - ago,
            text="10:50pm (America/New_York)",
            tool_call=now - 7200,
        )
    libdir = _pulse_lib(tmp_path, tmp_path / "pages")
    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 30
    paged = []
    while time.monotonic() < deadline and "w2" not in paged:
        paged = [
            alias.rsplit("/", 1)[-1] for alias, _d in _events(root, "usage_limit_held")
        ]
        time.sleep(0.25)
    assert paged == (["w1", "w2"] if w1_pages else ["w2"])


@needs_tmux
@pytest.mark.parametrize(
    "value,held_for,w1_pages", [("01750", 1100, False), ("090", 100, True)]
)
def test_a_leading_zero_in_the_stuck_threshold_is_read_in_base_10_for_a_limit_with_no_reset(
    tmp_path, value, held_for, w1_pages, *, scratch_plane_env
):
    """With no readable reset, w1 is due this long after the limit was first seen. w2 is long
    past its reset and is judged after w1, so its page shows the sweep got there."""
    root, paths = _two_dead_bots(tmp_path)
    now = int(time.time())
    w1 = paths.runtime_bots / "w1"
    with (w1 / "bot.conf").open("a") as conf:
        conf.write(f"OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD={value}\n")
    _held(w1, first=now - held_for, reset="-", text="-", tool_call=now - 7200)
    _held(
        paths.runtime_bots / "w2",
        first=now - 3600,
        reset=now - 1200,
        text="10:50pm (America/New_York)",
        tool_call=now - 7200,
    )
    libdir = _pulse_lib(tmp_path, tmp_path / "pages")
    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 30
    paged = []
    while time.monotonic() < deadline and "w2" not in paged:
        paged = [
            alias.rsplit("/", 1)[-1] for alias, _d in _events(root, "usage_limit_held")
        ]
        time.sleep(0.25)
    assert paged == (["w1", "w2"] if w1_pages else ["w2"])


@needs_tmux
def test_a_stale_limit_marker_is_not_a_limit(tmp_path, *, scratch_plane_env):
    """keepalive stopped re-stamping it (the bot left LIMIT): activity_stuck's
    rules apply again, and nothing pages usage_limit_held."""
    root, paths = _two_dead_bots(tmp_path)
    now = int(time.time())
    w1 = paths.runtime_bots / "w1"
    _held(
        w1,
        first=now - 3600,
        reset=now - 1200,
        text="10:50pm (America/New_York)",
        tool_call=now - 7200,
    )
    os.utime(w1 / "data" / ".limit", (now - 900, now - 900))
    libdir = _pulse_lib(tmp_path, tmp_path / "pages")
    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 30
    stuck = []
    while time.monotonic() < deadline and not stuck:
        stuck = _events(root, "activity_stuck")
        time.sleep(0.25)
    assert "w1" in [a.rsplit("/", 1)[-1] for a, _d in stuck]
    assert _events(root, "usage_limit_held") == []


@contextmanager
def _readers(pipe):
    """Makes *pipe* a named pipe. The list gets an entry each time somebody opens it to read."""
    pipe.unlink(missing_ok=True)
    os.mkfifo(pipe)
    seen, over = [], threading.Event()

    def watch():
        while not over.wait(0.05):
            try:
                os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:  # nobody has it open
                continue
            seen.append(pipe.name)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        yield seen
    finally:
        over.set()
        watcher.join()


@needs_tmux
@pytest.mark.parametrize(
    "name,resume",
    [
        (".limit", {"w2": "tried"}),
        (".limit-resumed", {"w1": "armed", "w2": "tried"}),
    ],
)
def test_the_records_of_a_usage_limit_are_opened_only_as_plain_files(
    tmp_path, name, resume, *, scratch_plane_env
):
    """Both bots are past due, and keepalive resumed each of them once for this reset. Without
    a plain record of the limit w1 is no held bot; without one of the resume it reads as not
    resumed yet. w2 is judged after w1, so its page shows the sweep got there."""
    root, paths = _two_dead_bots(tmp_path)
    now = int(time.time())
    for bot in (paths.runtime_bots / "w1", paths.runtime_bots / "w2"):
        with (bot / "bot.conf").open("a") as conf:
            conf.write("KEEPALIVE_LIMIT_RESUME_ENABLED=1\n")
        _held(
            bot,
            first=now - 3600,
            reset=now - 1200,
            text="10:50pm (America/New_York)",
            tool_call=now - 7200,
        )
        (bot / "data" / ".limit-resumed").write_text(f"{now - 1200} {now - 1000} prompt\n")
    libdir = _pulse_lib(tmp_path, tmp_path / "pages")
    with _readers(paths.runtime_bots / "w1" / "data" / name) as opened:
        r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 30
    held = {}
    while time.monotonic() < deadline and "w2" not in held:
        held = {
            alias.rsplit("/", 1)[-1]: detail["data"]["resume"]
            for alias, detail in _events(root, "usage_limit_held")
        }
        time.sleep(0.25)
    assert held == resume
    assert opened == []


def test_a_limit_that_is_no_plain_file_is_no_hold(tmp_path):
    now = int(time.time())
    limit = tmp_path / "data" / ".limit"
    limit.parent.mkdir()
    (tmp_path / "bot.conf").touch()

    def limited():
        return subprocess.run(
            ["bash", "-c", '. "$1"; bot_is_usage_limited "$2"', "_", str(LIB / "lib-common.sh"), str(tmp_path)],
            capture_output=True, text=True, timeout=30,
        ).returncode

    limit.write_text(f"{now - 60} {now + 3600} limit -\n")
    assert limited() == 0, "the same record in a plain file is a hold"
    with _readers(limit) as opened:
        assert limited() == 1
    assert opened == []
