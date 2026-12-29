"""A keepalive tick opens plain files only: it looks at the bot's own files first and says which one is not plain.

Real ticks and a real sweep over made-up bots.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess

import pytest

from tests.conftest import read_fleet_events, replay_staged
from tests.test_plane_keepalive_door import LIB, _rig, _tick


@pytest.fixture
def rig(tmp_path, scratch_plane_env):
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    (bot / ".claude").mkdir()
    (tmp_path / "state/logs").mkdir()
    return libdir, bot, env


def _run(rig, script, target, limit):
    """Its exit code and what it printed. One that still waits after *limit* seconds is ended with all it started."""
    libdir, _, env = rig
    ran = subprocess.Popen(["bash", str(libdir / script), str(target)], env=env, text=True, start_new_session=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = ran.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        os.killpg(ran.pid, signal.SIGKILL)
        ran.wait()
        pytest.fail(f"{script} still waits after {limit} s")
    return ran.returncode, out, err


def _refused(rig):
    """The one line of a tick that ends at its look: the same on stderr and in the sweep's log."""
    libdir, bot, _ = rig
    before = sorted(str(path) for path in bot.rglob("*"))
    code, out, err = _run(rig, "keepalive.sh", bot, 30)
    assert (code, out, err.count("\n")) == (1, "", 1), err
    assert not (libdir / "admission-fixture.calls").exists(), "it ended before anything else"
    assert sorted(str(path) for path in bot.rglob("*")) == before
    assert (bot.parents[1] / "state/logs/keepalive-all.log").read_text() == err
    return err


@pytest.mark.parametrize("name", ["keepalive.log", ".keepalive-unknown-count", ".claude/settings.local.json",
                                  "data/.plane-presence.pid", "data/.idle-cpu-look"])
def test_a_tick_ends_at_a_file_that_is_a_pipe_and_names_it(rig, name):
    os.mkfifo(rig[1] / name)
    assert f" STOPPED — b1: {name} is not a plain file" in _refused(rig)


def test_a_link_counts_as_what_it_leads_to(rig):
    bot = rig[1]
    os.mkfifo(bot / "data/pipe")
    (bot / "data/.held").symlink_to("pipe")
    assert " b1: data/.held is not a plain file" in _refused(rig)


def test_a_socket_is_no_plain_file(rig, monkeypatch):
    monkeypatch.chdir(rig[1] / "data")
    with socket.socket(socket.AF_UNIX) as made:
        made.bind(".limit")
    assert " b1: data/.limit is not a plain file" in _refused(rig)


def test_a_name_is_quoted_and_cut_to_one_short_line(rig):
    os.mkfifo(rig[1] / "data" / (".a\nb\x1b[31m\u202e'$(id)" + "x" * 150))
    shown = _refused(rig).split(" b1: ")[1].split(" is not a plain file")[0]
    assert shown.startswith("$'data/.a\\nb") and shown.endswith("...") and len(shown) == 80
    assert shown.isascii() and shown.isprintable()


def _quiet(rig, log="keepalive.log"):
    """An idle tick that runs to its end."""
    libdir, bot, env = rig
    ran = _tick(libdir, bot, env)
    assert ran.returncode == 0, ran.stderr
    assert "IDLE" in (bot / log).read_text() and (bot / "data/.idle").is_file()
    assert "plain file" not in ran.stderr and not (bot.parents[1] / "state/logs/keepalive-all.log").exists()


def test_a_pipe_of_the_bots_own_a_folder_and_a_link_to_a_plain_file_change_nothing(rig):
    bot = rig[1]
    os.mkfifo(bot / "data/work-queue")
    (bot / "data/.tool-cache").mkdir()
    (bot / "data/notes").write_text("mine\n")
    (bot / "data/.notes").symlink_to("notes")
    _quiet(rig)


def test_a_link_that_leads_nowhere_counts_as_no_file(rig):
    bot = rig[1]
    (bot / "data/.work").symlink_to("gone")
    (bot / "keepalive.log").symlink_to("other.log")
    _quiet(rig, "other.log")
    assert (bot / "keepalive.log").is_symlink(), "the tick writes where the link leads, as it always did"
    assert (bot / "data/.work").is_symlink()


def _two_bots(rig, tmp_path):
    """The rig's bot and a second one behind it, with keepalive-all.sh to sweep both."""
    libdir, bot, _ = rig
    second = bot.with_name("b2")
    (second / "data").mkdir(parents=True)
    (second / "bot.conf").write_text('BOT_NAME="b2"\nFLEET_NAME="kfleet"\nBOT_SERVICE="com.k.b2"\n')
    for unit in (".config/systemd/user/com.k.b2.service", "Library/LaunchAgents/com.k.b2.plist"):
        (tmp_path / unit).touch()
    (tmp_path / "bin/curl").write_text("#!/bin/bash\nexit 1\n")
    (tmp_path / "bin/curl").chmod(0o755)
    (libdir / "keepalive-all.sh").symlink_to(LIB / "keepalive-all.sh")
    return bot, second


def _alerts(tmp_path):
    replay_staged(tmp_path)
    return [row for row in read_fleet_events(tmp_path).splitlines() if '"keepalive_failed"' in row]


def _named(rows):
    """The bots that each keepalive_failed itself keeps, not the rows that only speak of one."""
    return [row["data"]["bots"] for row in map(json.loads, rows) if row["type"] == "keepalive_failed"]


def test_the_alert_of_a_sweep_keeps_the_name_of_each_bot_that_failed(rig, tmp_path):
    for bot in _two_bots(rig, tmp_path):
        os.mkfifo(bot / "data/.plane-presence.pid")
    code, _, err = _run(rig, "keepalive-all.sh", rig[1].parent, 60)
    assert code == 1 and "failed for b1 (exit 1), b2 (exit 1); inspect" in err
    assert _named(_alerts(tmp_path)) == [["b1", "b2"]]


def test_the_next_bot_of_the_sweep_gets_its_tick_and_the_alert_names_no_file(rig, tmp_path):
    bot, second = _two_bots(rig, tmp_path)
    os.mkfifo(bot / "data/.plane-presence.pid")
    code, _, err = _run(rig, "keepalive-all.sh", bot.parent, 60)
    assert code == 1 and "IDLE" in (second / "keepalive.log").read_text(), err
    log = (tmp_path / "state/logs/keepalive-all.log").read_text()
    assert " STOPPED — b1: data/.plane-presence.pid is not a plain file" in log
    assert "ERROR — keepalive.sh failed for b1 (exit 1)" in log
    alerts = _alerts(tmp_path)
    assert _named(alerts) == [["b1"]]
    assert alerts and "failed for b1 (exit 1)" in alerts[0] and ".plane-presence" not in "".join(alerts)


def test_the_look_covers_every_file_the_tick_names_in_the_bots_folder():
    def code(name):
        return re.sub(r"(?m)^\s*#.*$", "", (LIB / name).read_text())

    look = code("lib-common.sh").split("\nbot_files_are_plain() {")[1].split("\n}\n")[0]
    tick = code("keepalive.sh")
    named = set(re.findall(r"\$\{?BOT_DIR\}?/([^\s\"')]+)", tick))
    assert {"keepalive.log", ".keepalive-unknown-count", "data/.held", "data/.limit"} <= named
    covered = set(re.findall(r'"\$1/([^"]+)"', look))
    assert '"$1"/data/.*' in look
    # The one name made from a word: both of its words begin with a dot.
    assert "for marker in .turn-input .turn-ended; do" in tick
    assert {name for name in named if not name.startswith("data/.")} - covered == {"data/$marker"}
    assert ".claude/settings.local.json" in covered, "compact-guard.py reads it for the tick"
