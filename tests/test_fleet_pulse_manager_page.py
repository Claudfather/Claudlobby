"""An alert whose subject is the fleet manager pages the fleet's channel (#997, #2129).

Every per-bot alert is pushed into the pane of the bot's manager, and the manager's own
alerts into its own pane: when the manager is the one that cannot act, nothing else
carries them. So an alert about the manager also posts to the fleet's alert channel,
through the escalation's chat and sender, once an episode: its latch sits beside the
alert's debounce marker (`<marker>.paged`) and is cleared with it. A push the manager's
pane refused, at a menu or a held box, was not delivered, so it leaves the alert's window
open (rc 3); 4 means only that the manager has no session.

The alert cases drive the REAL sweep (the repo's claudlobby/_runtime_scripts/, linked file by
file) over a fleet of two declared bots with live sessions: the manager, whose pane is a
stand-in (an input box that logs each line it is submitted, or a menu that records every
byte typed into it), and a worker. Stand-ins: tg-post.sh (appends each page to a file),
plane-lookup.py and dispatch-overdue.py (nothing to read) and systemctl; the default
sweep disables recording. The #934 pulse cases capture events on a private Plane, and
the #934 reconcile case runs reconcile-fleet.sh over the same two-bot fleet. The #414/#602
case nests that fleet and kills the worker's tmux server.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tests.conftest import _write_exec, constructed_env, read_fleet_events
from tests.plane_fixtures import F, REPO, plane_root
from tests.test_activity_stuck_no_turn import _age
from tests.test_fleet_pulse_events_plane import _pulse
from tests.test_fleet_pulse_usage_limit import _events

LIB = REPO / "claudlobby/_runtime_scripts"
FIXTURES = REPO / "tests/fixtures"
pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="fleet-pulse needs tmux")
FLEET_YAML = (f"fleet:\n  name: {F}\n  manager: mgr\n  service_prefix: com.test\n  bots:\n"
              "    mgr:\n      expertise: [orchestration]\n"
              "    w1:\n      expertise: [software-engineering]\n")
HOUR = 3600


class Fleet:
    """Fleet f: the manager mgr and the worker w1, and the pages the sweep posted."""

    def __init__(self, tmp: Path):
        self.tmp, self.team = tmp, F
        self.root = plane_root(tmp)
        (self.root / ".claudlobby-harness-root").write_text(str(self.root.resolve()))
        (self.root / "home").mkdir()
        fleet_dir = self.root / "local" / F
        fleet_dir.mkdir(parents=True)
        (fleet_dir / "fleet.yaml").write_text(FLEET_YAML)
        # a short path: a tmux socket's path is limited to about 100 bytes
        self.tmux = Path(tempfile.mkdtemp(prefix="t997-", dir="/tmp"))
        self.tmux_env = {**os.environ, "TMUX_TMPDIR": str(self.tmux)}
        self.bin = tmp / "bin"
        self.bin.mkdir()
        _write_exec(self.bin / "systemctl", "#!/bin/sh\nexit 3\n")
        self.proc = tmp / "proc"
        self.proc.mkdir()
        self.pages = tmp / "pages.log"
        self.lib = self._lib(tmp / "lib")
        self.state = self.root / "state" / "pulse"
        self.bots = fleet_dir / "runtime" / "bots"
        for bot in ("mgr", "w1"):
            (self.bots / bot / "data").mkdir(parents=True)
            (self.bots / bot / "bot.conf").write_text(
                f"BOT_NAME={bot}\nBOT_ID={bot}\nFLEET_NAME={F}\nTMUX_SOCKET=t997-{bot}\n"
                "MANAGER_TMUX=mgr\nMANAGER_TMUX_SOCKET=t997-mgr\n")
        r = self.tmux_cmd("-L", "t997-w1", "new-session", "-d", "-s", "w1", "sleep 3600")
        assert r.returncode == 0, r.stderr

    def twin(self):
        """Team g of the same installation: its bots have the same names, and here the same panes."""
        other = copy.copy(self)
        other.team, home = "g", self.root / "local" / "g"
        other.bots = home / "runtime" / "bots"
        for bot in ("mgr", "w1"):
            (other.bots / bot / "data").mkdir(parents=True)
            conf = (self.bots / bot / "bot.conf").read_text()
            (other.bots / bot / "bot.conf").write_text(conf.replace(f"FLEET_NAME={F}\n", "FLEET_NAME=g\n"))
        (home / "fleet.yaml").write_text(
            FLEET_YAML.replace(f"name: {F}\n", "name: g\n").replace("com.test", "com.other"))
        return other

    def _lib(self, lib: Path) -> Path:
        lib.mkdir()
        stubs = {
            "tg-post.sh": f'#!/bin/bash\nprintf "%s\\n" "$1" >> {shlex.quote(str(self.pages))}\n',
            "plane-lookup.py": "import sys\nsys.exit(0)\n",
            "dispatch-overdue.py": "import sys\nsys.exit(0)\n",
        }
        for f in LIB.iterdir():
            if f.name not in stubs:
                (lib / f.name).symlink_to(f)
        for name, body in stubs.items():
            _write_exec(lib / name, body)
        return lib

    def tmux_cmd(self, *argv):
        return subprocess.run(["tmux", *argv], env=self.tmux_env, capture_output=True, text=True, timeout=30)

    def start_box(self) -> Path:
        """The manager's pane: an input box; returns the log of the lines it is submitted."""
        log = self.tmp / "manager.log"
        log.touch()
        box = f"{shlex.quote(sys.executable)} {shlex.quote(str(FIXTURES / 'input-box-stub.py'))} --log {shlex.quote(str(log))}"
        r = subprocess.run(["bash", "-c", f". {shlex.quote(str(LIB / 'lib-common.sh'))} && "
                            f"harness_box_up t997-mgr mgr {shlex.quote(box)}"],
                           env=self.tmux_env, capture_output=True, text=True, timeout=120)
        assert r.stdout.strip() == "drawn", r.stdout + r.stderr
        return log

    def start_menu(self) -> Path:
        """The manager's pane: Claude Code's usage-limit menu; returns the record of the
        bytes typed into it."""
        keys = self.tmp / "menu-keys"
        frame = FIXTURES / "pane-states" / "usage-limit-menu.txt"
        menu = (f"{shlex.quote(sys.executable)} {shlex.quote(str(FIXTURES / 'menu-pane-stub.py'))} "
                f"{shlex.quote(str(frame))} --keys {shlex.quote(str(keys))}")
        r = self.tmux_cmd("-L", "t997-mgr", "new-session", "-d", "-s", "mgr", menu)
        assert r.returncode == 0, r.stderr
        deadline = time.monotonic() + 10
        while "Esc to cancel" not in self.tmux_cmd("-L", "t997-mgr", "capture-pane", "-t", "mgr", "-p").stdout:
            assert time.monotonic() < deadline, "the menu frame did not render"
            time.sleep(0.05)
        return keys

    def stop_pane(self):
        """End the manager's pane, waiting for its tmux server to exit, so the next
        pane starts on a fresh server."""
        subprocess.run(["bash", "-c", f". {shlex.quote(str(LIB / 'lib-common.sh'))} && "
                        "harness_box_down t997-mgr mgr"],
                       env=self.tmux_env, capture_output=True, text=True, timeout=60)

    def stall(self, bot: str):
        """No tool call for two hours and no idle tick since: activity_stuck."""
        (self.bots / bot / "data" / ".idle").unlink(missing_ok=True)
        marker = self.bots / bot / "data" / ".last-tool-call"
        marker.touch()
        then = time.time() - 2 * HOUR
        os.utime(marker, (then, then))

    def idle(self, bot: str):
        """keepalive saw the bot idle after its last tool call: no alert."""
        (self.bots / bot / "data" / ".idle").touch()

    def posts(self) -> list[str]:
        return self.pages.read_text().splitlines() if self.pages.exists() else []

    def watch(self):
        """keepalive watches both bots all along: activity_stuck judges a bot only
        while its watch stamp is fresh (#2862)."""
        for bot in ("mgr", "w1"):
            (self.bots / bot / "data" / ".observed").touch()

    def sweep(self, **env):
        self.watch()
        result = subprocess.run(
            [sys.executable, str(REPO / "harness/compose.py"), "--root", str(self.root),
             "--fleet", self.team, "--pulse", "--native-dir", str(self.lib)],
            env={"PATH": f"{self.bin}:/usr/local/bin:/usr/bin:/bin", "HOME": str(self.root / "home"),
                 "LANG": "C.UTF-8", "CLAUDLOBBY_ROOT": str(self.root), "FLEET_NAME": self.team,
                 "TMUX_TMPDIR": str(self.tmux), "BROWSER_SCAN_PROC": str(self.proc),
                 "PLANE_EMIT_DISABLED": "1",
                 "FLEET_PULSE_ESCALATION_CHAT_ID": "-1001234567890",
                 "FLEET_PULSE_ESCALATION_STATE_DIR": str(self.root / "escalation-sender"), **env},
            capture_output=True, text=True, errors="replace", timeout=300)
        assert result.returncode == 0, result.stderr[-3000:]
        return result

    def close(self):
        for sock in ("t997-mgr", "t997-w1"):
            self.tmux_cmd("-L", sock, "kill-server")
        shutil.rmtree(self.tmux, ignore_errors=True)


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    try:
        yield f
    finally:
        f.close()


def about(posts: list[str], text: str) -> list[str]:
    return [p for p in posts if text in p]


@pytest.mark.harness
def test_losing_a_nested_workers_server_leaves_the_manager_running(fleet, scratch_plane_env):
    """#414, #602. The sweep and a missed send identify the same absent peer."""
    from tests.test_plane_events_door import _serving

    fleet.start_box()
    root = fleet.root
    nested = root / "local" / "team" / F
    nested.parent.mkdir()
    (root / "local" / F).rename(nested)

    def session(bot):
        return fleet.tmux_cmd("-L", f"t997-{bot}", "has-session", "-t", bot).returncode

    assert session("mgr") == session("w1") == 0
    fleet.tmux_cmd("-L", "t997-w1", "kill-server").check_returncode()
    assert session("w1") != 0 and session("mgr") == 0

    with _serving(root, scratch_plane_env) as socket:
        sweep = _pulse(root, fleet.lib, scratch_plane_env=scratch_plane_env, serve=False, socket=socket,
                       PATH=f"{fleet.bin}:{os.environ['PATH']}", TMUX_TMPDIR=str(fleet.tmux),
                       BROWSER_SCAN_PROC=str(fleet.proc))
        assert sweep.returncode == 0, sweep.stderr
        env = constructed_env(**scratch_plane_env(root, socket=socket), TMUX_TMPDIR=fleet.tmux,
                              BOT_DIR=nested / "runtime/bots/mgr", BOT_ID="mgr", FLEET_NAME=F)
        send = subprocess.run(["bash", "-c", '. "$1" && bot_tmux_send t997-w1 w1 ping',
                               "test", LIB / "lib-common.sh"], env=env,
                              capture_output=True, text=True, timeout=30)
        assert send.returncode == 1, send.stderr

    rows = list(map(json.loads, read_fleet_events(root).splitlines()))
    assert [r["bot"] for r in rows if r["type"] == "session_missing"] == ["w1"]
    assert [(r["bot"], r["data"]) for r in rows if r["type"] == "send_miss"] == [
        ("mgr", {"socket": "t997-w1", "session": "w1", "reason": "no-session"})]


@pytest.mark.parametrize("worker", ["idle", "no-tool-call"])
def test_stale_activity_pages_only_with_a_tool_call_and_no_newer_idle(
    fleet, scratch_plane_env, worker,
):
    """#934 S1/S2. Require a real alert and manager submission in the same sweep."""
    log = fleet.start_box()
    now = time.time()
    fleet.watch()
    for bot in ("mgr", "w1"):
        data = fleet.bots / bot / "data"
        missing = bot == "w1" and worker == "no-tool-call"
        _age(data / ".spawn", now, (25 if missing else 1) * HOUR)
        if not missing:
            _age(data / ".last-tool-call", now, 25 * HOUR)
    if worker == "idle":
        fleet.idle("w1")

    result = _pulse(fleet.root, fleet.lib, scratch_plane_env=scratch_plane_env,
                    PATH=f"{fleet.bin}:{os.environ['PATH']}",  # keeps the systemctl stand-in
                    TMUX_TMPDIR=str(fleet.tmux), BROWSER_SCAN_PROC=str(fleet.proc))
    assert result.returncode == 0, result.stderr
    assert [alias.split("/")[-1] for alias, _ in _events(fleet.root, "activity_stuck")] == ["mgr"]
    assert not _events(fleet.root, "boot_stranded")
    submitted = log.read_text()
    assert "mgr activity_stuck" in submitted and "w1 activity_stuck" not in submitted, submitted


def test_reconcile_reports_session_presence_even_with_a_pre_spawn_tool_call(fleet):
    """#934 S3. Characterize the legacy healthy bucket, which checks liveness only."""
    home = fleet.root / "home"
    for folder, suffix in ((".config/systemd/user", ".service"), ("Library/LaunchAgents", ".plist")):
        (home / folder).mkdir(parents=True)
        for bot in ("w1", "mgr"):
            (home / folder / (bot + suffix)).touch()

    # Only the worker has a session. Its last tool call predates this boot by 7d5h.
    data = fleet.bots / "w1" / "data"
    _age(data / ".last-tool-call", time.time(), (7 * 24 + 5) * HOUR)
    (data / ".spawn").touch()
    # The missing manager triggers native diagnostics even in audit mode.
    for tool in ("launchctl", "journalctl"):
        _write_exec(fleet.bin / tool, "#!/bin/sh\nexit 1\n")
    result = subprocess.run(
        ["bash", str(LIB / "reconcile-fleet.sh"), F],
        env={"PATH": f"{fleet.bin}:{os.environ['PATH']}", "HOME": str(home),
             "TMUX_TMPDIR": str(fleet.tmux),
             "CLAUDLOBBY_ROOT": str(fleet.root), "PLANE_EMIT_DISABLED": "1"},
        capture_output=True, text=True, timeout=30, check=True,
    )
    for bucket, expected in (("healthy:", "w1"), ("missing:", "mgr")):
        line, = [line for line in result.stdout.splitlines() if bucket in line.split()]
        assert line.partition(bucket)[2].split() == [expected], result.stdout
    assert not (Path.home() / ".config/systemd/user/w1.service").exists()
    assert not (Path.home() / "Library/LaunchAgents/w1.plist").exists()


def test_two_teams_with_bots_of_the_same_name_have_alerts_of_their_own(fleet):
    """Each team's alert about its manager posts once (#1089). The folder of the markers is the
    computer's, and no file in it names a bot without its team."""
    fleet.start_box()
    other = fleet.twin()
    for team in (fleet, other, fleet, other):
        team.stall("mgr")
        team.sweep()
    posts = fleet.posts()
    assert [len(about(posts, f"FLEET ALERT ({name} manager): mgr activity_stuck")) for name in (F, "g")] == [1, 1], posts
    assert [p.name for p in fleet.state.iterdir() if p.name.startswith(("mgr.", "w1."))] == []


def test_the_end_of_one_teams_alert_leaves_the_other_teams_open(fleet):
    fleet.start_box()
    other = fleet.twin()
    fleet.stall("mgr")
    other.stall("mgr")
    other.idle("mgr")
    for team in (fleet, other, fleet):
        team.sweep()
    assert len(about(fleet.posts(), "mgr activity_stuck")) == 1, fleet.posts()


def test_an_alert_about_the_manager_posts_to_the_channel_once_an_episode(fleet):
    """Both bots have made no tool call for two hours with no idle tick since, so the
    sweep raises activity_stuck about each. The manager's alert is pushed into its own
    pane, as before, and also posts to the channel, once: the next sweep posts nothing.
    The manager then reads idle, which ends the episode and its latch, and it stalls
    again: that episode posts once more. The worker's alert goes to the manager's pane
    alone, as before."""
    log = fleet.start_box()
    fleet.stall("mgr")
    fleet.stall("w1")
    latch = fleet.state / f"{F}.mgr.activity_alerted.paged"
    fleet.sweep()
    posts = fleet.posts()
    assert len(about(posts, "mgr activity_stuck")) == 1, posts
    assert about(posts, "w1 activity_stuck") == [], posts
    assert latch.exists()
    submitted = log.read_text()
    assert "mgr activity_stuck" in submitted and "w1 activity_stuck" in submitted, submitted
    fleet.sweep()
    assert len(about(fleet.posts(), "mgr activity_stuck")) == 1, fleet.posts()
    fleet.idle("mgr")
    fleet.sweep()
    assert not latch.exists()
    assert len(about(fleet.posts(), "mgr activity_stuck")) == 1, fleet.posts()
    fleet.stall("mgr")
    fleet.sweep()
    posts = fleet.posts()
    assert len(about(posts, "mgr activity_stuck")) == 2, posts
    assert about(posts, "w1 activity_stuck") == [], posts


def test_a_push_the_managers_menu_refused_leaves_the_alert_open(fleet):
    """The manager's pane shows a menu, which reads typed keys as choices, so nothing
    is typed into it. That push was not delivered, so the worker's activity_stuck
    window stays open and no debounce marker is written: the alert is sent again once
    the pane takes input. Nothing was typed either, so no held-push floor holds the
    next push back. Positive control: the same alert pushed into an input box writes
    the marker."""
    keys = fleet.start_menu()
    fleet.idle("mgr")
    fleet.stall("w1")
    marker = fleet.state / f"{F}.w1.activity_alerted"
    fleet.sweep()
    time.sleep(0.5)  # any byte that did cross the pty has reached the record
    assert keys.read_bytes() == b"", "bytes were typed into the menu"
    assert not marker.exists(), marker.read_text()
    assert not list(fleet.state.glob("held-push.*")), "a held-push floor was written"
    fleet.stop_pane()
    log = fleet.start_box()
    fleet.sweep()
    assert marker.exists()
    assert "w1 activity_stuck" in log.read_text(), log.read_text()


def test_a_repeat_in_the_managers_pane_says_how_often_and_how_long(fleet):
    """#1089. The first sweep finds no manager to tell, so the line of the second is the first notice and
    reads as it always did. The repeat counts from w1's last tool call, two hours ago."""
    fleet.stall("w1")
    fleet.sweep()
    log = fleet.start_box()
    fleet.sweep()
    first, = about(log.read_text().splitlines(), "w1 activity_stuck")
    assert first.endswith("(likely hung mid-task)"), first
    marker = fleet.state / f"{F}.w1.activity_alerted"
    os.utime(marker, (time.time() - 7 * HOUR, time.time() - 7 * HOUR))
    fleet.sweep()
    _, again = about(log.read_text().splitlines(), "w1 activity_stuck")
    assert re.search(r"\(likely hung mid-task\)\. Still true after 2 h( \d+ min)?, 2nd notice\.$", again), again


def test_a_repeat_that_did_not_go_out_neither_counts_nor_buys_silence(fleet):
    """#1089, #900. The overdue reader refuses all along. The repeat of its page fails once, so the next
    sweep sends it, as the second notice."""
    _write_exec(fleet.lib / "dispatch-overdue.py",
                "import sys\nprint('UNREACHABLE: made up', file=sys.stderr)\nsys.exit(3)\n")
    fleet.sweep()
    page, = about(fleet.posts(), "the overdue reader")
    assert page.endswith("(UNREACHABLE: made up)"), page
    marker, then = fleet.state / f"{F}.overdue_reader_unreachable", time.time() - 20 * 60
    os.utime(marker, (then, then))
    Path(f"{marker}.since").write_text(f"{int(then)}|1\n")
    works = (fleet.lib / "tg-post.sh").read_text()
    _write_exec(fleet.lib / "tg-post.sh", "#!/bin/bash\nexit 3\n")
    fleet.sweep()
    _write_exec(fleet.lib / "tg-post.sh", works)
    assert about(fleet.posts(), "the overdue reader") == [page]
    fleet.sweep()
    _, again = about(fleet.posts(), "the overdue reader")
    assert re.fullmatch(re.escape(page) + r"\. Still true after 2\d min, 2nd notice\.", again), again


def test_a_repeat_of_the_teams_alert_says_it_for_each_cause(fleet):
    """#1089. The stand-in reader names two causes. One has its record, the other's alert is from before there
    was one, so its words stay as they were. A cause that is over takes its record along, and only its own."""
    def sweep(*causes):
        rows = "".join(f"{bot} {cause} 2026-01-01T00:00:00Z\n" for cause in causes for bot in ("mgr", "w1"))
        _write_exec(fleet.lib / "plane-lookup.py",
                    f"import sys\nif '--escalation' in sys.argv:\n    sys.stdout.write({rows!r})\n")
        fleet.sweep()

    sweep("session_missing", "bridge_down")
    page, = about(fleet.posts(), "on 2 bots")
    assert page == ("FLEET ALERT: session_missing on 2 bots (mgr w1); bridge_down on 2 bots (mgr w1). "
                    f"Check {F} fleet health immediately.")
    session, bridge = (fleet.state / f"{F}.escalation_{cause}" for cause in ("session_missing", "bridge_down"))
    record, old = (Path(f"{marker}.since") for marker in (session, bridge))
    assert record.read_text().endswith("|1\n")
    then = time.time() - 20 * 60
    for marker in (session, bridge):
        os.utime(marker, (then, then))
    record.write_text(f"{int(then)}|1\n")
    old.unlink()
    sweep("session_missing", "bridge_down")
    _, again = about(fleet.posts(), "on 2 bots")
    assert re.fullmatch(
        re.escape("FLEET ALERT: session_missing on 2 bots (mgr w1), still true after ") + r"2\d min, "
        + re.escape(f"2nd notice; bridge_down on 2 bots (mgr w1). Check {F} fleet health immediately."), again
    ), again
    sweep("bridge_down")
    assert [path.exists() for path in (session, record, bridge)] == [False, False, True]
