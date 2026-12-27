"""`fleet status` says how long each bot's session has run and how much memory it holds (#3262).

tmux names the process in the call that looks for the session, and one `ps` answers for the whole team. What could
not be read is "not known" with its reason, never 0. Every process here is made up, but for the two tests that
start their own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from claudlobby import brief_bots, session_process
from claudlobby.plane.emit_api import emit_batch
from claudlobby.session_process import GONE, NO_SIZE, NOT_LISTED, NOT_NAMED, SessionProcess
from claudlobby.status import (SESSION_SILENT, _check_tmux_sessions, collect_fleet_status, format_bot_detail,
                               format_json, format_table)
from tests.plane_setup import initialize_plane
from tests.test_fleet_pulse_events_plane import needs_tmux
from tests.test_status import REPO, mock_fleet, mock_paths, no_color  # noqa: F401

SCRIPTS = REPO / "claudlobby/_runtime_scripts"
AGE = 12 * 86400 + 2 * 3600 + 3 * 60 + 4  # 12-02:03:04
MIB = 1024


class Computer:
    """Processes that are not there: what `ps` prints of them, and a /proc folder that has their sizes."""

    def __init__(self, monkeypatch, proc):
        self.patch, self.proc, self.lines, self.asked = monkeypatch, proc, [], 0
        self.own = f"{os.getpid():>7} 1 00:05 2048\n"
        monkeypatch.setattr(session_process, "_PROC", proc)
        monkeypatch.setattr(session_process.subprocess, "run", self.ps)
        self.on("Linux")

    def on(self, system):
        self.patch.setattr(session_process.platform, "system", lambda: system)

    def ps(self, command, **kwargs):
        assert command[0] == "/bin/ps", command
        self.asked += 1
        return subprocess.CompletedProcess(command, 0, ("".join(self.lines) + self.own).encode())

    def process(self, pid, parent, age="12-02:03:04", listed=2048, **files):
        self.lines.append(f"{pid:>7} {parent:>7} {age:>14} {listed:>7}\n")
        (self.proc / str(pid)).mkdir(parents=True)
        for name, text in files.items():
            (self.proc / str(pid) / name).write_text(text)

    def read(self, **pids):
        return session_process.read(pids, SCRIPTS)


@pytest.fixture
def computer(monkeypatch, tmp_path):
    return Computer(monkeypatch, tmp_path / "proc")


def rollup(share, swapped):
    return f"Rss: {share * 3} kB\nPss: {share} kB\nPss_Dirty: 7 kB\nSwap: {swapped * 3} kB\nSwapPss: {swapped} kB\n"


# --- what one look says ---------------------------------------------------------------


def test_the_age_is_the_sessions_own_and_the_memory_is_that_of_all_below_it_too(computer):
    computer.process(100, 1, smaps_rollup=rollup(900, 300))
    computer.process(101, 100, age="03:04", smaps_rollup=rollup(80, 20))
    computer.process(102, 101, age="01:03:04", status="VmRSS: 7 kB\nVmSwap: 5 kB\n")  # no shares: its whole size
    computer.process(200, 1, smaps_rollup=rollup(5000, 5000))
    assert computer.read(alice=100) == {"alice": SessionProcess(100, AGE, 987, 325)}, "counted as the swap alert does"


def test_a_mac_has_the_size_from_ps_and_nothing_on_swap(computer):
    computer.on("Darwin")
    computer.lines = ["    1     0 21-05:00:12   18432\n", "  501     1 12-02:03:04 1228800\n",
                      "  640   501    02:03:04   38912\n", "  655   640       03:04    1024\n",
                      "  700     1    02:03:04  999999\n"]
    assert computer.read(alice=501, bob=700) == {
        "alice": SessionProcess(501, AGE, 1228800 + 38912 + 1024, None),
        "bob": SessionProcess(700, 2 * 3600 + 3 * 60 + 4, 999999, None)}


def test_a_new_process_has_its_own_age_and_the_one_before_it_has_none(computer):
    computer.process(100, 1, smaps_rollup=rollup(900, 300))
    assert computer.read(alice=100)["alice"].age_secs == AGE
    computer.lines.clear()
    computer.process(170, 1, age="00:09", smaps_rollup=rollup(200, 0))
    assert computer.read(alice=170) == {"alice": SessionProcess(170, 9, 200, 0)}, "nothing is kept of the old one"
    assert computer.read(alice=100) == {"alice": SessionProcess(100, reason=GONE)}, "it ended after tmux named it"


@pytest.mark.parametrize("fault", [
    lambda *_, **__: (_ for _ in ()).throw(FileNotFoundError("ps")),
    lambda *_, **__: (_ for _ in ()).throw(subprocess.TimeoutExpired("ps", 10)),
    lambda *_, **__: (_ for _ in ()).throw(subprocess.CalledProcessError(1, "ps")),
    lambda command, **_: subprocess.CompletedProcess(command, 0, b"    100       1 12-02:03:04    2048\n"),
], ids=["no ps", "no answer", "an error", "a list that is cut short"])
def test_without_the_list_nothing_is_known(computer, monkeypatch, fault):
    computer.process(100, 1, smaps_rollup=rollup(900, 300))
    monkeypatch.setattr(session_process.subprocess, "run", fault)
    assert computer.read(alice=100) == {"alice": SessionProcess(100, reason=NOT_LISTED)}


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_a_size_that_cannot_be_read_is_not_the_size_of_the_others(computer, system):
    computer.on(system)
    computer.process(100, 1, listed=0)
    computer.process(101, 100, smaps_rollup=rollup(80, 20))
    assert computer.read(alice=100) == {"alice": SessionProcess(100, AGE, reason=NO_SIZE)}


def test_one_list_for_the_whole_team_and_none_without_a_process(computer):
    for pid in (100, 200):
        computer.process(pid, 1, smaps_rollup=rollup(pid, 0))
    found = computer.read(alice=100, bob=200, carol=None)
    assert computer.asked == 1 and [one.resident_kib for one in found.values()] == [100, 200, None]
    assert found["carol"].reason == NOT_NAMED
    assert computer.read(carol=None) and computer.read() == {} and computer.asked == 1


def test_a_real_process_and_the_one_below_it():
    hold = "import subprocess, sys, time; held = b'x' * (30 << 20); {}print('there', flush=True); time.sleep(60)"
    below = f"child = subprocess.Popen([sys.executable, '-c', {hold.format('')!r}], stdout=subprocess.PIPE); " \
            "child.stdout.readline(); "
    with subprocess.Popen([sys.executable, "-c", hold.format(below)], stdout=subprocess.PIPE,
                          start_new_session=True) as top:
        try:
            assert top.stdout.readline() == b"there\n"
            one = session_process.read({"alice": top.pid}, SCRIPTS)["alice"]
        finally:
            os.killpg(top.pid, 9)
    assert (one.pid, one.reason) == (top.pid, None) and 0 <= one.age_secs < 60
    assert one.resident_kib + (one.swapped_kib or 0) > 60 * MIB, "both hold 30 MiB of their own"
    assert (one.swapped_kib is None) == (sys.platform == "darwin")


# --- the process that tmux names ------------------------------------------------------


@needs_tmux
def test_tmux_names_the_process_in_the_call_that_looks_for_the_session(mock_fleet, mock_paths,  # noqa: F811
                                                                       _isolate_claudlobby_root, monkeypatch):
    folder = _isolate_claudlobby_root / "s"  # short: a tmux socket's path must fit
    folder.mkdir(exist_ok=True)
    monkeypatch.setenv("TMUX_TMPDIR", str(folder))
    mock_paths.bot_runtime("alice").mkdir(parents=True)
    (mock_paths.bot_runtime("alice") / "bot.conf").write_text("BOT_SERVICE=age-alice\n")

    def tmux(*command):
        return subprocess.run(["tmux", "-L", "age-alice", *command], capture_output=True, text=True, timeout=20)

    def look():
        pids = {}
        return _check_tmux_sessions(mock_fleet, mock_paths, ["alice"], set(), pids), pids

    def pane():
        return int(tmux("list-panes", "-t", "alice", "-F", "#{pane_pid}").stdout)

    assert look() == (set(), {}), "no session, so no process"
    try:
        assert tmux("-f", "/dev/null", "new-session", "-d", "-s", "alice", "exec sleep 60").returncode == 0
        first = pane()
        assert look() == ({"alice"}, {"alice": first})
        tmux("respawn-pane", "-k", "-t", "alice", "exec sleep 60")
        assert look() == ({"alice"}, {"alice": pane()}) and pane() != first, "the session went on with a new process"
        tmux("split-window", "-d", "-t", "alice", "exec sleep 60")
        assert look() == ({"alice"}, {"alice": None}), "two, and nothing says which is the bot's"
    finally:
        tmux("kill-server")
    assert look() == (set(), {})


def test_only_who_asks_for_the_process_makes_tmux_say_it(mock_fleet, mock_paths, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr("claudlobby.status.subprocess.run", lambda command, **_: (
        asked.append(command) or subprocess.CompletedProcess(command, 0, "0:100\n")))
    assert _check_tmux_sessions(mock_fleet, mock_paths, ["alice"]) == {"alice"}
    assert asked == [["tmux", "-L", "com.test.alice", "has-session", "-t", "alice"]]


# --- what the person and the script read ----------------------------------------------


def status(fleet, paths, rows, *, pids, silent=()):
    """The team's status where `ps` lists ``rows``: each bot by name, its row in --json, its line in the table."""
    def look(fleet, paths, bots, unanswered, found):
        unanswered.update(silent)
        found.update(pids)
        return set(pids)

    with (patch("claudlobby.status._check_tmux_sessions", side_effect=look),
          patch("claudlobby.status.platform.system", return_value="Linux"),
          patch("claudlobby.status._check_systemd_service", return_value=(True, "exited")),
          patch.object(session_process, "_processes", return_value=rows),
          patch.object(session_process, "load_lib_module") as scripts):
        scripts.return_value._footprint = lambda folder: (rows[int(folder.name)][2], 100 * MIB)
        found = collect_fleet_status(fleet, paths)
    said = {row["name"]: row for row in json.loads(format_json(found, "test-fleet"))["bots"]}
    header, *table = [line for line in format_table(found, "test-fleet").splitlines() if "NAME" in line
                      or line[5:].startswith(("alice", "bob"))]
    start, end = header.index("UP FOR"), header.index("ACTIVITY")
    return {bs.name: (bs, said[bs.name]["process"], line[start:end].split("  "))
            for bs, line in zip(found, table)}


def process_line(bs, name="Process:"):
    return next((line.strip() for line in format_bot_detail(bs).splitlines() if name in line), None)


def test_the_table_the_detail_and_the_json_say_the_same(mock_fleet, mock_paths, no_color):  # noqa: F811
    found = status(mock_fleet, mock_paths, {100: (1, AGE, 1200 * MIB)}, pids={"alice": 100})
    alice, row, cells = found["alice"]
    assert row == {"pid": 100, "age_secs": AGE, "resident_kib": 1200 * MIB, "swapped_kib": 100 * MIB, "reason": None,
                   "idle_cpu_pct": None, "idle_cpu_at": None}
    assert [cell.strip() for cell in cells if cell.strip()] == ["12d2h", "1,300 MiB", "?"]
    assert process_line(alice) == "Process:    up 12d2h, 1,300 MiB of memory, 100 MiB of it swapped out"
    bob, row, cells = found["bob"]
    assert row is None and process_line(bob) is None, "no session, no process"
    assert [cell.strip() for cell in cells if cell.strip()] == ["--", "--", "--"]


@pytest.mark.parametrize("rows, pid, reason", [
    (None, 100, NOT_LISTED), ({200: (1, 5, 5)}, 100, GONE), ({}, None, NOT_NAMED)])
def test_what_was_not_read_is_not_known_and_never_zero(mock_fleet, mock_paths, no_color,  # noqa: F811
                                                       rows, pid, reason):
    bs, row, cells = status(mock_fleet, mock_paths, rows, pids={"alice": pid})["alice"]
    assert row == {"pid": pid, "age_secs": None, "resident_kib": None, "swapped_kib": None, "reason": reason,
                   "idle_cpu_pct": None, "idle_cpu_at": None}
    assert [cell.strip() for cell in cells if cell.strip()] == ["?", "?", "?"]
    assert process_line(bs) == f"Process:    not known ({reason})"


def test_a_session_that_did_not_answer_has_a_process_nobody_knows(mock_fleet, mock_paths, no_color):  # noqa: F811
    bs, row, cells = status(mock_fleet, mock_paths, {}, pids={}, silent={"alice"})["alice"]
    assert row["reason"] == SESSION_SILENT and row["pid"] is None and row["age_secs"] is None
    assert [cell.strip() for cell in cells if cell.strip()] == ["?", "?", "?"]
    assert process_line(bs) == f"Process:    not known ({SESSION_SILENT})"


def test_an_age_without_a_size_and_a_mac_are_said_as_they_are():
    from claudlobby.status import _process_detail

    assert _process_detail(SessionProcess(100, 125, reason=NO_SIZE)) == f"up 2m, {NO_SIZE}"
    assert _process_detail(SessionProcess(100, 125, 2048)) == (
        "up 2m, 2 MiB of memory (what is swapped out is not known)")


# --- the idle CPU that keepalive's heartbeat carries ----------------------------------


def beats(paths, **said):
    """The newest heartbeat of each bot, a minute old, on a made-up plane."""
    at = datetime.now(timezone.utc) - timedelta(seconds=60)
    (paths.root / "state/plane").mkdir(parents=True, exist_ok=True)
    initialize_plane(paths.root)
    out = emit_batch(paths.root, [{
        "event_type": "metric_sample", "emitter": "keepalive", "fleet": "test-fleet", "occurred_at": at.isoformat(),
        "payload": {"subject_kind": "bot_instance", "subject": f"bot:test-fleet/{bot}", "metric": "bot.heartbeat",
                    "value": {"state": "IDLE", **value}}} for bot, value in said.items()])
    assert all(one.status == "committed" for one in out), out
    return at


def test_the_idle_cpu_is_said_with_its_age_and_only_of_the_same_process(mock_fleet, mock_paths,  # noqa: F811
                                                                        no_color):  # noqa: F811
    at = beats(mock_paths, alice={"idle_cpu": {"pid": 100, "pct": 27.2, "age_s": 60}},
               bob={"idle_cpu": {"pid": 150, "pct": 3.0, "age_s": 60}})
    found = status(mock_fleet, mock_paths, {100: (1, AGE, 5), 200: (1, AGE, 5)}, pids={"alice": 100, "bob": 200})
    alice, row, cells = found["alice"]
    assert (row["idle_cpu_pct"], row["idle_cpu_at"]) == (27.2, (at - timedelta(seconds=60)).isoformat())
    assert [cell.strip() for cell in cells if cell.strip()][-1] == "27.2%"
    assert process_line(alice, "Idle CPU:") == "Idle CPU:   27.2% of one core, read 2m ago"
    bob, row, cells = found["bob"]
    assert (row["idle_cpu_pct"], row["idle_cpu_at"]) == (None, None), "that was the process before this one"
    assert [cell.strip() for cell in cells if cell.strip()][-1] == "?"
    assert process_line(bob, "Idle CPU:") == "Idle CPU:   not known (no reading of this process was found)"


@pytest.mark.parametrize("value", [
    None, "no json", "7", '{"state": "IDLE"}', '{"idle_cpu": 7}', '{"idle_cpu": {"pid": 100}}',
    '{"idle_cpu": {"pid": 100, "pct": null, "age_s": 5}}', '{"idle_cpu": {"pid": 100, "pct": 2.5, "age_s": "x"}}',
    '{"idle_cpu": {"pid": 101, "pct": 2.5, "age_s": 5}}', '{"idle_cpu": {"pid": 100, "pct": 2.5, "age_s": 600}}',
], ids=["no heartbeat", "no json", "a number", "not in it", "a number in it", "no share", "null", "no age",
        "another process", "older than the process"])
def test_what_no_heartbeat_says_of_this_process_stays_unknown(value):
    from claudlobby.status import _with_idle_cpu

    now = datetime.now(timezone.utc)
    process = SessionProcess(100, 300, 5, 0)
    assert _with_idle_cpu(process, value, now, now) == process
    good = '{"idle_cpu": {"pid": 100, "pct": 2.5, "age_s": 5}}'
    assert _with_idle_cpu(process, good, now, now).idle_cpu_pct == 2.5
    assert _with_idle_cpu(process, good, None, now) == process
    for one in (None, SessionProcess(100, reason=GONE)):
        assert _with_idle_cpu(one, good, now, now) == one, "nothing to say it of"


def test_the_brief_shows_neither_and_so_asks_for_neither(mock_fleet, mock_paths):  # noqa: F811
    asked = []

    def look(fleet, paths, bots, unanswered, pids):
        asked.append(pids)
        return {"alice"}

    with (patch("claudlobby.status._check_tmux_sessions", side_effect=look),
          patch.object(session_process, "read", side_effect=AssertionError("nobody asked"))):
        section = brief_bots.bots_section(mock_fleet, mock_paths, "bob", degraded := [])
    assert asked == [None] and len(section["items"]) == 2 and "process" not in section["items"][0]
    assert not any(one.mode == "omitted" for one in degraded)
