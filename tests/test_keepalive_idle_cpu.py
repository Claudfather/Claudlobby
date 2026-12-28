"""keepalive reads what share of one core a bot's Claude process takes while no turn runs (#3262).

Real ticks of the real script over a real process that has had a second of processor time and now sleeps. tmux is a
stand-in that names it. "A while ago" is made by moving the time in the script's own note back.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.test_plane_keepalive_door import LIB, _rig, _tick, _wait_samples

BUSY = "* Working (3s - esc to interrupt)"
SLEEPER = "import time\nwhile time.process_time() < 1.2: pass\nprint('ready', flush=True)\ntime.sleep(900)"


@pytest.fixture(scope="module")
def process():
    started = subprocess.Popen([sys.executable, "-c", SLEEPER], stdout=subprocess.PIPE, text=True)
    try:
        assert started.stdout.readline() == "ready\n"
        yield started.pid
    finally:
        started.kill()
        started.wait()


class Bot:
    def __init__(self, root, env, pid):
        self.root, self.pid, self.beats = root, pid, 0
        self.libdir, self.folder, self.env = _rig(root, scratch_plane_env=env)
        self.look, self.share = self.folder / "data/.idle-cpu-look", self.folder / "data/.idle-cpu"
        (root / "tmux").write_text(f'#!/bin/bash\ncase "$*" in\n  *capture-pane*) cat "{root}/pane" ;;\n'
                                   f'  *list-panes*) cat "{root}/named" ;;\nesac\n')
        self.names(f"0:{pid}")

    def names(self, panes):
        (self.root / "named").write_text(f"{panes}\n")

    def tick(self, pane="> "):
        """One tick; what its heartbeat says of the idle CPU, None when it says nothing."""
        (self.root / "pane").write_text(f"{pane}\n")
        (self.folder / "data/.plane-presence.pid").unlink(missing_ok=True)
        ran = _tick(self.libdir, self.folder, self.env)
        assert ran.returncode == 0 and "line " not in ran.stderr, ran.stderr
        self.beats += 1
        rows = _wait_samples(self.root, self.beats)
        assert len(rows) == self.beats
        said = json.loads(rows[-1]["value"])
        assert said["state"] == ("BUSY" if pane == BUSY else "IDLE")
        return said.get("idle_cpu")

    def looked(self, ago, less=0):
        """The last look becomes one *ago* seconds back, when the process had *less* hundredths of a second less."""
        pid, start, cpu, at = self.look.read_text().split()
        self.look.write_text(f"{pid} {start} {int(cpu) - less} {int(at) - ago}\n")
        return int(at) - ago


@pytest.fixture
def bot(tmp_path, scratch_plane_env, process):
    return Bot(tmp_path, scratch_plane_env, process)


def test_the_share_is_the_processor_time_between_two_idle_looks(bot):
    assert bot.tick() is None, "one look alone says nothing"
    before = bot.looked(40, less=90)
    found = bot.tick()
    took = int(bot.look.read_text().split()[3]) - before
    assert found["pid"] == bot.pid and found["age_s"] == 0
    assert 40 <= took and abs(found["pct"] - 90 / took) <= 0.1


def test_a_process_that_sleeps_reads_nothing_used(bot):
    bot.tick()
    bot.looked(60)
    assert bot.tick()["pct"] == 0.0


def test_a_turn_keeps_the_last_share_with_its_age_and_ends_the_look(bot):
    bot.tick()
    bot.looked(40, less=90)
    pct = bot.tick()["pct"]
    pid, tenths, at = bot.share.read_text().split()
    bot.share.write_text(f"{pid} {tenths} {int(at) - 500}\n")
    during = bot.tick(BUSY)
    assert during["pct"] == pct and 500 <= during["age_s"] < 600
    assert not bot.look.exists()
    after = bot.tick()
    assert after["pct"] == pct and after["age_s"] >= 500, "one look after the turn is no new share"


def touched(name):
    return lambda bot: (bot.folder / "data" / name).touch()


def noted(change):
    return lambda bot: bot.look.write_text(" ".join(change(*bot.look.read_text().split())) + "\n")


@pytest.mark.parametrize("ago, change", [
    (0, None), (900, None), (-600, None),
    (60, touched(".turn-ended")), (60, touched(".turn-open")), (60, touched(".turn-input")),
    (60, noted(lambda pid, start, cpu, at: (pid, "1" + start, cpu, at))),
    (60, noted(lambda pid, start, cpu, at: (pid, start, "x", at))),
    (60, noted(lambda pid, start, cpu, at: (pid, start, "089", at))),
    (60, lambda bot: bot.look.write_text("")),
    (60, lambda bot: bot.names(f"0:{bot.pid}\n0:{bot.pid}")),
    (60, lambda bot: bot.names(f"1:{bot.pid}")),
    (60, lambda bot: bot.names("0:4999999")),
    (60, lambda bot: bot.names("")),
], ids=["too close", "too far apart", "the clock went back", "a turn has ended", "a turn is open", "a prompt came",
        "another start", "a word for a number", "a number bash cannot count with", "an empty note", "two panes",
        "a dead pane", "a process that is gone", "no pane"])
def test_no_share_is_a_guess(bot, ago, change):
    bot.tick()
    bot.looked(ago, less=90)
    if change:
        change(bot)
    assert bot.tick() is None
    bot.names(f"0:{bot.pid}")
    for marker in (".turn-ended", ".turn-open", ".turn-input"):
        (bot.folder / "data" / marker).unlink(missing_ok=True)
    bot.tick()
    bot.looked(60)
    assert bot.tick()["pct"] == 0.0, "and the next two looks are not held up by it"


def test_the_share_of_the_process_before_it_goes_with_that_process(bot):
    bot.tick()
    bot.share.write_text("4999999 272 1\n")
    assert bot.tick() is None and not bot.share.exists()


@pytest.mark.parametrize("share", ["0{} 27 1", "{} 99999999999999999999 1", "{} 089 1", "{} 27 -1", "one two"])
def test_a_damaged_share_never_costs_the_heartbeat(bot, share):
    bot.share.write_text(share.format(bot.pid) + "\n")
    assert bot.tick(BUSY) is None, "and the tick above saw its heartbeat land"


@pytest.mark.parametrize("breaks", [
    lambda bot: bot.look.mkdir(),
    lambda bot: bot.share.mkdir(),
    lambda bot: bot.share.write_text("one two\n"),
    lambda bot: bot.share.write_text(f"{bot.pid} 089 1\n"),
    lambda bot: (bot.root / "named").unlink(),
], ids=["a folder for the look", "a folder for the share", "a damaged share", "a share bash cannot count with",
        "tmux that fails"])
def test_a_read_that_fails_changes_nothing_else_a_tick_does(bot, breaks):
    def left():
        data = {path.name for path in (bot.folder / "data").iterdir() if not path.name.startswith(".idle-cpu")}
        return data - {".plane-presence.pid"}, (bot.folder / "keepalive.log").read_text().count("IDLE")

    bot.tick()
    markers, said = left()
    bot.look.unlink()
    breaks(bot)
    assert bot.tick() is None
    assert left() == (markers, said + 1) and ".idle" in markers


def test_a_mac_has_both_from_ps(tmp_path):
    ps = tmp_path / "ps"
    ps.write_text('#!/bin/bash\n[ "$*" = "-p 99999999 -o lstart=,time=" ] && echo "Sat Dec  5 07:08:09 2026   3:07.25"\n')
    ps.chmod(0o755)
    text = (LIB / "keepalive.sh").read_text()
    body = text[text.index("\n_process_cpu() {"):]
    script = body[:body.index("\n}\n") + 3] + '_process_cpu 99999999; echo " $?"'
    ran = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20,
                         env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert ran.stdout == "Dec_5_07:08:09_2026 18725 0\n", ran.stderr
