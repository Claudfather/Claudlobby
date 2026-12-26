"""A turn that waits on a command the bot started is no hang (#3229).

A bot whose turn waits on its own background command (a CI watch, a wait for a reply) makes no
tool call meanwhile, so fleet-pulse paged it as "likely hung mid-task" after half an hour. Before
it pages, the sweep now looks for such a command: a shell of Claude Code's that still runs under
the bot's session. A turn that waits draws one quiet activity_waiting row, and activity_stuck only
after an hour without a tool call. With no such command, with no turn open, or where the processes
cannot be read, activity_stuck comes as it did before.

Drives the REAL sweep (one stub: tg-post.sh) against a throwaway plane, over live tmux sessions
with real processes under them (the fleet of tests/test_keepalive_silent.py).
"""

from __future__ import annotations

import os
import signal
import time

import pytest

from tests.plane_fixtures import F
from tests.test_activity_stuck_no_turn import _age
from tests.test_fleet_pulse_events_plane import _await, needs_tmux
from tests.test_fleet_pulse_usage_limit import _events
from tests.test_keepalive_silent import HOUR, MIN, Fleet

pytestmark = needs_tmux

WATCH = "sleep 3500"
MANAGER = "MANAGER_TMUX=m\n"  # m is the manager: its alerts are also posted, which the scene keeps


def _limit(seconds):
    return f"OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD={seconds}\n"


class Scene(Fleet):
    def turn(self, name, *runs, quiet, is_open=True, conf=""):
        """*name* made its last tool call *quiet* seconds ago. Each command in *runs* still runs under
        its session, in a shell that loads a snapshot file, as Claude Code starts one."""
        self.bot(name, session=False, conf=conf)
        shells = [self.root / "shell-snapshots" / f"{name}-{n}.sh" for n in range(len(runs))]
        for shell, command in zip(shells, runs):
            shell.parent.mkdir(exist_ok=True)
            shell.write_text(f"{command} & echo $! >'{shell}.pid'\nwait\n:\n")
        start = self.root / f"{name}.start.sh"
        start.write_text("\n".join([*(f"bash '{shell}' &" for shell in shells), "exec sleep 3600", ""]))
        r = self.tmux_cmd("-L", f"t2862-{name}", "new-session", "-d", "-s", name, f"exec bash '{start}'")
        assert r.returncode == 0, r.stderr
        deadline = time.monotonic() + 15
        while len(self.pids(name)) < len(runs):
            assert time.monotonic() < deadline, name
            time.sleep(0.05)
        now = int(time.time())
        ages = {".last-tool-call": quiet, ".observed": 0, ".observed-since": 24 * HOUR}
        for marker, age in (ages | ({".turn-open": quiet} if is_open else {})).items():
            _age(self.data(name, marker), now, age)

    def waited_until(self, name, ago, team=F):
        """The last sweep of *team* that saw its bot *name* wait on a command was *ago* seconds back."""
        self.state.mkdir(parents=True, exist_ok=True)
        _age(self.state / f"{team}.{name}.turn_wait", int(time.time()), ago)

    def pids(self, name):
        said = [path.read_text() for path in (self.root / "shell-snapshots").glob(f"{name}-*.pid")]
        return [int(pid) for pid in said if pid.endswith("\n")]

    def posted(self):
        text = self.capture.read_text() if self.capture.exists() else ""
        return [line for line in text.splitlines() if "m activity_stuck" in line]

    def found(self, event):
        """The data of each row of this type, by bot, the last one where a bot has several."""
        return {alias.rsplit("/", 1)[-1]: detail["data"] for alias, detail in _events(self.root, event)}

    def swept(self, scratch_plane_env, *, stuck):
        """Sweeps once, and waits for all the activity_stuck rows there should be by now."""
        self.sweep(scratch_plane_env)
        assert _await(self.root, "SELECT COUNT(*) FROM events WHERE event = 'activity_stuck'", stuck) == stuck
        return self.found("activity_stuck")


@pytest.fixture
def scene(tmp_path):
    f = Scene(tmp_path)
    try:
        yield f
    finally:
        for pid in [pid for name in f.names for pid in f.pids(name)]:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        f.close()


def test_a_turn_that_waits_has_an_hour_and_every_other_half_an_hour(scene, *, scratch_plane_env):
    scene.turn("m", WATCH, quiet=61 * MIN, conf=MANAGER)
    scene.turn("w", WATCH, quiet=45 * MIN)
    scene.turn("n", quiet=45 * MIN)  # nothing runs that it could wait for
    scene.turn("e", WATCH, quiet=45 * MIN, is_open=False)  # its turn is over
    scene.turn("s", WATCH, "tail -f /dev/null", quiet=61 * MIN)  # hangs beside a server and a watch
    scene.turn("own", WATCH, quiet=61 * MIN, conf=_limit(2 * HOUR))  # its own limit is longer than an hour
    # A command that runs in the foreground can take ten minutes: until then nobody asks.
    scene.turn("q", WATCH, quiet=5 * MIN, conf=_limit(MIN))
    scene.turn("over", quiet=80 * MIN)  # its command ended half an hour ago, and it did not go on
    scene.waited_until("over", 31 * MIN)
    scene.turn("just", quiet=80 * MIN)  # its command ended a short time ago
    scene.waited_until("just", 15 * MIN)
    scene.turn("twin", quiet=45 * MIN)  # hangs, while another team's bot of the same name waits
    scene.waited_until("twin", 0, team="other")
    stuck = scene.swept(scratch_plane_env, stuck=7)
    assert {name: data.get("waits_on", "-") for name, data in stuck.items()} == {
        "m": "sleep", "s": None, "n": "-", "e": "-", "q": "-", "over": "-", "twin": "-"}
    assert 80 * MIN <= stuck["over"]["elapsed_seconds"] < 95 * MIN  # the whole time without a tool call
    assert (scene.state / f"{F}.w.turn_wait").exists()
    waiting = scene.found("activity_waiting")
    assert waiting.keys() == {"w"}
    assert waiting["w"]["waits_on"] == "sleep"
    assert 45 * MIN <= waiting["w"]["elapsed_seconds"] < 55 * MIN
    [post] = scene.posted()
    assert "while a command it started still runs (sleep): its turn waits on that, or hangs" in post


def test_a_wait_is_told_once_and_the_time_starts_again_when_the_command_ends(scene, *, scratch_plane_env):
    scene.turn("m", WATCH, quiet=45 * MIN, conf=MANAGER)
    scene.turn("ends", WATCH, quiet=45 * MIN)
    scene.turn("z", quiet=45 * MIN)  # the control: every sweep names it
    assert scene.swept(scratch_plane_env, stuck=1).keys() == {"z"}
    [pid] = scene.pids("ends")
    os.kill(pid, signal.SIGKILL)
    assert scene.swept(scratch_plane_env, stuck=2).keys() == {"z"}
    assert sorted(alias for alias, _ in _events(scene.root, "activity_waiting")) == [f"bot:{F}/ends", f"bot:{F}/m"]
    assert scene.posted() == []


def test_a_process_list_that_cannot_be_read_changes_nothing(scene, *, scratch_plane_env):
    (scene.bin / "ps").write_text("#!/bin/sh\nexit 1\n")
    (scene.bin / "ps").chmod(0o755)
    scene.turn("m", WATCH, quiet=45 * MIN, conf=MANAGER)
    assert "waits_on" not in scene.swept(scratch_plane_env, stuck=1)["m"]
    assert scene.found("activity_waiting") == {}
    [post] = scene.posted()
    assert "while not idle (likely hung mid-task)" in post
