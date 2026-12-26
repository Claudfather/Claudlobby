"""A turn that ends on an error is recorded by its name, and the manager is told once (#3126).

Claude Code ends such a turn with a StopFailure hook whose payload names the error. The bot
then sits idle in the middle of its task. turn-marker.sh writes the name into
data/.turn-ended, usage-limit-hook.sh records turn_failed on the plane, last_turn
(claudlobby/turn_marks.py) reads the mark, and fleet-pulse tells the manager. Every case
drives the real hooks with JSON on stdin; the sweeps are the real fleet-pulse.sh over the
two bots of tests/test_fleet_pulse_manager_page.py.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time

import pytest

from claudlobby import turn_marks
from claudlobby.plane.db import connect, db_path
from tests.conftest import replay_staged
from tests.plane_fixtures import _stdlib_readers
from tests.test_fleet_pulse_manager_page import Fleet, about, pytestmark as needs_tmux
from tests.test_plane_keepalive_door import LIB, _rig

HOUR = 3600


def _hook(script, bot, event, env=None, **fields):
    r = subprocess.run(["bash", str(script)], input=json.dumps({"hook_event_name": event, **fields}),
                       env={"PATH": "/usr/bin:/bin", **(env or {}), "BOT_DIR": str(bot)},
                       capture_output=True, text=True, timeout=60)
    assert (r.returncode, r.stdout) == (0, ""), r.stderr


@pytest.mark.parametrize("fields, name", [
    ({"error": "server_error", "last_assistant_message": 'it printed "error": "rate_limit"'}, "server_error"),
    ({"error": "max_output_tokens"}, "max_output_tokens"),
    ({"error": "two words"}, "unknown"),
    ({"last_assistant_message": 'it printed "error": "rate_limit"'}, "unknown"),
], ids=["named", "another", "unreadable", "none"])
def test_a_failed_turns_mark_names_the_error(tmp_path, fields, name):
    (tmp_path / "data").mkdir()
    _hook(LIB / "turn-marker.sh", tmp_path, "StopFailure", **fields)
    assert (tmp_path / "data/.turn-ended").read_text() == f"StopFailure {name}\n"


def test_the_plane_has_one_row_with_the_errors_name(tmp_path, scratch_plane_env):
    """A usage limit keeps its own row, and a refused sign-in and a normal end leave none."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    (libdir / "usage-limit-hook.sh").symlink_to(LIB / "usage-limit-hook.sh")
    env = {**env, "BOT_ID": "b1", "FLEET_NAME": "kfleet"}
    for event, fields in (("StopFailure", {"error": "server_error"}), ("StopFailure", {}),
                          ("StopFailure", {"error": "authentication_failed"}), ("Stop", {}),
                          ("StopFailure", {"error": "rate_limit", "last_assistant_message": "the limit"})):
        _hook(libdir / "usage-limit-hook.sh", bot, event, env, **fields)
    want = [("turn_failed", {"error": "server_error"}), ("turn_failed", {"error": "unknown"}),
            ("usage_limit_hit", {"limit_line": "the limit"})]
    rows, deadline = [], time.monotonic() + 30
    while len(rows) < len(want) and time.monotonic() < deadline:
        replay_staged(tmp_path)
        if db_path(tmp_path).exists():
            readers = _stdlib_readers()
            with connect(db_path(tmp_path)) as conn:
                rows = [readers.public(r) for r in readers.fleet_events(conn, "kfleet")]
        time.sleep(0.2)
    assert sorted(((r["type"], r["data"]) for r in rows), key=str) == sorted(want, key=str)
    assert {r["bot"] for r in rows} == {"b1"}


@pytest.mark.parametrize("line, age, later, error", [
    ("StopFailure server_error", 60, None, "server_error"),
    ("StopFailure unknown", 5 * HOUR, None, "unknown"),
    ("Stop", 5 * HOUR, None, ""),
    ("StopFailure server_error", 60, ".turn-input", None),
    ("StopFailure server_error", 60, ".last-tool-call", None),
    ("StopFailure server_error", 60, ".turn-open", None),
    ("StopFailure rate_limit", 60, None, None),
    ("StopFailure authentication_failed", 60, None, None),
    ("StopFailure", 60, None, None),
    ("StopFailure server_error", 48 * HOUR, None, None),
], ids=["failed", "unknown", "normal", "input-after", "tool-after", "a-turn-runs", "usage-limit", "sign-in",
        "an-older-hooks-line", "old"])
def test_which_last_turn_is_news(tmp_path, line, age, later, error):
    data, now = tmp_path / "data", int(time.time())
    data.mkdir()
    (data / ".turn-ended").write_text(line + "\n")
    os.utime(data / ".turn-ended", (now - age, now - age))
    if later:
        (data / later).touch()
    assert turn_marks.last_turn(tmp_path, now) == (None if error is None else (now - age, error))


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    try:
        yield f
    finally:
        f.close()


def _turn(fleet, bot, event, tool=False, **fields):
    """Input reaches the bot, and the turn it starts ends: the bot's own hook marks both."""
    _hook(LIB / "turn-marker.sh", fleet.bots / bot, "UserPromptSubmit")
    if tool:
        (fleet.bots / bot / "data/.last-tool-call").touch()
    _hook(LIB / "turn-marker.sh", fleet.bots / bot, event, **fields)


def _show(fleet, text):
    """The worker's pane shows this one line."""
    fleet.tmux_cmd("-L", "t997-w1", "respawn-pane", "-k", "-t", "w1", f"echo {shlex.quote(text)}; sleep 3600")
    deadline = time.monotonic() + 10
    while text not in fleet.tmux_cmd("-L", "t997-w1", "capture-pane", "-t", "w1", "-p").stdout:
        assert time.monotonic() < deadline, "the worker's pane did not show the line"
        time.sleep(0.05)


def _told(log, bot):
    return [line for line in log.read_text().splitlines() if f"{bot} turn_failed" in line]


@needs_tmux
def test_the_manager_is_told_once_for_each_stop(fleet):
    """A message that waited behind the failed turn runs with no mark of its own, so a busy pane is
    not told."""
    log = fleet.start_box()
    _turn(fleet, "w1", "StopFailure", error="server_error")
    _show(fleet, "Working (esc to interrupt)")
    fleet.sweep()
    assert _told(log, "w1") == []
    _show(fleet, "API Error")
    fleet.sweep()
    fleet.sweep()
    line, = _told(log, "w1")
    assert "(server_error)" in line and "Send it one message" in line
    _turn(fleet, "w1", "StopFailure", error="server_error")  # the message's own turn fails too
    fleet.sweep()
    assert len(_told(log, "w1")) == 2
    assert (fleet.state / f"{fleet.team}.w1.turn_failed_alerted").exists()
    _turn(fleet, "w1", "Stop")
    fleet.sweep()
    assert len(_told(log, "w1")) == 2
    assert not (fleet.state / f"{fleet.team}.w1.turn_failed_alerted").exists()
    assert about(fleet.posts(), "turn_failed") == []


@needs_tmux
def test_a_line_that_reached_nobody_is_sent_again(fleet):
    """First the manager has no session, then its pane shows a menu, then it takes input."""
    _turn(fleet, "w1", "StopFailure", error="server_error")
    fleet.sweep()
    fleet.start_menu()
    fleet.sweep()
    assert not (fleet.state / f"{fleet.team}.w1.turn_failed_alerted").exists()
    fleet.stop_pane()
    log = fleet.start_box()
    fleet.sweep()
    fleet.sweep()
    assert len(_told(log, "w1")) == 1


@needs_tmux
def test_the_managers_own_stop_is_told_once_until_it_works_again(fleet):
    """It goes into the manager's pane and to the channel. The line starts a turn there, and while that
    one fails too neither is told again, or every sweep would tell. The pane is after a turn that called
    a tool, both are after one that ended normally. The worker is at a usage limit all along. The record of
    a stop runs from its first failed turn (#1089)."""
    log, since = fleet.start_box(), fleet.state / f"{fleet.team}.mgr.turn_failed_alerted.since"
    records = []
    _turn(fleet, "w1", "StopFailure", error="rate_limit")
    for told, posted, tool, event in ((1, 1, False, "StopFailure"), (1, 1, False, "StopFailure"),
                                      (2, 1, True, "StopFailure"), (2, 1, False, "Stop"),
                                      (3, 2, False, "StopFailure")):
        for marker in fleet.state.glob(f"{fleet.team}.mgr.turn_failed_alerted*"):  # the last sweep was a while ago
            os.utime(marker, (time.time() - 60, time.time() - 60))
        _turn(fleet, "mgr", event, tool, **({"error": "server_error"} if event == "StopFailure" else {}))
        ended = int(time.time())
        fleet.sweep()
        records.append((since.read_text(), ended) if since.exists() else None)
        assert len(_told(log, "mgr")) == told
        posts = about(fleet.posts(), "mgr turn_failed")
        assert len(posts) == posted and all(p.startswith("FLEET ALERT (") for p in posts), posts
    assert _told(log, "w1") == [] == about(fleet.posts(), "w1 turn_failed")
    first, still, second, over, third = records
    assert still[0] == first[0] and over is None
    for record, ended in (first, second, third):
        start, notices = record.split("|")
        assert ended - 5 <= int(start) <= ended and notices == "1\n", records
